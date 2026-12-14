"""Password sign-in, through the real routes: the toggles, the per-account
block, and the answers that must not say which part was wrong. Also the shared
fixture for test_two_factor.py, which holds the two-factor cases."""
from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

try:
    from starlette.testclient import TestClient
except ( ImportError , RuntimeError ) as missing:  # Starlette raises RuntimeError
    raise unittest.SkipTest( f"needs httpx2 (pip install httpx2): {missing}" )

from app.core import assets , db , encryption , instances , language
from app.core.static_files import StaticServer
from app.main import build_app
from app.models import credentials , login_tokens , users
from app.models import invite_links
from app.models import passwords
from app.models import two_factor
from app.routes import join as join_routes
from app.routes import passwords as password_routes
from app.routes import two_factor as two_factor_routes
from app.models.attempts import AttemptGuard
from app.tests.support import new_holder

BASE_URL = "https://testserver"


def digest( text: str ) -> str:
    """Stands in for what password.js derives: 43 base64url characters."""
    return encryption.sha256_hex( text )[ :43 ]


def code_for( secret: str , step_offset: int = 0 ) -> str:
    step = int( time.time() ) // encryption.TOTP_PERIOD_SECONDS + step_offset
    return encryption.totp_code( secret , step )


class AuthRoutesTestCase( unittest.TestCase ):
    def setUp( self ) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup( directory.cleanup )
        self.holder , _ = new_holder( self , app_dir=str( Path( directory.name ) / "data" ) )
        self.cfg = self.holder.boot()
        self.cfg.app_dir.mkdir( parents=True , exist_ok=True )
        ( self.cfg.app_dir / "logs" ).mkdir( exist_ok=True )
        self.set_config( rate_limit_max=100000 , rate_limit_signin_max=100000 )
        self.set_config( passwords_enabled=True )
        self.set_config( two_factor_enabled=True )
        # encrypt_at_rest off, so a test can see what a record really holds.
        self.set_config( encrypt_at_rest=False )
        self.cfg = self.holder.get()
        self.holder._boot = self.cfg
        self.manager = instances.Manager.open( self.cfg )
        self.addCleanup( self.manager.close )
        self.store , release = self.manager.acquire( self.manager.create( "Test" ).iid )
        self.addCleanup( release )
        bundle = assets.resolve( self.cfg.static_dir , self.cfg.language_file )
        app = build_app( self.holder , self.manager , language.parse( bundle.language_yaml ) , StaticServer( bundle.static_dir ) )
        # The instance's seat has no password or two-factor of its own, so
        # "Owner" here is an ordinary admin of the instance.
        self.seat = users.get_user( self.store , users.get_owner_id( self.store ) )
        self.owner = users.create_user( self.store , "Owner" , users.ROLE_ADMIN )
        self.alice = users.create_user( self.store , "Alice" , users.ROLE_USER )
        self.app = app
        self.client = self.new_client()
        # Guards are per process, so each test starts with clean counts.
        password_routes.NAMES = AttemptGuard()
        password_routes.ADDRESSES = AttemptGuard( max_failures=30 )
        two_factor_routes.CODES = AttemptGuard()
        password_routes.CODES = two_factor_routes.CODES
        join_routes.PINS = AttemptGuard()

    def set_config( self , **changes: object ) -> None:
        self.holder._current = replace( self.holder.get() , **changes )

    def new_client( self ) -> TestClient:
        return TestClient( self.app , base_url=BASE_URL )

    def sign_in_with_link( self , user_id: int , client: TestClient | None = None ) -> TestClient:
        client = client or self.new_client()
        credential = login_tokens.issue_login_token( self.store , user_id , 600 )
        response = client.post( "/api/login" , json={ "credential": credential } )
        self.assertEqual( response.status_code , 200 )
        return client

    def csrf( self , client: TestClient ) -> str:
        return client.get( "/api/me" ).json()[ "csrf_token" ]

    def set_password( self , client: TestClient , username: str , text: str , code: str = "" ) -> object:
        return client.post( "/api/account/password" , json={
            "username": username , "password_digest": digest( text ) , "code": code , "csrf_token": self.csrf( client ) ,
        } )

    def enrol( self , client: TestClient ) -> tuple[ str , list[ str ] ]:
        token = self.csrf( client )
        secret = client.post( "/api/account/two-factor/start" , json={ "csrf_token": token } ).json()[ "secret" ]
        response = client.post( "/api/account/two-factor/confirm" , json={ "code": code_for( secret ) , "csrf_token": token } )
        self.assertEqual( response.status_code , 200 )
        return secret , response.json()[ "recovery_codes" ]

    def login( self , client: TestClient , username: str , text: str ) -> object:
        return client.post( "/api/login/password" , json={ "username": username , "password_digest": digest( text ) } )


