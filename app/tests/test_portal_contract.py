"""Portal contract v2, the parts every app has: /api/me says which contract
and capabilities it speaks, the viewer role reads and changes nothing, and an
account can expire (ProjectPortal's CROSS_PROJECT.md, "Portal contract v2")."""
from __future__ import annotations

from datetime import timedelta

from app.core.db import BUCKET_SESSIONS , BUCKET_USERS
from app.models import credentials , login_tokens , to_iso , users , utc_now
from app.models.sign_in import SignInRules
from app.models import api_keys
from app.tests.route_support import RoutesTestCase


class Discovery( RoutesTestCase ):
    def test_me_names_the_contract_and_capabilities( self ) -> None:
        _ , me = self.call( "GET" , "/api/me" , cookie=self.user_cookie )
        self.assertEqual( me[ "contract" ] , 4 )
        # Contract v4: where the credential belongs, and the instance's name for
        # the owner alone.
        self.assertEqual( ( me[ "scope" ] , me[ "instance" ][ "id" ] ) , ( self.iid , self.iid ) )
        _ , owners = self.call( "GET" , "/api/me" , cookie=self.owner_cookie )
        self.assertEqual( owners[ "instance" ][ "name" ] , "Test" )
        self.assertNotIn( "name" , me[ "instance" ] , "a user sees the owner's name for the instance" )
        self.assertIn( "viewer_role" , me[ "capabilities" ] )
        self.assertIn( "account_expiry" , me[ "capabilities" ] )
        self.assertIn( "instances" , me[ "capabilities" ] )
        self.assertIn( "user_data_copy" , me[ "capabilities" ] )
        self.assertIn( "view_links" , me[ "capabilities" ] )
        self.assertIn( "user_data_mirror" , me[ "capabilities" ] )
        self.assertIn( "account_transfer" , me[ "capabilities" ] )
        self.assertIn( "account_move" , me[ "capabilities" ] )
        self.set_config( api_keys_enabled=True )
        _ , me = self.call( "GET" , "/api/me" , cookie=self.user_cookie )
        self.assertIn( "key_minting" , me[ "capabilities" ] )
        self.assertIn( "key_sign_in" , me[ "capabilities" ] )
        self.assertIn( "instance_admin_sign_in" , me[ "capabilities" ] )
        self.set_config( invite_links_enabled=False )
        self.assertNotIn( "invite_links" , self.call( "GET" , "/api/me" , cookie=self.user_cookie )[ 1 ][ "capabilities" ] )
        self.set_config( invite_links_enabled=True )
        self.assertIn( "invite_links" , self.call( "GET" , "/api/me" , cookie=self.user_cookie )[ 1 ][ "capabilities" ] )


class MeSaysWhichTemplateItCameFrom( RoutesTestCase ):
    """/api/me says which skill and commit the app was scaffolded from
    (portal contract v3, item 8), so the portal can say when it is behind.
    Read from .skill-origin.yaml at start; without it, both are left out."""

    def test_reported_when_known_and_left_out_when_not( self ) -> None:
        self.app.state.skill , self.app.state.skill_commit = "" , ""
        _ , me = self.call( "GET" , "/api/me" , cookie=self.user_cookie )
        self.assertNotIn( "skill" , me )
        self.assertNotIn( "skill_commit" , me )
        self.app.state.skill , self.app.state.skill_commit = "python-webserver" , "ea9f39c0123456789"
        _ , me = self.call( "GET" , "/api/me" , cookie=self.user_cookie )
        self.assertEqual( ( me[ "skill" ] , me[ "skill_commit" ] ) , ( "python-webserver" , "ea9f39c0123456789" ) )

    def test_read_from_the_origin_file( self ) -> None:
        from pathlib import Path
        import tempfile

        from app.core.skill_origin import skill_origin

        with tempfile.TemporaryDirectory() as directory:
            origin = Path( directory ) / ".skill-origin.yaml"
            self.assertEqual( skill_origin( origin ) , ( "" , "" ) )
            origin.write_text( 'skill: python-webserver\ncommit: ea9f39c0123456789\nproject_name: "X"\n' )
            self.assertEqual( skill_origin( origin ) , ( "python-webserver" , "ea9f39c0123456789" ) )
            origin.write_text( "not: [yaml" )
            self.assertEqual( skill_origin( origin ) , ( "" , "" ) )


