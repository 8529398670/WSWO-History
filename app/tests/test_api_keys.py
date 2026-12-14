"""Making a key that acts as someone else (POST /api/admin/keys): who may do it
for whom, that the key acts as them, and that they can see who made it."""
from __future__ import annotations

import unittest
from datetime import timedelta

from app.core.db import BUCKET_API_KEYS
from app.models import api_keys , to_iso , users , utc_now
from app.tests.route_support import RoutesTestCase


class MintForTest( RoutesTestCase ):
    def mint( self , cookie: str , user_id: int , role: str = "user" ) -> tuple[ int , dict ]:
        return self.call( "POST" , "/api/admin/keys" , cookie=cookie , body={
            "csrf_token": self.csrf( cookie ) , "user_id": user_id , "name": "deploy" , "role": role ,
        } )

    def test_who_may_mint_for_whom( self ) -> None:
        third = users.create_user( self.store , "Third admin" , users.ROLE_ADMIN )
        cases = [
            ( "an admin for a user" , self.admin_cookie , self.user.id , "user" , 201 ) ,
            ( "the owner for a user" , self.owner_cookie , self.user.id , "user" , 201 ) ,
            ( "the owner for an admin" , self.owner_cookie , self.admin.id , "admin" , 201 ) ,
            ( "an admin for themselves" , self.admin_cookie , self.admin.id , "admin" , 201 ) ,
            ( "an admin for another admin" , self.admin_cookie , third.id , "user" , 403 ) ,
            ( "an admin for the owner" , self.admin_cookie , self.owner.id , "user" , 403 ) ,
            ( "an admin role for a user" , self.owner_cookie , self.user.id , "admin" , 403 ) ,
            ( "a user for anyone" , self.user_cookie , self.admin.id , "user" , 403 ) ,
            ( "nobody there" , self.admin_cookie , 99999 , "user" , 404 ) ,
        ]
        for name , cookie , target , role , status in cases:
            with self.subTest( name ):
                self.assertEqual( self.mint( cookie , target , role )[ 0 ] , status )

    def test_a_key_made_for_someone_acts_as_them_and_says_who_made_it( self ) -> None:
        status , reply = self.mint( self.owner_cookie , self.user.id )
        self.assertEqual( status , 201 )
        self.assertEqual( reply[ "created_by" ] , self.owner.id )
        self.assertEqual( self.call( "GET" , "/api/me" , key=reply[ "credential" ] )[ 1 ][ "id" ] , self.user.id )

        _ , page = self.call( "GET" , "/api/keys" , cookie=self.user_cookie )
        self.assertEqual( len( page[ "keys" ] ) , 1 )
        self.assertEqual( page[ "keys" ][ 0 ][ "created_by_name" ] , "Owner" )
        self.assertNotIn( "secret_hash" , page[ "keys" ][ 0 ] )

    def test_a_key_cannot_mint_a_key_for_anyone( self ) -> None:
        status , _ = self.call( "POST" , "/api/admin/keys" , key=self.admin_key , body={ "user_id": self.user.id , "name": "x" } )
        self.assertEqual( status , 403 )
        self.assertEqual( api_keys.list_api_keys_for_user( self.store , self.user.id ) , [] )

    def test_a_shell_still_mints_for_the_owner( self ) -> None:
        _ , key = api_keys.issue_api_key( self.store , self.owner.id , "script" , users.ROLE_ADMIN , 3600 )
        self.assertIsNone( key.created_by )

    def test_a_row_from_before_the_field_still_loads( self ) -> None:
        _ , key = api_keys.issue_api_key( self.store , self.owner.id , "old" , users.ROLE_USER , 3600 )
        record = key.to_record()
        del record[ "created_by" ]
        self.assertIsNone( api_keys.APIKey.from_record( record ).created_by )


