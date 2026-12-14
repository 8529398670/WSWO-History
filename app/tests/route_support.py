"""Shared by the tests that call real routes: main.build_app over a real
config.yaml and secret.key in a temporary folder, with control.db (its owner)
and one instance, "Test", the way the server runs (Go twin: routes/
fixture_test.go). In that instance: its owner seat (self.owner), a second
admin, an instance admin, a user, an admin key and a user key. Importing this
skips the importing module without httpx2, the same way test_settings_routes.py
does.

    self.manager         instances.Manager (control.db and the instances)
    self.control         control.db's store; self.control_owner, control_cookie
    self.store, self.iid the one instance's database and id
    self.owner           the instance's owner seat (kind "owner")
    self.instance_admin  Pia; self.admin Other admin; self.user User
    second_instance()    another instance with a canary account
    session(id, store)   a sealed session cookie for an account of any store

TestClient waits for a response to end, so a stream needs asgi_request below
instead: the whole app, called directly."""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any , Awaitable , Callable

try:
    from starlette.testclient import TestClient
except ( ImportError , RuntimeError ) as missing:  # Starlette raises RuntimeError
    raise unittest.SkipTest( f"needs httpx2 (pip install httpx2): {missing}" )

from app import apidocs
from app.apidocs.check import check
from app.apidocs.generate import documented_routes
from app.core import assets , encryption , instances , language
from app.core.static_files import StaticServer
from app.main import build_app
from app.models import credentials , login_tokens , users
from app.models import api_keys
from app.models.sign_in import SignInRules
from app.tests.support import new_holder


def spec_path( spec: dict[ str , Any ] , method: str , path: str ) -> str:
    """The spec's path for a request's: /api/users/7 is /api/users/{user_id}.
    A literal segment wins over a parameter."""
    candidates = []
    for template , item in spec.get( "paths" , {} ).items():
        if method.lower() in item and re.fullmatch( re.sub( r"\\\{\w+\\\}" , "[^/]+" , re.escape( template ) ) , path ):
            candidates.append( template )
    return min( candidates , key=lambda template: template.count( "{" ) , default="" )


def make_instance_admin( store: Any , name: str ) -> users.User:
    """An account of store made an instance admin, as the owner would."""
    user = users.create_user( store , name , users.ROLE_ADMIN )
    credentials.set_user_role( store , user.id , None , users.ROLE_INSTANCE_ADMIN )
    return users.get_user( store , user.id )


