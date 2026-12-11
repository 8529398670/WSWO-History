"""
Streaming service adapters. Ported from _old/services.py.

Two jobs, deliberately separated because they have very different costs:

  RESOLVE  -- turn "artist + title" text into that service's stable track id.
              Apple needs no key at all. Spotify and YouTube do, but only the
              cheap app-level kind (client id/secret, API key): no user, no
              consent screen, nothing to expire on a person.

  CREATE   -- write a playlist into a *user's* account. This is a different
              animal: it needs that user's own OAuth grant on top of the app
              credentials, and for Apple it needs a paid developer membership.

Credentials are no longer environment variables: the owner or an instance
admin enters them on the Streaming services card, they are stored encrypted in
each instance's own database (app/models/streaming.py), and whoever calls in
here names the instance first with using() (streaming.credentials does it for
a store).

Everything here degrades to None or NotConfigured when the credentials are
missing, and nothing in the app depends on any of it succeeding. With no keys
set the archive behaves exactly as it did before this module existed -- Apple
links resolve, the other two fall back to search URLs.

The point of resolving early, long before any playlist can be created, is that
ids are the part that takes time: the whole archive has to be walked once,
slowly, inside somebody's rate limit. Once the ids are in the database and in
the CSV, building a playlist is one API call over a list you already have.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

USER_AGENT = 'WSWO-LP-History'
HTTP_TIMEOUT = 15


class NotConfigured(Exception):
    """Raised when an operation needs credentials that are not set."""


class ServiceError(Exception):
    """A service answered, but with an error. The message carries its body."""


# ==========================================
# Credentials
# ==========================================
# The fields each service can be given, and whether each is a secret (never
# shown again once saved) or a plain setting. Nothing here is ever logged, and
# describe() reports only whether a field is set.
#
# Apple's developer token is pasted in ready-made: signing one here would need
# an ECDSA library, and this app keeps every crypto primitive in
# app/core/encryption.py.
CREDENTIALS = {
    'apple': {
        'developer_token': True,
        'music_user_token': True,
    },
    'spotify': {
        'client_id': False,
        'client_secret': True,
        'refresh_token': True,
    },
    'youtube': {
        'api_key': True,
        'client_id': False,
        'client_secret': True,
        'refresh_token': True,
    },
}

# Whose credentials the calls in this thread or task use: the instance's
# scope, and a function returning its {service: {field: value}}. Each instance
# has its own keys, so there is no default: outside using(), every service is
# simply not configured. The source is read on every call, so a key saved on
# the Streaming services card works at the next lookup, with no restart.
_current = contextvars.ContextVar('streaming_credentials', default=None)

# history.storefront and history.youtube_daily_searches, kept current by main.
# Container-wide: they come from config.yaml, not from any instance.
settings = {'storefront': 'us', 'youtube_daily_searches': 80}


@contextlib.contextmanager
def using(scope, source):
    """Run the block with one instance's credentials: scope keys its cached
    tokens, and source() returns its stored fields."""
    token = _current.set((scope, source))
    try:
        yield
    finally:
        _current.reset(token)


def _scope():
    current = _current.get()
    return current[0] if current else None


def creds(service):
    """Current credential values for a service, missing ones absent entirely."""
    current = _current.get()
    stored = ((current[1]() if current else None) or {}).get(service) or {}
    return {field: value.strip() for field, value in stored.items()
            if field in CREDENTIALS.get(service, {}) and isinstance(value, str) and value.strip()}


# ==========================================
# HTTP
# ==========================================
def _request(url, method='GET', headers=None, body=None, timeout=HTTP_TIMEOUT):
    """
    One JSON call. Transport failures raise (the caller backs off and retries
    later); an HTTP error status raises ServiceError carrying the response body,
    because these APIs put the actual reason in there -- "quota exceeded" and
    "bad token" both arrive as a 403 and only the body tells them apart.
    """
    data = None
    sent = dict(headers or {})
    sent.setdefault('User-Agent', USER_AGENT)
    sent.setdefault('Accept', 'application/json')

    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode('utf-8')
            sent.setdefault('Content-Type', 'application/json')
        elif isinstance(body, str):
            data = body.encode('utf-8')
        else:
            data = body

    request = urllib.request.Request(url, data=data, headers=sent, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = e.read().decode('utf-8', 'replace')[:600]
        except Exception:
            pass
        raise ServiceError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}: {detail}")

    if not raw:
        return {}
    return json.loads(raw.decode('utf-8'))


def _form(url, fields, headers=None, timeout=HTTP_TIMEOUT):
    sent = dict(headers or {})
    sent['Content-Type'] = 'application/x-www-form-urlencoded'
    return _request(url, 'POST', sent, urllib.parse.urlencode(fields), timeout)


# ==========================================
# Token cache
# ==========================================
# Access tokens last an hour and are handed out per app, not per call. Refetching
# one on every lookup would triple the request count on a resolver that is
# already pacing itself to stay inside a rate limit. Keyed by the instance's
# scope as well, so one instance never uses a token minted from another's keys.
_tokens = {}
_token_lock = threading.Lock()


def _cached_token(key, mint, skew=60):
    scope = _scope()
    if scope is None:
        raise NotConfigured("No instance's streaming keys are in use here.")
    key = (scope, key)
    with _token_lock:
        entry = _tokens.get(key)
        if entry and entry[1] - skew > time.time():
            return entry[0]

    # Minted outside the lock: this is a network call, and holding a global lock
    # across it would stall every other service's resolver behind one slow POST.
    token, ttl = mint()

    with _token_lock:
        _tokens[key] = (token, time.time() + ttl)
    return token


def forget_tokens(scope=None):
    """Drops one instance's cached access tokens (scope, or else the one in
    use); used after a 401, or a changed key, so the next call re-mints."""
    scope = scope if scope is not None else _scope()
    if scope is None:
        return
    with _token_lock:
        for key in [key for key in _tokens if key[0] == scope]:
            del _tokens[key]


# ==========================================
# Match scoring
# ==========================================
# A resolved id is about to be written into somebody's playlist, so a wrong
# match costs more here than it does on a search button -- a search that misses
# shows a page of near-misses the listener can judge, a playlist just silently
# contains the wrong song. Every resolver scores what came back against what was
# asked for, and the score is stored alongside the id so a later pass can raise
# the bar without re-querying anything.
_PAREN = re.compile(r'\s*[\(\[][^)\]]*[\)\]]')
_NOISE = re.compile(r'\b(remaster(ed)?|mono|stereo|single version|album version|'
                    r'radio edit|live|bonus track|digitally remastered|\d{4} mix)\b')
_PUNCT = re.compile(r'[^a-z0-9 ]+')
_FEAT = re.compile(r'\s*(feat\.?|featuring|ft\.?|with)\s+.*$')


def normalize(value):
    """Folds a title or artist to the part worth comparing."""
    text = unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode()
    text = text.lower().replace('&', ' and ')
    text = _PAREN.sub(' ', text)
    text = _FEAT.sub(' ', text)
    text = _NOISE.sub(' ', text)
    text = _PUNCT.sub(' ', text)
    return ' '.join(text.split())


def match_score(want_title, want_artist, got_title, got_artist):
    """
    0.0 to 1.0 on how well a result matches the request. Title is weighted
    heavier than artist because the station's artist field carries the junk --
    "The Beatles" vs "Beatles", two names in one field, a DJ's name on a liner --
    while its titles are clean.
    """
    title = SequenceMatcher(None, normalize(want_title), normalize(got_title)).ratio()
    wanted_artist, found_artist = normalize(want_artist), normalize(got_artist)

    if not wanted_artist or not found_artist:
        return round(title * 0.85, 3)

    artist = SequenceMatcher(None, wanted_artist, found_artist).ratio()
    # One name containing the other ("Diana Ross" / "Diana Ross & The Supremes")
    # is a hit, not the 0.6 the raw ratio gives it.
    if wanted_artist in found_artist or found_artist in wanted_artist:
        artist = max(artist, 0.92)

    return round(title * 0.65 + artist * 0.35, 3)


# A match below this is stored but flagged, and playlist building skips it by
# default. Measured against this archive: real matches land above 0.85, and the
# band underneath is mostly cover versions and same-title-different-song.
GOOD_MATCH = 0.72


# ==========================================
# Apple Music
# ==========================================
# Resolution is the endpoint the app already used before this module: public,
# keyless, rate limited to roughly 20 calls a minute per address. The only
# change is that the track id is now kept, not just the URL -- the id is what
# the playlist endpoint takes, and it cannot be recovered from a search later
# without spending the whole rate limit again.
ITUNES_SEARCH_URL = 'https://itunes.apple.com/search'
APPLE_API = 'https://api.music.apple.com/v1'

# trackViewUrl looks like .../album/name/1443423089?i=1443423093 -- the `i` is
# the song, the path id is the album it was found on.
_APPLE_ID_IN_URL = re.compile(r'[?&]i=(\d+)')


def apple_resolve(title, artist, country='us', timeout=HTTP_TIMEOUT):
    term = ' '.join(part for part in ((artist or '').strip(), (title or '').strip()) if part)
    if not term:
        return None

    query = urllib.parse.urlencode({'term': term, 'entity': 'song', 'limit': 5, 'country': country})
    payload = _request(f"{ITUNES_SEARCH_URL}?{query}", timeout=timeout)

    best = None
    for result in payload.get('results') or []:
        url = result.get('trackViewUrl')
        track_id = result.get('trackId')
        if not url or not track_id:
            continue

        score = match_score(title, artist, result.get('trackName'), result.get('artistName'))
        if best and score <= best['score']:
            continue

        best = {
            # Apple appends &uo=4, an affiliate/analytics marker that is not ours
            # to pass on. The link works without it.
            'id': str(track_id),
            'url': url.split('&uo=')[0],
            'uri': apple_app_uri(str(track_id), country),
            'title': result.get('trackName'),
            'artist': result.get('artistName'),
            'album': result.get('collectionName'),
            'score': score,
            'extra': {
                'collectionId': result.get('collectionId'),
                'durationMs': result.get('trackTimeMillis'),
                'storefront': country,
            },
        }
    return best


def apple_web_url(track_id, country='us'):
    # The /song/ form redirects to the album page the track lives on, and is a
    # universal link, so it opens the app rather than the website.
    return f"https://music.apple.com/{country}/song/{track_id}"


def apple_app_uri(track_id, country='us'):
    # music:// carries the same path. Unlike the search page, this one launches.
    return f"music://music.apple.com/{country}/song/{track_id}"


def apple_search_url(term, country='us'):
    return f"https://music.apple.com/{country}/search?term={urllib.parse.quote(term)}"


def apple_id_from_url(url):
    """Recovers a song id from a stored trackViewUrl, so the existing cache does
    not have to be resolved a second time to gain ids."""
    found = _APPLE_ID_IN_URL.search(url or '')
    return found.group(1) if found else None


def apple_developer_token():
    """The app-level half of Apple's auth: a MusicKit JWT, generated with the
    team's key and pasted in on the Streaming services card."""
    token = creds('apple').get('developer_token')
    if not token:
        raise NotConfigured("Apple Music needs a developer token.")
    return token


