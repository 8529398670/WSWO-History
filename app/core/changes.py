"""Tells open pages that something they show has changed, so a screen stays up
to date with what other people (and background jobs) do, without polling.
server/changes/changes.go is the same thing for the Go template.

It sends a nudge, never the data: tell(scope, "jobs") puts the one word "jobs"
on the wire, and every page watching jobs reads its list again through the
route it always uses. That keeps access checks, paging and decryption in one
place, makes a missed nudge cost nothing, and means a nudge can go to everyone
in a scope: it says no more than "look again".

One stream per browser tab carries every topic that tab watches
(GET /api/changes?topics=jobs,files), so a page costs one connection however
many screens it keeps live. static/js/changes.js is the other half; see
references/architecture.md for adding a live screen.

The hubs live on the event loop, like app/core/sse.py. tell and
tell_everyone may be called from any thread: a plain-def route (which
Starlette runs in a worker thread) or a job hands its nudge over to the loop
main's lifespan gave the notifier. Go's Tell is safe from any goroutine the
same way.
"""
from __future__ import annotations

import asyncio
import re
from typing import Callable

from app.core import sse

# The name every nudge goes out under; its data is the topic.
EVENT = "change"

# How many topics one page may watch.
MAX_TOPICS = 32

# A topic is a fixed word chosen in code, like "jobs" or "files". Never an id
# or a name: it goes to everyone in the scope who asks for it.
TOPIC_PATTERN = re.compile( r"^[a-z][a-z0-9_]{0,39}$" )


def valid( topic: str ) -> bool:
    """Whether topic can be told and watched."""
    return TOPIC_PATTERN.fullmatch( topic ) is not None


def parse( text: str ) -> list[ str ] | None:
    """Read a page's comma-separated topics, in the order given and without
    repeats. None when there are none, too many, or one is not valid."""
    topics: list[ str ] = []
    for part in text.split( "," ):
        topic = part.strip()
        if not valid( topic ):
            return None
        if topic not in topics:
            topics.append( topic )
    if not topics or len( topics ) > MAX_TOPICS:
        return None
    return topics


class Notifier:
    """One stream hub per scope. What a page hears never crosses instances: a
    page joins its own scope's hub, and a change is told in the scope it
    happened in. A hub lives in this process, so it reaches nobody connected
    to another one."""

    def __init__( self , max_clients: int ) -> None:
        self.hubs = sse.Hubs( max_clients )
        # The event loop the pages are served on, set by main's lifespan: what
        # a thread hands its nudge to.
        self.loop: asyncio.AbstractEventLoop | None = None

    def tell( self , scope: str , topic: str ) -> None:
        """Nudge every page in scope that watches topic. Never blocks, and
        may be called from any thread."""
        if not valid( topic ):
            print( f"[changes] not a topic: {topic!r}" , flush=True )
            return
        if self.handed_over( self.tell , scope , topic ):
            return
        self.hubs.publish( scope , sse.event( EVENT , topic ) , EVENT , topic )

    def tell_everyone( self , topic: str ) -> None:
        """Nudge every page in every scope that watches topic: for what
        belongs to the whole server, like its background jobs. The route behind
        the topic still decides who may read it."""
        if not valid( topic ):
            print( f"[changes] not a topic: {topic!r}" , flush=True )
            return
        if self.handed_over( self.tell_everyone , topic ):
            return
        self.hubs.publish_all( sse.event( EVENT , topic ) , EVENT , topic )

    def tell_everyone_from_thread( self , topic: str ) -> None:
        """tell_everyone, kept for callers written before it was safe from
        any thread."""
        self.tell_everyone( topic )

    def handed_over( self , tell: Callable[ ... , None ] , *arguments: str ) -> bool:
        """True when the caller is not on the notifier's loop, after handing
        the call over to it: the hubs' queues belong to that loop and are not
        safe to touch from another thread. No loop yet (a test driving the hubs
        directly on its own loop) means the caller goes ahead itself. A thread
        with no loop set, or a closed one, is the server starting or on its way
        out: nobody is listening, and the nudge is dropped."""
        loop = self.loop
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and ( loop is None or running is loop ):
            return False
        if loop is not None:
            try:
                loop.call_soon_threadsafe( tell , *arguments )
            except RuntimeError:
                pass
        return True

    def join( self , scope: str , topics: list[ str ] ) -> tuple[ sse.Hub , sse.Client | None ]:
        """A slot on scope's hub for a page watching topics, and the hub it is
        on. The slot is None when there is none to give. Only the topics asked
        for reach the page; the opening "changed" always does."""
        wanted = set( topics )
        hub = self.hubs.for_key( scope )
        return hub , hub.join( lambda name , data: name != EVENT or data in wanted )

    def close( self ) -> None:
        """End every stream and refuse new ones; main calls it on shutdown,
        because a stream never finishes by itself."""
        self.hubs.close()