class MeSaysWhatThisCallerMayDo( RoutesTestCase ):
    """/api/me says what this caller may do, not only what the app supports
    (portal contract v3, item 3): owner and kind always, and for a key, the
    key's own grants and expiry."""

    def test_a_session_says_owner_and_kind_and_has_no_key( self ) -> None:
        _ , me = self.call( "GET" , "/api/me" , cookie=self.owner_cookie )
        self.assertEqual( ( me[ "owner" ] , me[ "kind" ] ) , ( True , users.KIND_OWNER ) )
        self.assertNotIn( "key" , me )
        _ , me = self.call( "GET" , "/api/me" , cookie=self.user_cookie )
        self.assertEqual( ( me[ "owner" ] , me[ "kind" ] ) , ( False , "person" ) )

    def test_a_key_says_its_grants_and_expiry( self ) -> None:
        self.set_config( api_keys_enabled=True )
        credential , key = api_keys.issue_api_key( self.store , self.owner.id , "portal" , users.ROLE_ADMIN , 12 * 24 * 3600 )
        _ , me = self.call( "GET" , "/api/me" , key=credential )
        self.assertEqual( ( me[ "owner" ] , me[ "kind" ] ) , ( True , users.KIND_OWNER ) )
        self.assertEqual( me[ "key" ] , { "id": key.id , "name": "portal" , "role": "admin" , "may_mint_keys": False , "may_sign_in": False , "expires_at": to_iso( key.expires_at ) } )
        self.assertIn( "key_grants" , me[ "capabilities" ] )

    def test_a_key_that_never_expires_leaves_expires_at_out( self ) -> None:
        credential , _ = api_keys.issue_api_key( self.store , self.user.id , "cron" , users.ROLE_USER , 0 )
        _ , me = self.call( "GET" , "/api/me" , key=credential )
        self.assertFalse( me[ "owner" ] )
        self.assertNotIn( "expires_at" , me[ "key" ] )


class AnyAdminRunsAccounts( RoutesTestCase ):
    """The portal works through an admin account of its own, never the
    owner's (portal contract v3, item 1). Every account route lets any admin
    run an ordinary account, and keeps to the ladder: nobody acts on the
    owner's account, and only the owner acts on another admin's."""

    def setUp( self ) -> None:
        super().setUp()
        self.portal_user = users.create_user( self.store , "ProjectPortal" , users.ROLE_ADMIN )
        self.portal , _ = api_keys.issue_api_key( self.store , self.portal_user.id , "portal" , users.ROLE_ADMIN , 3600 )

    def test_a_second_admin_runs_an_ordinary_account( self ) -> None:
        status , reply = self.call( "POST" , "/api/admin/users" , key=self.portal , body={ "display_name": "Cy" , "role": "user" , "max_uses": 1 , "expires_in_minutes": 15 } )
        self.assertEqual( status , 201 , reply )
        cy = f"/api/admin/users/{reply['user_id']}"
        self.assertEqual( self.call( "GET" , "/api/admin/users?limit=1" , key=self.portal )[ 0 ] , 200 )
        soon = to_iso( utc_now() + timedelta( hours=1 ) )
        for action , body in (
            ( "reissue-login" , { "max_uses": 1 , "expires_in_minutes": 15 } ) , ( "role" , { "role": "viewer" } ) ,
            ( "expiry" , { "expires_at": soon } ) , ( "disabled" , { "disabled": True } ) , ( "disabled" , { "disabled": False } ) ,
            ( "revoke-access" , {} ) , ( "delete" , {} ) ,
        ):
            status , reply = self.call( "POST" , f"{cy}/{action}" , key=self.portal , body=body )
            self.assertEqual( status , 200 , f"{action}: {reply}" )
        cookie = self.session( self.portal_user.id )
        self.assertEqual( self.call( "GET" , f"/api/admin/users/{self.user.id}/keys" , cookie=cookie )[ 0 ] , 200 )

    def test_the_ladder_holds_on_the_owner_and_another_admin( self ) -> None:
        cookie = self.session( self.portal_user.id )
        soon = to_iso( utc_now() + timedelta( hours=1 ) )
        for target in ( self.owner , self.admin ):
            path = f"/api/admin/users/{target.id}"
            status , reply = self.call( "GET" , f"{path}/keys" , cookie=cookie )
            self.assertEqual( status , 403 , f"listing {target.display_name}'s keys: {reply}" )
            for action , body in (
                ( "reissue-login" , { "max_uses": 1 , "expires_in_minutes": 15 } ) , ( "role" , { "role": "user" } ) ,
                ( "expiry" , { "expires_at": soon } ) , ( "disabled" , { "disabled": True } ) , ( "revoke-access" , {} ) , ( "delete" , {} ) ,
            ):
                status , reply = self.call( "POST" , f"{path}/{action}" , key=self.portal , body=body )
                self.assertEqual( status , 403 , f"{action} on {target.display_name}: {reply}" )