def apple_create_playlist(name, track_ids, description=None, public=False):
    """
    Creates the playlist in the signed-in listener's Apple Music library.

    `public` is accepted for a uniform signature and ignored: a library playlist
    is private, and sharing one is a separate action the listener takes in the
    app.
    """
    config = creds('apple')
    user_token = config.get('music_user_token')
    if not user_token:
        raise NotConfigured(
            "Apple Music playlist creation needs a music user token -- a "
            "per-listener token that only MusicKit JS can produce, in a browser, "
            "after the listener signs in.")

    headers = {
        'Authorization': f"Bearer {apple_developer_token()}",
        'Music-User-Token': user_token,
    }
    body = {
        'attributes': {'name': name, 'description': description or ''},
        'relationships': {
            'tracks': {'data': [{'id': str(i), 'type': 'songs'} for i in track_ids]}
        },
    }

    payload = _request(f"{APPLE_API}/me/library/playlists", 'POST', headers, body)
    entries = payload.get('data') or [{}]
    playlist_id = entries[0].get('id')

    return {
        'service': 'apple',
        'id': playlist_id,
        # A library playlist has no public web URL; this opens it in the app.
        'url': f"music://music.apple.com/library/playlist/{playlist_id}" if playlist_id else None,
        'added': len(track_ids),
        'skipped': 0,
    }