class RoutesTestCase( unittest.TestCase ):
    # Changes to the running Config before the app is built.
    config_changes: dict[ str , Any ] = {}
    logs_enabled = True

    def setUp( self ) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup( directory.cleanup )
        self.holder , self.path = new_holder( self , app_dir=str( Path( directory.name ) / "data" ) )
        self.set_config( rate_limit_max=100000 , rate_limit_signin_max=100000 , **self.config_changes )
        self.set_config( logs=replace( self.holder.get().logs , enabled=self.logs_enabled ) )
        # A second instance needs the owner's two-factor (spec INST-23); a test
        # that makes one asks for that itself.
        self.set_config( instances=replace( self.holder.get().instances , owner_two_factor_required=False ) )
        cfg = self.holder.get()
        self.holder._boot = cfg
        self.cfg = cfg
        cfg.app_dir.mkdir( parents=True , exist_ok=True )
        ( cfg.app_dir / "logs" ).mkdir( exist_ok=True )
        self.manager = instances.Manager.open( cfg )
        self.addCleanup( self.manager.close )
        self.control = self.manager.control
        # The container's owner lives in control.db (spec INST-20).
        self.control_owner = users.create_user( self.control , "Claire" , users.ROLE_ADMIN )
        self.instance = self.manager.create( "Test" )
        self.iid = self.instance.iid
        self.store , release = self.manager.acquire( self.iid )
        self.addCleanup( release )
        # The seat is the instance's owner, made with it (spec INST-24).
        self.owner = users.get_user( self.store , users.get_owner_id( self.store ) )
        self.admin = users.create_user( self.store , "Other admin" , users.ROLE_ADMIN )
        self.instance_admin = make_instance_admin( self.store , "Pia" )
        self.user = users.create_user( self.store , "User" , users.ROLE_USER )
        self.admin_key , _ = api_keys.issue_api_key( self.store , self.owner.id , "admin" , users.ROLE_ADMIN , 3600 )
        self.user_key , _ = api_keys.issue_api_key( self.store , self.owner.id , "user" , users.ROLE_USER , 3600 )

        bundle = assets.resolve( cfg.static_dir , cfg.language_file )
        self.app = build_app( self.holder , self.manager , language.parse( bundle.language_yaml ) , StaticServer( bundle.static_dir ) )
        # A crash reaches the client as the 500 it is, rather than the test.
        self.client = TestClient( self.app , raise_server_exceptions=False )
        self.owner_cookie = self.session( self.owner.id )
        self.admin_cookie = self.session( self.admin.id )
        self.instance_admin_cookie = self.session( self.instance_admin.id )
        self.user_cookie = self.session( self.user.id )
        self.control_cookie = self.session( self.control_owner.id , self.control )

    def set_config( self , **changes: Any ) -> None:
        self.holder._current = replace( self.holder.get() , **changes )

    def session( self , user_id: int , store: Any = None ) -> str:
        """A session cookie for an account of store (the instance's by
        default; self.control for the container's owner)."""
        store = store or self.store
        login = login_tokens.issue_login_token( store , user_id , 3600 )
        credential = login_tokens.redeem_login_token( store , login , SignInRules( 3600 ) ).session_credential
        return f"{self.cfg.session_cookie_name}={encryption.xchacha_encrypt_string(encryption.subkey(self.cfg.secret_key, encryption.PURPOSE_COOKIE), credential)}"

    def instance_log( self , iid: str = "" , key: str = "" ) -> Any:
        """A reader over an instance's own activity log (spec INST-29): its
        directory, opened with its root key. Unlike app.state.logs.for_scope
        it still works once the app's lifespan has ended and closed the log."""
        from app.core import logs

        iid = iid or self.iid
        directory = instances.instance_dir( self.cfg.app_dir , iid ) / "logs"
        return logs.Logger( replace( self.cfg.logs , dir=directory ) , key or instances.root( self.cfg.secret_key , iid ) , self.cfg.encrypt_at_rest )

    def second_instance( self , name: str = "Other" ) -> tuple[ instances.Instance , Any , str ]:
        """Another instance with one account whose name is a canary: no
        answer to anyone in the first instance may ever hold it. Answers
        (instance, its store, the canary)."""
        instance = self.manager.create( name )
        store , release = self.manager.acquire( instance.iid )
        self.addCleanup( release )
        canary = "CANARY-" + instance.iid
        users.create_user( store , canary , users.ROLE_ADMIN )
        return instance , store , canary

    def csrf( self , cookie: str ) -> str:
        return self.call( "GET" , "/api/me" , cookie=cookie )[ 1 ][ "csrf_token" ]

    # Browsers: a cookie jar of one's own, signed in through a login link the
    # way a person is (Go twin: the fixture's browser, signIn, send).
    def browser( self ) -> Any:
        return TestClient( self.app , base_url="https://testserver" , raise_server_exceptions=False )

    def link( self , user_id: int , store: Any = None ) -> str:
        """A login credential for an account of store (the instance's by
        default)."""
        return login_tokens.issue_login_token( store or self.store , user_id , 3600 )

    def sign_in( self , user_id: int , store: Any = None ) -> Any:
        """A new browser signed in as an account, through a login link."""
        client = self.browser()
        status , reply = self.call( "POST" , "/api/login" , body={ "credential": self.link( user_id , store ) } , client=client )
        self.assertEqual( status , 200 , reply )
        return client

    def cookie_of( self , client: Any ) -> str:
        """The session cookie a browser holds, as a Cookie header value."""
        return f"{self.cfg.session_cookie_name}={client.cookies.get(self.cfg.session_cookie_name)}"

    def send( self , client: Any , path: str , **body: Any ) -> tuple[ int , Any ]:
        """A POST with the browser's session csrf token."""
        token = self.call( "GET" , "/api/me" , client=client )[ 1 ][ "csrf_token" ]
        return self.call( "POST" , path , body={ **body , "csrf_token": token } , client=client )

    def get( self , client: Any , path: str ) -> tuple[ int , Any ]:
        return self.call( "GET" , path , client=client )

    def request( self , method: str , path: str , cookie: str = "" , key: str = "" , body: dict | None = None , client: Any = None ) -> Any:
        headers = { "content-type": "application/json" }
        if cookie:
            headers[ "cookie" ] = cookie
        if key:
            headers[ "authorization" ] = "Bearer " + key
        content = json.dumps( body ) if body is not None else None
        response = ( client or self.client ).request( method , path , headers=headers , content=content )
        self.check_reply( method , path , response )
        return response

    def check_reply( self , method: str , path: str , response: Any ) -> None:
        """Holds every success reply a test gets against the API docs, so docs
        that say something a handler does not do fail a test."""
        if not 200 <= response.status_code < 300 or not response.headers.get( "content-type" , "" ).startswith( "application/json" ):
            return
        if getattr( self , "_api_spec" , None ) is None:
            self._api_spec , _ = apidocs.build( documented_routes( self.app.routes ) )
        path = path.split( "?" , 1 )[ 0 ]
        template = spec_path( self._api_spec , method , path )
        problems = check( self._api_spec , method , template , response.status_code , response.content )
        self.assertEqual( problems , [] , f"{method} {template}" )

    def call( self , method: str , path: str , cookie: str = "" , key: str = "" , body: dict | None = None , client: Any = None ) -> tuple[ int , Any ]:
        response = self.request( method , path , cookie , key , body , client )
        try:
            return response.status_code , response.json()
        except ValueError:
            return response.status_code , {}


