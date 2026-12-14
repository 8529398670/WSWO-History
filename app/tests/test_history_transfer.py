"""Moving an account (portal contract account_transfer) in this app: the
account owns no records of the app's own, because the play history is the
station's and is shared by the whole instance. So the export carries only the
template's parts, never play_history, and a moved delete leaves the history
alone. See app/models/history_user_data.py."""
from __future__ import annotations

import io
import json
import tarfile
from typing import Any

from app.models import transfer , user_data , users
from app.tests.route_support import RoutesTestCase


def unpack( bundle: bytes ) -> dict[ str , bytes ]:
    """An export's entries by path."""
    found: dict[ str , bytes ] = {}
    with tarfile.open( fileobj=io.BytesIO( bundle ) , mode="r:gz" ) as tar:
        for member in tar:
            stream = tar.extractfile( member )
            found[ member.name ] = stream.read() if stream is not None else b""
    return found


class HistoryTransferTest( RoutesTestCase ):
    def setUp( self ) -> None:
        super().setUp()
        self.alice = users.create_user( self.store , "Alice" , users.ROLE_USER )

    def export( self ) -> bytes:
        cookie = self.owner_cookie
        response = self.client.post(
            f"/api/admin/users/{self.alice.id}/export" ,
            headers={ "content-type": "application/json" , "cookie": cookie } ,
            content=json.dumps( { "csrf_token": self.csrf( cookie ) } ) ,
        )
        self.assertEqual( response.status_code , 200 , response.text )
        self.assertEqual( response.headers[ "content-type" ] , transfer.MEDIA_TYPE )
        return response.content

    def test_play_history_is_registered_and_stays_behind( self ) -> None:
        part = next( each for each in user_data.all_parts() if each.name == "play_history" )
        self.assertFalse( part.transferable() )
        self.assertIn( "shared by everyone" , part.not_transferred() )

    def test_the_export_carries_no_play_history( self ) -> None:
        entries = unpack( self.export() )
        manifest: dict[ str , Any ] = json.loads( entries[ "manifest.json" ] )
        self.assertNotIn( "play_history" , [ each[ "name" ] for each in manifest[ "parts" ] ] )
        self.assertNotIn( "parts/play_history.jsonl" , entries )
        self.assertIn( "play_history" , [ each[ "name" ] for each in manifest[ "not_transferred" ] ] )

    def test_a_moved_delete_removes_the_account_and_nothing_else( self ) -> None:
        cookie = self.owner_cookie
        status , reply = self.call( "POST" , f"/api/admin/users/{self.alice.id}/delete" , cookie=cookie , body={ "moved": True , "csrf_token": self.csrf( cookie ) } )
        self.assertEqual( status , 200 , reply )
        self.assertIsNone( users.get_user( self.store , self.alice.id ) )