# ==========================================
# Spotify
# ==========================================
# The cheapest of the three to set up: a free developer account, a client id and
# secret, no review process. Searching needs only those (client credentials).
# Creating a playlist needs a listener's own grant on top, which is the refresh
# token `manage authorize spotify` obtains once.
SPOTIFY_TOKEN_URL = 'https://accounts.spotify.com/api/token'
SPOTIFY_API = 'https://api.spotify.com/v1'
SPOTIFY_MAX_URIS = 100      # Per add-tracks call, their documented ceiling.


def _spotify_basic(config):
    pair = f"{config['client_id']}:{config['client_secret']}".encode()
    return {'Authorization': 'Basic ' + base64.b64encode(pair).decode()}


def spotify_app_token():
    """App-level token. Enough to search; cannot touch anybody's account."""
    config = creds('spotify')
    if not (config.get('client_id') and config.get('client_secret')):
        raise NotConfigured("Spotify needs a client id and client secret.")

    def mint():
        payload = _form(SPOTIFY_TOKEN_URL, {'grant_type': 'client_credentials'},
                        _spotify_basic(config))
        return payload['access_token'], int(payload.get('expires_in', 3600))

    return _cached_token('spotify:app', mint)


def spotify_user_token():
    """Listener-level token, refreshed from the stored grant."""
    config = creds('spotify')
    if not config.get('refresh_token'):
        raise NotConfigured(
            "Spotify playlist creation needs a refresh token -- the listener's own "
            "grant, obtained once with `manage authorize spotify`.")
    if not (config.get('client_id') and config.get('client_secret')):
        raise NotConfigured("Spotify needs a client id and client secret.")

    def mint():
        payload = _form(SPOTIFY_TOKEN_URL,
                        {'grant_type': 'refresh_token', 'refresh_token': config['refresh_token']},
                        _spotify_basic(config))
        return payload['access_token'], int(payload.get('expires_in', 3600))

    return _cached_token('spotify:user', mint)