class PasswordTest( AuthRoutesTestCase ):
    def test_set_then_sign_in( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        self.assertEqual( self.set_password( alice , "Alice" , "correct horse" ).status_code , 200 )
        stored = users.get_user( self.store , self.alice.id )
        self.assertEqual( stored.username , "alice" )
        self.assertTrue( stored.password_hash.startswith( "$2" ) )

        fresh = self.new_client()
        self.assertEqual( self.login( fresh , "ALICE" , "correct horse" ).status_code , 200 )
        self.assertEqual( fresh.get( "/api/me" ).json()[ "id" ] , self.alice.id )

    def test_every_failure_answers_the_same( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        self.set_password( alice , "alice" , "correct horse" )
        owner = self.sign_in_with_link( self.owner.id )
        self.set_password( owner , "owner" , "correct horse" )
        passwords.set_blocked( self.store , self.owner.id , True )
        users_with_disabled = users.create_user( self.store , "Dee" , users.ROLE_USER )
        dee = self.sign_in_with_link( users_with_disabled.id )
        self.set_password( dee , "dee" , "correct horse" )
        credentials.set_user_disabled( self.store , users_with_disabled.id , True )

        answers = {
            "wrong": self.login( self.new_client() , "alice" , "wrong" ) ,
            "unknown": self.login( self.new_client() , "nobody" , "correct horse" ) ,
            "blocked": self.login( self.new_client() , "owner" , "correct horse" ) ,
            "disabled": self.login( self.new_client() , "dee" , "correct horse" ) ,
        }
        for name , response in answers.items():
            self.assertEqual( ( response.status_code , response.json() ) , ( 400 , { "error": "invalid_login" , "code": "invalid" } ) , name )

    def test_a_raw_password_is_refused( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        response = alice.post( "/api/account/password" , json={
            "username": "alice" , "password_digest": "hunter2" , "csrf_token": self.csrf( alice ) ,
        } )
        self.assertEqual( response.json() , { "error": "bad_digest" , "code": "invalid" } )

    def test_lockout_treats_unknown_names_alike( self ) -> None:
        for name in ( "alice" , "nobody" ):
            for _ in range( 5 ):
                self.login( self.new_client() , name , "wrong" )
            self.assertEqual( self.login( self.new_client() , name , "wrong" ).json() , { "error": "login_locked" , "code": "rate_limited" } )

    def test_usernames_are_unique( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        owner = self.sign_in_with_link( self.owner.id )
        self.set_password( alice , "same" , "correct horse" )
        self.assertEqual( self.set_password( owner , "Same" , "correct horse" ).json() , { "error": "username_taken" , "code": "conflict" } )

    def test_changing_it_ends_other_sessions_only( self ) -> None:
        first = self.sign_in_with_link( self.alice.id )
        second = self.sign_in_with_link( self.alice.id )
        self.set_password( first , "alice" , "correct horse" )
        self.assertEqual( first.get( "/api/me" ).status_code , 200 )
        self.assertEqual( second.get( "/api/me" ).status_code , 401 )

    def test_the_toggle_closes_and_restores( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        self.set_password( alice , "alice" , "correct horse" )

        self.set_config( passwords_enabled=False )
        self.assertEqual( self.login( self.new_client() , "alice" , "correct horse" ).status_code , 404 )
        self.assertEqual( self.set_password( alice , "alice" , "another one" ).status_code , 404 )
        self.assertEqual( self.client.get( "/api/login/options" ).json() , { "passwords": False , "two_factor": True } )

        self.set_config( passwords_enabled=True )
        self.assertEqual( self.login( self.new_client() , "alice" , "correct horse" ).status_code , 200 )
        self.assertNotEqual( self.client.get( "/api/login/options" ).json().get( "salt" , "" ) , "" )

    def test_the_owner_blocks_one_account( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        owner = self.sign_in_with_link( self.seat.id )
        self.set_password( alice , "alice" , "correct horse" )

        path = f"/api/owner/users/{self.alice.id}/password-access"
        self.assertEqual( alice.post( path , json={ "allowed": False , "csrf_token": self.csrf( alice ) } ).status_code , 404 )
        self.assertEqual( owner.post( path , json={ "allowed": False , "csrf_token": self.csrf( owner ) } ).status_code , 200 )

        self.assertEqual( self.login( self.new_client() , "alice" , "correct horse" ).status_code , 400 )
        self.assertEqual( self.set_password( alice , "alice" , "another one" ).json() , { "error": "password_blocked" , "code": "forbidden" } )
        self.assertEqual( alice.get( "/api/me" ).status_code , 200 , "a block is not a sign-out" )

        owner.post( path , json={ "allowed": True , "csrf_token": self.csrf( owner ) } )
        self.assertEqual( self.login( self.new_client() , "alice" , "correct horse" ).status_code , 200 )

    def test_revoking_access_removes_the_password( self ) -> None:
        alice = self.sign_in_with_link( self.alice.id )
        self.set_password( alice , "alice" , "correct horse" )
        revoked = credentials.revoke_all_credentials( self.store , self.alice.id )
        self.assertEqual( revoked.passwords , 1 )
        self.assertEqual( self.login( self.new_client() , "alice" , "correct horse" ).status_code , 400 )

    def test_an_api_key_cannot_set_one( self ) -> None:
        from app.models import api_keys

        credential , _ = api_keys.issue_api_key( self.store , self.alice.id , "bot" , users.ROLE_USER , 3600 )
        response = self.new_client().post(
            "/api/account/password" ,
            headers={ "Authorization": f"Bearer {credential}" } ,
            json={ "username": "alice" , "password_digest": digest( "x" ) } ,
        )
        self.assertEqual( response.status_code , 403 )


class InviteClaimTest( AuthRoutesTestCase ):
    def setUp( self ) -> None:
        super().setUp()
        self.credential , _ = invite_links.issue_invite_link_as( self.store , self.owner.id , "Club" , 10 , 1 )
        joined = self.new_client()
        response = joined.post( "/api/join/create" , json={ "credential": self.credential , "display_name": "Bob" } )
        self.assertEqual( response.status_code , 201 )
        self.bob_client = joined
        self.bob_id = joined.get( "/api/me" ).json()[ "id" ]

    def claim( self , pin: str = "" ) -> object:
        return self.new_client().post( "/api/join/claim" , json={ "credential": self.credential , "user_id": self.bob_id , "pin": pin } )

    def test_a_password_closes_the_claim( self ) -> None:
        self.assertEqual( self.claim().status_code , 200 )
        self.set_password( self.bob_client , "bob" , "correct horse" )
        self.assertEqual( self.claim().json() , { "error": "use_password" , "code": "forbidden" } )

    def test_a_pin_keeps_the_claim_open( self ) -> None:
        self.set_password( self.bob_client , "bob" , "correct horse" )
        self.bob_client.post( "/api/account/pin" , json={ "pin": "1234" , "csrf_token": self.csrf( self.bob_client ) } )
        self.assertEqual( self.claim( "1234" ).status_code , 200 )

    def test_two_factor_still_applies_to_a_claim( self ) -> None:
        secret , _ = self.enrol( self.bob_client )
        fresh = self.new_client()
        response = fresh.post( "/api/join/claim" , json={ "credential": self.credential , "user_id": self.bob_id , "pin": "" } )
        self.assertTrue( response.json()[ "two_factor" ] )
        self.assertEqual( fresh.get( "/api/me" ).status_code , 401 )
        finished = fresh.post( "/api/login/two-factor" , json={ "challenge": response.json()[ "challenge" ] , "code": code_for( secret , 1 ) } )
        self.assertEqual( finished.status_code , 200 )
        self.assertEqual( fresh.get( "/api/me" ).json()[ "id" ] , self.bob_id )


def login_rules( cfg: object ) -> object:
    from app.routes.auth import sign_in_rules

    return sign_in_rules( cfg )
