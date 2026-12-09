"""
One-time OAuth grant for Spotify and YouTube: `manage authorize spotify|youtube`.
Ported from _old/authorize.py.

Both services let an app search on its own credentials, but writing a playlist
into an account needs that account holder's own consent -- which can only be
given in a browser, once, by them. What comes back is a refresh token: a
long-lived string the server trades for a fresh access token whenever it needs
one. This script is how you get it.

    scripts/run.sh manage authorize spotify
    scripts/run.sh manage authorize youtube

Run it on a machine with a browser, after the client id and secret are saved
on the Streaming services card, and sign in as the listener whose account the
playlists should land in. The refresh token that comes back is saved into the
app's database, encrypted, with the other keys. It talks to nothing but the
service itself -- the loopback listener exists only because OAuth hands the
code back as a redirect, and it shuts down the moment it arrives.

Apple Music is not here because it cannot be: its per-listener token is issued
by MusicKit JS in a browser and there is no redirect flow to catch. the
Streaming services card takes the token once you have one.
"""
from __future__ import annotations

import base64
import http.server
import json
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

from app.core import encryption

# Loopback, and the IP literal rather than the name: Spotify stopped accepting
# "localhost" in redirect URIs, and Google treats the two as different strings.
# Whatever port you use here has to be registered with the service, exactly.
DEFAULT_PORT = 8888
REDIRECT_PATH = '/callback'

FLOWS = {
    'spotify': {
        'label': 'Spotify',
        'authorize_url': 'https://accounts.spotify.com/authorize',
        'token_url': 'https://accounts.spotify.com/api/token',
        'scope': 'playlist-modify-private playlist-modify-public',
        # Spotify wants the client id and secret as HTTP Basic on the token call.
        'basic_auth': True,
        'extra_authorize': {},
    },
    'youtube': {
        'label': 'YouTube',
        'authorize_url': 'https://accounts.google.com/o/oauth2/v2/auth',
        'token_url': 'https://oauth2.googleapis.com/token',
        'scope': 'https://www.googleapis.com/auth/youtube',
        'basic_auth': False,
        # Google only issues a refresh token when both of these are present, and
        # only on the *first* consent -- prompt=consent forces the screen every
        # time so a re-run does not silently return nothing.
        'extra_authorize': {'access_type': 'offline', 'prompt': 'consent'},
    },
}


class CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Catches the one redirect, hands the code to the main thread, stops."""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != REDIRECT_PATH:
            self.send_error(404)
            return

        params = urllib.parse.parse_qs(parsed.query)
        self.server.result = {key: values[0] for key, values in params.items()}

        ok = 'code' in self.server.result
        message = ("Authorized. Close this tab and go back to the terminal."
                   if ok else
                   f"Authorization failed: {self.server.result.get('error', 'unknown error')}")
        body = (f"<!doctype html><meta charset=utf-8>"
                f"<title>WSWO-LP</title>"
                f"<body style='font:16px system-ui;padding:3rem;max-width:34rem'>"
                f"<h1 style='font-size:1.2rem'>{message}</h1>").encode()

        self.send_response(200 if ok else 400)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

        self.server.done.set()

    def log_message(self, *args):
        pass        # The script prints its own progress.


def post_form(url, fields, headers=None):
    data = urllib.parse.urlencode(fields).encode()
    sent = {'Content-Type': 'application/x-www-form-urlencoded'}
    sent.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=sent, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', 'replace')[:500]
        sys.exit(f"\nToken exchange failed (HTTP {e.code}): {detail}")


def authorize(service, stored, port=DEFAULT_PORT, open_browser=True):
    """Runs the grant and returns the refresh token. stored is the service's
    saved fields (client_id, client_secret)."""
    flow = FLOWS[service]
    client_id = stored.get('client_id')
    client_secret = stored.get('client_secret')

    if not client_id or not client_secret:
        sys.exit(f"Save the {flow['label']} client id and client secret on the Streaming services card first.")

    redirect_uri = f"http://127.0.0.1:{port}{REDIRECT_PATH}"
    # Ties the redirect back to this run: without it, anything that can reach the
    # loopback port could feed the script a code of its choosing.
    state = encryption.url_token(24)

    query = {
        'client_id': client_id,
        'response_type': 'code',
        'redirect_uri': redirect_uri,
        'scope': flow['scope'],
        'state': state,
    }
    query.update(flow['extra_authorize'])
    authorize_url = f"{flow['authorize_url']}?{urllib.parse.urlencode(query)}"

    server = http.server.HTTPServer(('127.0.0.1', port), CallbackHandler)
    server.result = None
    server.done = threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    print(f"\nAuthorizing {flow['label']}.")
    print(f"  redirect URI:  {redirect_uri}")
    print(f"  (this exact string must be registered in the {flow['label']} console)\n")

    if not open_browser or not webbrowser.open(authorize_url):
        print("Open this in a browser, signed in as the listener whose account you want:\n")
        print(f"  {authorize_url}\n")
    else:
        print("A browser window should have opened. Sign in and approve.\n")

    print("Waiting for the redirect ... (Ctrl-C to give up)")
    try:
        server.done.wait()
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")
    finally:
        server.shutdown()

    result = server.result or {}
    if 'code' not in result:
        sys.exit(f"Authorization failed: {result.get('error', 'no code returned')}")
    if result.get('state') != state:
        sys.exit("State mismatch -- the redirect did not come from the request this command made.")

    fields = {
        'grant_type': 'authorization_code',
        'code': result['code'],
        'redirect_uri': redirect_uri,
    }
    headers = {}
    if flow['basic_auth']:
        pair = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        headers['Authorization'] = f"Basic {pair}"
    else:
        fields['client_id'] = client_id
        fields['client_secret'] = client_secret

    payload = post_form(flow['token_url'], fields, headers)
    refresh = payload.get('refresh_token')
    if not refresh:
        sys.exit("No refresh token came back. For Google this usually means the account "
                 "has already granted consent -- revoke it at "
                 "https://myaccount.google.com/permissions and run this again.")
    return refresh