def spotify_resolve(title, artist, country='us', timeout=HTTP_TIMEOUT):
    token = spotify_app_token()
    market = (country or 'us').upper()

    # Field filters rather than free text: they are what keeps a two-word title
    # from landing on a band of the same name. Quotes are stripped because an
    # unbalanced one is a syntax error in their query language.
    clean = lambda value: str(value or '').replace('"', ' ').replace(':', ' ').strip()
    terms = [f'track:{clean(title)}']
    if clean(artist):
        terms.append(f'artist:{clean(artist)}')

    query = urllib.parse.urlencode({
        'q': ' '.join(terms), 'type': 'track', 'limit': 5, 'market': market,
    })
    payload = _request(f"{SPOTIFY_API}/search?{query}",
                       headers={'Authorization': f"Bearer {token}"}, timeout=timeout)

    best = None
    for item in ((payload.get('tracks') or {}).get('items') or []):
        track_id = item.get('id')
        if not track_id:
            continue

        names = ', '.join(a.get('name', '') for a in item.get('artists') or [])
        score = match_score(title, artist, item.get('name'), names)
        if best and score <= best['score']:
            continue

        best = {
            'id': track_id,
            'url': spotify_web_url(track_id),
            'uri': spotify_app_uri(track_id),
            'title': item.get('name'),
            'artist': names,
            'album': (item.get('album') or {}).get('name'),
            'score': score,
            'extra': {'durationMs': item.get('duration_ms'), 'isrc': (item.get('external_ids') or {}).get('isrc')},
        }
    return best