class ViewerRole( RoutesTestCase ):
    def setUp( self ) -> None:
        super().setUp()
        self.viewer = users.create_user( self.store , "Viewer" , users.ROLE_VIEWER )
        self.viewer_cookie = self.session( self.viewer.id )

    def post( self , path: str , body: dict | None = None ) -> tuple[ int , dict ]:
        return self.call( "POST" , path , cookie=self.viewer_cookie , body={ "csrf_token": self.csrf( self.viewer_cookie ) , **( body or {} ) } )

    def test_a_viewer_reads_and_is_told_so( self ) -> None:
        status , me = self.call( "GET" , "/api/me" , cookie=self.viewer_cookie )
        self.assertEqual( ( status , me[ "role" ] ) , ( 200 , "viewer" ) )

    def test_every_write_is_view_only( self ) -> None:
        for path in ( "/api/account/rename" , "/api/account/login-link" , "/api/admin/users" ):
            with self.subTest( path=path ):
                self.assertEqual( self.post( path , { "display_name": "x" } ) , ( 403 , { "error": "view_only" , "code": "view_only" } ) )
        self.assertEqual( self.store.get( BUCKET_USERS , self.viewer.id )[ "display_name" ] , "Viewer" )

    def test_signing_out_and_taking_ways_in_away_still_work( self ) -> None:
        self.assertEqual( self.post( "/api/account/login-link/cancel" )[ 0 ] , 200 )
        self.assertEqual( self.post( "/api/logout" )[ 0 ] , 200 )

    def test_an_admin_makes_someone_a_viewer( self ) -> None:
        status , _ = self.call( "POST" , f"/api/admin/users/{self.user.id}/role" , cookie=self.owner_cookie ,
                              body={ "csrf_token": self.csrf( self.owner_cookie ) , "role": "viewer" } )
        self.assertEqual( status , 200 )
        self.assertEqual( self.call( "POST" , "/api/account/rename" , cookie=self.user_cookie ,
                                   body={ "csrf_token": self.csrf( self.user_cookie ) , "display_name": "x" } ) , ( 403 , { "error": "view_only" , "code": "view_only" } ) )

    def test_a_viewer_key_and_a_viewer_accounts_admin_key_both_view_only( self ) -> None:
        self.set_config( api_keys_enabled=True )
        scoped , _ = api_keys.issue_api_key( self.store , self.owner.id , "look" , users.ROLE_VIEWER , 3600 )
        _ , me = self.call( "GET" , "/api/me" , key=scoped )
        self.assertEqual( me[ "role" ] , "viewer" )
        self.assertEqual( self.call( "POST" , "/api/account/rename" , key=scoped , body={ "display_name": "x" } ) , ( 403 , { "error": "view_only" , "code": "view_only" } ) )
        # A key never outranks its account: the viewer cannot mint a user key.
        with self.assertRaises( api_keys.APIKeyRoleError ):
            api_keys.issue_api_key( self.store , self.viewer.id , "more" , users.ROLE_USER , 3600 )