class BearerWinsTest( RoutesTestCase ):
    def test_a_bearer_header_wins_over_the_cookie( self ) -> None:
        """S7: a request carrying both a signed-in cookie and a key acts as
        the key. It used to act as the cookie, so a script using a narrow key
        from a signed-in browser quietly ran with the full account."""
        narrow , _ = api_keys.issue_api_key( self.store , self.user.id , "narrow" , users.ROLE_USER , 3600 )
        status , reply = self.call( "GET" , "/api/me" , cookie=self.owner_cookie , key=narrow )
        self.assertEqual( ( status , reply.get( "id" ) ) , ( 200 , self.user.id ) , reply )
        # A bad key is no one, not the signed-in account.
        self.assertEqual( self.call( "GET" , "/api/me" , cookie=self.owner_cookie , key="nope.nope" )[ 0 ] , 401 )

        # S16: any Authorization header is an attempt at a key. "Bearer<TAB>key"
        # used to fall back to the cookie and run as the signed-in owner.
        def header( value: str ) -> tuple[ int , dict ]:
            response = self.client.get( "/api/me" , headers={ "cookie": self.owner_cookie , "authorization": value } )
            return response.status_code , response.json()

        status , reply = header( "Bearer\t" + narrow )
        self.assertEqual( ( status , reply.get( "id" ) ) , ( 200 , self.user.id ) , reply )
        for value in ( "Bearer\tnope.nope" , "Basic abc" , "Bearer" , "nonsense" ):
            self.assertEqual( header( value )[ 0 ] , 401 , value )