def spotify_web_url(track_id):
    return f"https://open.spotify.com/track/{track_id}"


def spotify_app_uri(track_id):
    # The URI form the desktop and mobile apps register. Also what the playlist
    # add-tracks endpoint takes -- it wants URIs, not bare ids.
    return f"spotify:track:{track_id}"


def spotify_search_url(term):
    return f"https://open.spotify.com/search/{urllib.parse.quote(term)}"


def spotify_create_playlist(name, track_ids, description=None, public=False):
    token = spotify_user_token()
    headers = {'Authorization': f"Bearer {token}"}

    me = _request(f"{SPOTIFY_API}/me", headers=headers)
    playlist = _request(f"{SPOTIFY_API}/users/{urllib.parse.quote(me['id'])}/playlists", 'POST', headers,
                        {'name': name, 'public': bool(public),
                         'description': description or 'Built from the WSWO-LP 97.3 play archive.'})

    uris = [spotify_app_uri(i) for i in track_ids]
    for start in range(0, len(uris), SPOTIFY_MAX_URIS):
        _request(f"{SPOTIFY_API}/playlists/{playlist['id']}/tracks", 'POST', headers,
                 {'uris': uris[start:start + SPOTIFY_MAX_URIS]})

    return {
        'service': 'spotify',
        'id': playlist['id'],
        'url': (playlist.get('external_urls') or {}).get('spotify'),
        'added': len(uris),
        'skipped': 0,
    }


# ==========================================
# YouTube
# ==========================================
# The awkward one, and the reason is quota rather than money. A Google Cloud
# project gets 10,000 units a day for free, and search.list costs 100 of them --
# so a hundred lookups a day, total, however many keys you rotate. Resolving an
# archive of a few thousand tracks is therefore a matter of weeks, not an
# afternoon, and the resolver has to budget rather than pace.
#
# Writing is cheaper per call but adds up: creating a playlist is 50 units and
# every single track added is another 50, so a 40-track playlist costs 2,050 --
# a fifth of the day's quota for one playlist.
YOUTUBE_API = 'https://www.googleapis.com/youtube/v3'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
YOUTUBE_SEARCH_UNITS = 100
YOUTUBE_WRITE_UNITS = 50
YOUTUBE_DAILY_UNITS = 10000
DEFAULT_YOUTUBE_DAILY_SEARCHES = 80     # Leaves ~2,000 units for playlist writes.
YOUTUBE_ANON_MAX = 50                   # watch_videos ignores ids past the 50th.

# Category 10 is Music. Without it the top result for an oldies title is often a
# lyric video, a reaction, or a full-album upload rather than the song.
YOUTUBE_MUSIC_CATEGORY = '10'


def youtube_daily_search_budget():
    return max(0, int(settings.get('youtube_daily_searches', DEFAULT_YOUTUBE_DAILY_SEARCHES)))