class AccountExpiry( RoutesTestCase ):
    def post( self , cookie: str , path: str , body: dict ) -> tuple[ int , dict ]:
        return self.call( "POST" , path , cookie=cookie , body={ "csrf_token": self.csrf( cookie ) , **body } )

    def soon( self , **delta: int ) -> str:
        return to_iso( utc_now() + timedelta( **delta ) )

    def test_create_with_an_expiry_and_list_it( self ) -> None:
        status , made = self.post( self.owner_cookie , "/api/admin/users" , { "display_name": "Temp" , "role": "user" , "account_expires_at": self.soon( days=2 ) } )
        self.assertEqual( status , 201 )
        _ , page = self.call( "GET" , "/api/admin/users" , cookie=self.owner_cookie )
        row = next( user for user in page[ "users" ] if user[ "id" ] == made[ "user_id" ] )
        self.assertIsNotNone( row[ "expires_at" ] )
        self.assertFalse( row[ "expired" ] )
        self.assertEqual( self.post( self.owner_cookie , "/api/admin/users" , { "display_name": "Late" , "role": "user" , "account_expires_at": "yesterday" } )[ 0 ] , 400 )

    def test_set_and_clear( self ) -> None:
        status , reply = self.post( self.owner_cookie , f"/api/admin/users/{self.user.id}/expiry" , { "expires_at": self.soon( hours=1 ) } )
        self.assertEqual( ( status , reply[ "ok" ] ) , ( 200 , True ) )
        self.assertIsNotNone( users.get_user( self.store , self.user.id ).expires_at )
        status , reply = self.post( self.owner_cookie , f"/api/admin/users/{self.user.id}/expiry" , { "expires_at": None } )
        self.assertEqual( ( status , reply ) , ( 200 , { "ok": True , "expires_at": None } ) )
        self.assertIsNone( users.get_user( self.store , self.user.id ).expires_at )

    def test_the_owner_never_expires_and_only_the_owner_sets_an_admins( self ) -> None:
        self.assertEqual( self.post( self.admin_cookie , f"/api/admin/users/{self.owner.id}/expiry" , { "expires_at": self.soon( days=1 ) } )[ 0 ] , 403 )
        # Nobody sets their own: an admin could clear the one the owner gave them.
        self.assertEqual( self.post( self.admin_cookie , f"/api/admin/users/{self.admin.id}/expiry" , { "expires_at": self.soon( days=1 ) } )[ 0 ] , 403 )
        other = users.create_user( self.store , "Third admin" , users.ROLE_ADMIN )
        self.assertEqual( self.post( self.admin_cookie , f"/api/admin/users/{other.id}/expiry" , { "expires_at": self.soon( days=1 ) } )[ 0 ] , 403 )

    def past( self , user_id: int ) -> None:
        def mutate( record: dict ) -> None:
            record[ "expires_at" ] = to_iso( utc_now() - timedelta( minutes=1 ) )

        self.store.update_value( BUCKET_USERS , user_id , mutate )

    def test_once_past_it_counts_as_disabled_at_once( self ) -> None:
        link = login_tokens.issue_login_token( self.store , self.user.id , 3600 )
        self.past( self.user.id )
        self.assertEqual( self.call( "GET" , "/api/me" , cookie=self.user_cookie )[ 0 ] , 401 )
        _ , page = self.call( "GET" , "/api/admin/users" , cookie=self.owner_cookie )
        row = next( user for user in page[ "users" ] if user[ "id" ] == self.user.id )
        self.assertTrue( row[ "expired" ] and row[ "disabled" ] )
        self.assertIsNone( login_tokens.redeem_login_token( self.store , link , SignInRules( 3600 ) ) )

    def test_housekeeping_disables_and_revokes( self ) -> None:
        key , _ = api_keys.issue_api_key( self.store , self.user.id , "bot" , users.ROLE_USER , 3600 )
        self.past( self.user.id )
        self.assertEqual( credentials.expire_due_accounts( self.store ) , 1 )
        user = users.get_user( self.store , self.user.id )
        self.assertIsNotNone( user.disabled_at )
        self.assertFalse( [ r for _ , r in self.store.all( BUCKET_SESSIONS ) if r[ "user_id" ] == self.user.id ] )
        self.assertTrue( api_keys.get_api_key( self.store , key.split( "." )[ 1 ] ).revoked )
        # Twice is a no-op, and the owner is never touched.
        self.assertEqual( credentials.expire_due_accounts( self.store ) , 0 )


class ViewerInviteLinks( RoutesTestCase ):
    def test_a_viewer_link_makes_viewers( self ) -> None:
        from datetime import timedelta as days_of

        from app.models import invite_links

        credential , link = invite_links.issue_invite_link( self.store , "Club" , 5 , days_of( days=1 ) , self.owner.id , role=users.ROLE_VIEWER )
        self.assertEqual( link.role , "viewer" )
        _ , user = invite_links.join_invite_link( self.store , credential , "Ann" , 3600 )
        self.assertEqual( user.role , "viewer" )
        cookie = self.owner_cookie
        status , made = self.call( "POST" , "/api/admin/invite-links" , cookie=cookie ,
                                 body={ "csrf_token": self.csrf( cookie ) , "label": "Look" , "max_uses": 2 , "days": 1 , "role": "viewer" } )
        self.assertEqual( ( status , made[ "role" ] ) , ( 201 , "viewer" ) )
        self.assertEqual( self.call( "POST" , "/api/admin/invite-links" , cookie=cookie ,
                                   body={ "csrf_token": self.csrf( cookie ) , "label": "Boss" , "max_uses": 2 , "days": 1 , "role": "admin" } )[ 0 ] , 400 )