class EditKeyTest( RoutesTestCase ):
    def post( self , cookie: str , path: str , **body: object ) -> tuple[ int , dict ]:
        return self.call( "POST" , path , cookie=cookie , body={ "csrf_token": self.csrf( cookie ) , **body } )

    def issued( self , user_id: int ) -> api_keys.APIKey:
        return api_keys.issue_api_key( self.store , user_id , "deploy" , users.ROLE_USER , 3600 )[ 1 ]

    def test_renaming_a_key( self ) -> None:
        key = self.issued( self.user.id )
        path = f"/api/keys/{key.id}/rename"

        status , reply = self.post( self.user_cookie , path , name="  bot  " )
        self.assertEqual( ( status , reply[ "name" ] ) , ( 200 , "bot" ) )

        # Someone else's key is not there, even for an admin on the own-keys route.
        self.assertEqual( self.post( self.admin_cookie , path , name="x" )[ 0 ] , 404 )
        self.assertEqual( self.post( self.user_cookie , path , name="   " )[ 0 ] , 400 )

        # An undo that finds a different name leaves it alone, and says what is there.
        status , reply = self.post( self.user_cookie , path , name="old" , expect="stale" )
        self.assertEqual( ( status , reply[ "name" ] ) , ( 409 , "bot" ) )

        status , _ = self.post( self.admin_cookie , f"/api/admin/keys/{key.id}/rename" , name="by admin" , expect="bot" )
        self.assertEqual( status , 200 )
        self.assertEqual( api_keys.get_api_key( self.store , key.id ).name , "by admin" )

        # A dead key keeps its history readable, so it can be tidied; a deleted one is gone.
        api_keys.revoke_api_key( self.store , key.id )
        self.assertEqual( self.post( self.user_cookie , path , name="retired" )[ 0 ] , 200 )
        api_keys.delete_api_key( self.store , key.id , self.user.id )
        self.assertEqual( self.post( self.user_cookie , path , name="gone" )[ 0 ] , 404 )

    def test_only_the_owner_touches_an_admins_keys( self ) -> None:
        """S3: revoking, deleting and restoring someone else's key follow the
        owner rule for the key's account. Before, any admin could kill another
        admin's keys, or bring back a key the owner had deleted."""
        third = users.create_user( self.store , "Third admin" , users.ROLE_ADMIN )
        for verb in ( "revoke" , "delete" ):
            for holder in ( self.owner.id , third.id ):
                with self.subTest( verb=verb , holder=holder ):
                    key = self.issued( holder )
                    status , reply = self.post( self.admin_cookie , f"/api/admin/keys/{key.id}/{verb}" )
                    self.assertEqual( status , 403 , reply )
                    self.assertTrue( api_keys.get_api_key( self.store , key.id ).live )
            self.assertEqual( self.post( self.admin_cookie , f"/api/admin/keys/{self.issued(self.user.id).id}/{verb}" )[ 0 ] , 200 )
            self.assertEqual( self.post( self.owner_cookie , f"/api/admin/keys/{self.issued(third.id).id}/{verb}" )[ 0 ] , 200 )

    def test_restoring_a_key_follows_its_account( self ) -> None:
        key = self.issued( self.owner.id )
        self.assertEqual( self.post( self.owner_cookie , f"/api/keys/{key.id}/delete" )[ 0 ] , 200 )
        status , reply = self.post( self.admin_cookie , f"/api/admin/keys/{key.id}/restore" )
        self.assertEqual( status , 403 , reply )
        self.assertTrue( api_keys.get_api_key( self.store , key.id ).deleted )
        self.assertEqual( self.post( self.owner_cookie , f"/api/keys/{key.id}/restore" )[ 0 ] , 200 )

    def test_only_the_owner_renames_an_admins_key( self ) -> None:
        """S14: an admin who is not the owner renames neither the owner's key
        nor another admin's. A non-owner admin renamed the owner's prod-deploy
        key to unused-delete-me, which could lead the owner to revoke the
        wrong one."""
        third = users.create_user( self.store , "Third admin" , users.ROLE_ADMIN )
        for holder in ( self.owner.id , third.id ):
            with self.subTest( holder=holder ):
                key = self.issued( holder )
                status , reply = self.post( self.admin_cookie , f"/api/admin/keys/{key.id}/rename" , name="unused-delete-me" )
                self.assertEqual( status , 403 , reply )
                self.assertNotEqual( api_keys.get_api_key( self.store , key.id ).name , "unused-delete-me" )
                self.assertEqual( self.post( self.owner_cookie , f"/api/admin/keys/{key.id}/rename" , name="kept" )[ 0 ] , 200 )
        key = self.issued( self.user.id )
        self.assertEqual( self.post( self.admin_cookie , f"/api/admin/keys/{key.id}/rename" , name="ci-2" )[ 0 ] , 200 )

    def test_what_the_owner_deleted_only_the_owner_restores( self ) -> None:
        """S14: the owner deleted admin Bob's key, Bob restored it, and it was
        live again. What Bob deleted himself, he may still put back."""
        key = self.issued( self.admin.id )
        self.assertEqual( self.post( self.owner_cookie , f"/api/admin/keys/{key.id}/delete" )[ 0 ] , 200 )
        for path in ( f"/api/keys/{key.id}/restore" , f"/api/admin/keys/{key.id}/restore" ):
            status , reply = self.post( self.admin_cookie , path )
            self.assertEqual( status , 403 , ( path , reply ) )
        self.assertTrue( api_keys.get_api_key( self.store , key.id ).deleted )
        self.assertEqual( self.post( self.owner_cookie , f"/api/admin/keys/{key.id}/restore" )[ 0 ] , 200 )
        self.assertEqual( self.post( self.admin_cookie , f"/api/keys/{key.id}/delete" )[ 0 ] , 200 )
        self.assertEqual( self.post( self.admin_cookie , f"/api/keys/{key.id}/restore" )[ 0 ] , 200 )

    def test_who_may_change_a_keys_expiry( self ) -> None:
        third = users.create_user( self.store , "Third admin" , users.ROLE_ADMIN )
        cases = [
            ( "your own" , self.user_cookie , self.user.id , "/api/keys/" , 200 ) ,
            ( "an admin's own, as an admin" , self.admin_cookie , self.admin.id , "/api/admin/keys/" , 200 ) ,
            ( "an admin for a user" , self.admin_cookie , self.user.id , "/api/admin/keys/" , 200 ) ,
            ( "the owner for an admin" , self.owner_cookie , self.admin.id , "/api/admin/keys/" , 200 ) ,
            ( "an admin for another admin" , self.admin_cookie , third.id , "/api/admin/keys/" , 403 ) ,
            ( "an admin for the owner" , self.admin_cookie , self.owner.id , "/api/admin/keys/" , 403 ) ,
            ( "a user on the admin route" , self.user_cookie , self.admin.id , "/api/admin/keys/" , 403 ) ,
            ( "someone else's on the own route" , self.user_cookie , self.admin.id , "/api/keys/" , 404 ) ,
        ]
        for name , cookie , holder , prefix , status in cases:
            with self.subTest( name ):
                key = self.issued( holder )
                self.assertEqual( self.post( cookie , f"{prefix}{key.id}/expiry" , expires_in_days=30 )[ 0 ] , status )
                stored = api_keys.get_api_key( self.store , key.id )
                self.assertEqual( stored.expires_at > key.expires_at + timedelta( days=1 ) , status == 200 )

    def test_changing_a_keys_expiry( self ) -> None:
        key = self.issued( self.user.id )
        path = f"/api/keys/{key.id}/expiry"
        for bad in ( {} , { "expires_in_days": -1 } , { "expires_in_days": 3651 } , { "expires_in_days": True } ):
            with self.subTest( bad ):
                self.assertEqual( self.post( self.user_cookie , path , **bad )[ 0 ] , 400 )

        status , reply = self.post( self.user_cookie , path , expires_in_days=0 )
        self.assertEqual( status , 200 )
        self.assertNotIn( "expires_at" , reply )

        # Revoking is final, so an edit cannot be the way back.
        api_keys.revoke_api_key( self.store , key.id )
        self.assertEqual( self.post( self.user_cookie , path , expires_in_days=30 )[ 0 ] , 400 )

        # Nor round an expiry.
        expired = self.issued( self.user.id )

        def lapse( record: dict ) -> None:
            record[ "expires_at" ] = to_iso( utc_now() - timedelta( minutes=1 ) )

        self.store.update_value( BUCKET_API_KEYS , expired.id , lapse )
        self.assertEqual( self.post( self.user_cookie , f"/api/keys/{expired.id}/expiry" , expires_in_days=30 )[ 0 ] , 400 )

    def test_a_key_cannot_extend_itself( self ) -> None:
        credential , key = api_keys.issue_api_key( self.store , self.owner.id , "script" , users.ROLE_ADMIN , 3600 )
        for prefix in ( "/api/keys/" , "/api/admin/keys/" ):
            with self.subTest( prefix ):
                status , _ = self.call( "POST" , f"{prefix}{key.id}/expiry" , key=credential , body={ "expires_in_days": 0 } )
                self.assertEqual( status , 403 )
        self.assertIsNotNone( api_keys.get_api_key( self.store , key.id ).expires_at )