class Exchange:
    """One raw ASGI request: what the app sent, and a way to hang up."""

    def __init__( self ) -> None:
        self.messages: list[ dict ] = []
        self.received = asyncio.Condition()
        self.disconnected = asyncio.Event()

    @property
    def status( self ) -> int:
        return self.messages[ 0 ][ "status" ]

    @property
    def headers( self ) -> dict[ str , str ]:
        return { name.decode(): value.decode() for name , value in self.messages[ 0 ][ "headers" ] }

    @property
    def body( self ) -> bytes:
        return b"".join( message.get( "body" , b"" ) for message in self.messages[ 1: ] )

    async def receive( self ) -> dict:
        await self.disconnected.wait()
        return { "type": "http.disconnect" }

    async def send( self , message: dict ) -> None:
        async with self.received:
            self.messages.append( message )
            self.received.notify_all()

    async def wait_for( self , check: Callable[ [] , bool ] , timeout: float = 5.0 ) -> None:
        async def wait() -> None:
            async with self.received:
                await self.received.wait_for( check )

        await asyncio.wait_for( wait() , timeout )

    async def wait_for_body( self , wanted: bytes ) -> None:
        await self.wait_for( lambda: wanted in self.body )


def asgi_request(
    app: Any , path: str , cookie: str = "" , method: str = "GET" , send: Callable[ [ dict ] , Awaitable[ None ] ] | None = None , query: str = ""
) -> tuple[ Exchange , asyncio.Task[ None ] ]:
    """Start a request against app, on this event loop. uvicorn's asgi
    spec_version is what makes Starlette's StreamingResponse watch for a
    disconnect, so it is uvicorn's here."""
    exchange = Exchange()
    headers = [ ( b"cookie" , cookie.encode() ) ] if cookie else []
    scope = {
        "type": "http" ,
        "asgi": { "version": "3.0" , "spec_version": "2.3" } ,
        "http_version": "1.1" ,
        "method": method ,
        "scheme": "http" ,
        "path": path ,
        "raw_path": path.encode() ,
        "query_string": query.encode() ,
        "root_path": "" ,
        "headers": headers ,
        "client": ( "127.0.0.1" , 50000 ) ,
        "server": ( "testserver" , 80 ) ,
    }
    return exchange , asyncio.create_task( app( scope , exchange.receive , send or exchange.send ) )