def youtube_resolve(title, artist, country='us', timeout=HTTP_TIMEOUT):
    config = creds('youtube')
    if not config.get('api_key'):
        raise NotConfigured("YouTube search needs an API key.")

    term = ' '.join(part for part in ((artist or '').strip(), (title or '').strip()) if part)
    if not term:
        return None

    query = urllib.parse.urlencode({
        'part': 'snippet', 'type': 'video', 'maxResults': 5, 'q': term,
        'videoCategoryId': YOUTUBE_MUSIC_CATEGORY,
        'regionCode': (country or 'us').upper(),
        'key': config['api_key'],
    })
    payload = _request(f"{YOUTUBE_API}/search?{query}", timeout=timeout)

    best = None
    for item in payload.get('items') or []:
        video_id = (item.get('id') or {}).get('videoId')
        if not video_id:
            continue

        snippet = item.get('snippet') or {}
        # YouTube titles are "Artist - Title (Official Video)", one field, so the
        # comparison gets the whole string for both halves and lets the
        # normalizer sort it out.
        heading = snippet.get('title') or ''
        score = match_score(title, artist, heading, snippet.get('channelTitle') or heading)
        if best and score <= best['score']:
            continue

        best = {
            'id': video_id,
            'url': youtube_web_url(video_id),
            'uri': youtube_app_uri(video_id),
            'title': heading,
            'artist': snippet.get('channelTitle'),
            'album': None,
            'score': score,
            'extra': {'channelId': snippet.get('channelId'), 'publishedAt': snippet.get('publishedAt')},
        }
    return best


def youtube_web_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def youtube_app_uri(video_id):
    return f"vnd.youtube://{video_id}"


def youtube_search_url(term):
    return f"https://www.youtube.com/results?search_query={urllib.parse.quote(term)}"


def youtube_anonymous_playlist(video_ids):
    """
    A playlist with no key, no account and no quota at all.

    watch_videos builds a temporary playlist out of the ids in the URL. It is
    not a documented endpoint and could stop working without notice, which is
    exactly why it is offered next to the CSV rather than as the main path -- but
    it is the only way in this file to get a working playlist today with nothing
    configured, and it costs nothing to try.
    """
    ids = [i for i in video_ids if i][:YOUTUBE_ANON_MAX]
    if not ids:
        return None
    return 'https://www.youtube.com/watch_videos?video_ids=' + ','.join(ids)


def youtube_user_token():
    config = creds('youtube')
    missing = [name for name in ('client_id', 'client_secret', 'refresh_token') if not config.get(name)]
    if missing:
        raise NotConfigured(
            "YouTube playlist creation needs a client id, client secret and refresh "
            f"token (missing: {', '.join(missing)}).")

    def mint():
        payload = _form(GOOGLE_TOKEN_URL, {
            'grant_type': 'refresh_token',
            'refresh_token': config['refresh_token'],
            'client_id': config['client_id'],
            'client_secret': config['client_secret'],
        })
        return payload['access_token'], int(payload.get('expires_in', 3600))

    return _cached_token('youtube:user', mint)


def youtube_create_playlist(name, track_ids, description=None, public=False):
    token = youtube_user_token()
    headers = {'Authorization': f"Bearer {token}"}

    playlist = _request(f"{YOUTUBE_API}/playlists?part=snippet,status", 'POST', headers, {
        'snippet': {'title': name,
                    'description': description or 'Built from the WSWO-LP 97.3 play archive.'},
        'status': {'privacyStatus': 'public' if public else 'private'},
    })
    playlist_id = playlist['id']

    # No bulk insert exists: one call, and 50 units, per track. A failure part
    # way through leaves a real playlist holding however many made it, so the
    # count is reported rather than the whole thing rolled back.
    added, skipped = 0, 0
    for video_id in track_ids:
        try:
            _request(f"{YOUTUBE_API}/playlistItems?part=snippet", 'POST', headers, {
                'snippet': {'playlistId': playlist_id, 'resourceId':
                            {'kind': 'youtube#video', 'videoId': video_id}},
            })
            added += 1
        except ServiceError:
            # Almost always a video that went private or was taken down between
            # resolution and now. One dead id should not lose the playlist.
            skipped += 1

    return {
        'service': 'youtube',
        'id': playlist_id,
        'url': f"https://www.youtube.com/playlist?list={playlist_id}",
        'added': added,
        'skipped': skipped,
    }