class CeilingAndCascadeTest( RoutesTestCase ):
    def test_a_stored_role_that_is_not_one_fails_closed_to_viewer( self ) -> None:
        self.assertEqual( api_keys.narrow_role( users.ROLE_ADMIN , "bogus" ) , users.ROLE_VIEWER )
        self.assertEqual( api_keys.narrow_role( users.ROLE_ADMIN , users.ROLE_USER ) , users.ROLE_USER )
        self.assertEqual( api_keys.narrow_role( users.ROLE_USER , users.ROLE_ADMIN ) , users.ROLE_USER )
        self.assertEqual( api_keys.narrow_role( "bogus" , users.ROLE_ADMIN ) , users.ROLE_VIEWER )

    def test_revoking_a_key_clears_the_rights_of_the_keys_it_made( self ) -> None:
        _ , parent = api_keys.issue_api_key( self.store , self.owner.id , "parent" , users.ROLE_ADMIN , 3600 )
        _ , live = api_keys.issue_api_key( self.store , self.user.id , "live" , users.ROLE_USER , 3600 , minted_by_key=parent.id )
        _ , deleted = api_keys.issue_api_key( self.store , self.user.id , "deleted" , users.ROLE_USER , 3600 , minted_by_key=parent.id )
        for key in ( live , deleted ):
            with self.store.transaction() as tx:
                record = tx.get( BUCKET_API_KEYS , key.id )
                record[ "may_sign_in" ] = record[ "may_mint_keys" ] = True
                if key is deleted:
                    record[ "deleted_at" ] = to_iso( utc_now() )
                tx.put( BUCKET_API_KEYS , key.id , record )
        api_keys.revoke_api_key( self.store , parent.id )
        for key in ( live , deleted ):
            after = api_keys.get_api_key( self.store , key.id )
            self.assertTrue( after.revoked , key.name )
            self.assertFalse( after.may_sign_in or after.may_mint_keys , key.name )


if __name__ == "__main__":
    unittest.main()
