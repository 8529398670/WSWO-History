"""What a copy or a mirror of one account (app/models/user_data.py) does with
this app's own data.

This app keeps nothing that belongs to one person. Everything it adds to the
template is the instance's:

  - the play history (app/history/, a SQLite archive beside the instance's
    database) is the station's, read by everyone signed in to the instance.
    It is listed as not copied, so a copy or a mirror says why it was left.
  - the streaming services' keys (app/models/streaming.py) are the instance's
    credentials, and credentials are never registered.
  - playlists made from the archive live on the streaming service, not here.

An account's own uploads (for example a history.db waiting to be imported)
are ordinary files, copied and mirrored by the template's files part.

Imported by app/routes/history.py, so it is registered at startup.
"""
from __future__ import annotations

from app.models.user_data import register_user_data_not_copied

register_user_data_not_copied(
    "play_history",
    "the station's play history is shared by everyone in this instance, so the other account already sees it",
)