# ==========================================
# Registry
# ==========================================
# Everything above is reached through this table. Adding a fourth service means
# adding a row here and its four functions -- nothing in backup.py or server.py
# names a service directly.
SERVICES = {
    'apple': {
        'label': 'Apple Music',
        'id_label': 'Apple Song ID',
        'resolve': apple_resolve,
        'web_url': apple_web_url,
        'app_uri': apple_app_uri,
        'search_url': apple_search_url,
        'create_playlist': apple_create_playlist,
        # Resolution needs no credentials, so it runs out of the box.
        'resolve_needs': (),
        'create_needs': ('developer_token', 'music_user_token'),
        # Apple's search API is roughly 20 calls a minute per address.
        'pace': 4.0,
        'daily_cap': None,
        'storefront': True,
    },
    'spotify': {
        'label': 'Spotify',
        'id_label': 'Spotify Track ID',
        'resolve': spotify_resolve,
        'web_url': spotify_web_url,
        'app_uri': spotify_app_uri,
        'search_url': spotify_search_url,
        'create_playlist': spotify_create_playlist,
        'resolve_needs': ('client_id', 'client_secret'),
        'create_needs': ('client_id', 'client_secret', 'refresh_token'),
        # Their limit is a rolling 30-second window, generous enough that this
        # is politeness rather than necessity.
        'pace': 0.5,
        'daily_cap': None,
        'storefront': False,
    },
    'youtube': {
        'label': 'YouTube',
        'id_label': 'YouTube Video ID',
        'resolve': youtube_resolve,
        'web_url': youtube_web_url,
        'app_uri': youtube_app_uri,
        'search_url': youtube_search_url,
        'create_playlist': youtube_create_playlist,
        'resolve_needs': ('api_key',),
        'create_needs': ('client_id', 'client_secret', 'refresh_token'),
        'pace': 1.0,
        'daily_cap': youtube_daily_search_budget,
        'storefront': False,
    },
}

ORDER = ['apple', 'spotify', 'youtube']


def can_resolve(service):
    spec = SERVICES.get(service)
    if not spec:
        return False
    config = creds(service)
    return all(config.get(field) for field in spec['resolve_needs'])


def can_create(service):
    spec = SERVICES.get(service)
    if not spec:
        return False
    config = creds(service)
    return all(config.get(field) for field in spec['create_needs'])


def resolving_services():
    return [name for name in ORDER if can_resolve(name)]


def daily_cap(service):
    cap = SERVICES.get(service, {}).get('daily_cap')
    return cap() if callable(cap) else cap


def resolve(service, title, artist, country='us'):
    """Looks one track up in one service. None means "not in the catalogue"."""
    spec = SERVICES.get(service)
    if not spec:
        raise NotConfigured(f"Unknown service: {service}")
    if not can_resolve(service):
        raise NotConfigured(f"{spec['label']} search is not configured.")

    # Every resolver takes the region, even the ones that only use it to pick a
    # search market rather than a storefront.
    return spec['resolve'](title, artist, country)


def create_playlist(service, name, track_ids, description=None, public=False):
    spec = SERVICES.get(service)
    if not spec:
        raise NotConfigured(f"Unknown service: {service}")
    if not track_ids:
        raise ServiceError("No resolved tracks to add.")
    return spec['create_playlist'](name, track_ids, description, public)


def describe():
    """
    What each service can do right now, for /api/status and the UI.

    Reports presence, never values -- these are secrets, and this response is
    served to everyone signed in.
    """
    report = {}
    for name in ORDER:
        spec = SERVICES[name]
        config = creds(name)
        report[name] = {
            'label': spec['label'],
            'canResolve': can_resolve(name),
            'canCreate': can_create(name),
            'missingForResolve': [f for f in spec['resolve_needs'] if not config.get(f)],
            'missingForCreate': [f for f in spec['create_needs'] if not config.get(f)],
            'fields': {f: bool(config.get(f)) for f in CREDENTIALS[name]},
            'dailySearchCap': daily_cap(name),
        }
    # The one path that needs nothing at all, so the UI can offer it regardless.
    # Guarded rather than assumed: this feeds /api/status, and a KeyError here
    # would take the whole page down over a cosmetic flag.
    if 'youtube' in report:
        report['youtube']['anonymousPlaylist'] = True
    return report
