"""Is this someone who may push to a Git repo? Asked in Git's own HTTP protocol, so any Git server will do.

`git push` over HTTP starts with GET <repo>/info/refs?service=git-receive-pack, which a server only answers for
a login that may push. Wharfline sends the same request with the caller's Authorization header. No host's own
API is used. The login is neither stored nor logged.

The caller must pass an address an Owner or Admin registered, never one taken from a request: the login goes there.
"""

from __future__ import annotations

import urllib.error
import urllib.request

TIMEOUT = 10
SERVICE = "git-receive-pack"


class Unreachable(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None  # a redirect could carry the login to another host


_opener = urllib.request.build_opener(_NoRedirect)


def _advertises_push(base: str, auth: str | None) -> bool:
    """Does the repo at `base` offer a push to this login (None: to anyone)?"""
    headers = {"User-Agent": "git/2 (wharfline)", "Accept": "*/*"} | ({"Authorization": auth} if auth else {})
    req = urllib.request.Request(f"{base}/info/refs?service={SERVICE}", headers=headers)
    try:
        with _opener.open(req, timeout=TIMEOUT) as res:
            # A 200 alone may be a sign-in page: only Git's own answer counts.
            kind = res.headers.get("Content-Type", "").split(";")[0].strip()
            return res.status == 200 and kind == f"application/x-{SERVICE}-advertisement" and res.read(64)[4:].startswith(f"# service={SERVICE}".encode())
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise Unreachable(str(e.code)) from e
        return False
    except (OSError, ValueError) as e:  # URLError and timeouts are OSErrors
        raise Unreachable(type(e).__name__) from e


def can_push(url: str, auth: str) -> bool:
    """May this login push to the registered repo at `url`? Raises Unreachable when the server can't tell."""
    for base in (f"{url}.git", url):  # most servers take both; some only one
        if _advertises_push(base, auth):
            # A server that lets anyone push says nothing about who is asking.
            return not _advertises_push(base, None)
    return False
