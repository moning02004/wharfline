"""gitauth: the push check in Git's own HTTP protocol, against small servers that answer like real ones."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import gitauth

GOOD = "Basic Z29vZA=="
KIND = "application/x-git-receive-pack-advertisement"
REFS = b"001f# service=git-receive-pack\n0000"


@pytest.fixture
def server():
    """Starts servers: each gets answer(path, auth) -> (status, headers, body) and keeps the requests it saw."""
    running = []

    def start(answer):
        seen: list[tuple[str, str | None]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get("Authorization")
                seen.append((self.path, auth))
                status, headers, body = answer(self.path, auth)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        running.append(httpd)
        return f"http://127.0.0.1:{httpd.server_port}", seen

    yield start
    for httpd in running:
        httpd.shutdown()
        httpd.server_close()


def git_answer(auth, ok=GOOD):
    return (200, {"Content-Type": KIND}, REFS) if auth == ok else (401, {"WWW-Authenticate": "Basic"}, b"")


def test_a_login_that_may_push(server):
    url, seen = server(lambda path, auth: git_answer(auth))
    assert gitauth.can_push(f"{url}/group/sub/app", GOOD)  # any depth: no owner/name rule
    assert seen[0] == ("/group/sub/app.git/info/refs?service=git-receive-pack", GOOD)
    assert not gitauth.can_push(f"{url}/group/sub/app", "Basic wrong")


@pytest.mark.parametrize("status", [401, 403, 404])
def test_refusals(server, status):
    url, _ = server(lambda path, auth: (status, {}, b""))
    assert not gitauth.can_push(f"{url}/a/b", GOOD)


def test_servers_that_only_know_the_address_without_git(server):
    url, _ = server(lambda path, auth: git_answer(auth) if path.startswith("/a/_git/b/info") else (404, {}, b""))
    assert gitauth.can_push(f"{url}/a/_git/b", GOOD)


def test_a_sign_in_page_or_a_read_only_answer_is_not_a_yes(server):
    for kind, body in (("text/html", REFS), (KIND, b"<html>sign in</html>"),
                       ("application/x-git-upload-pack-advertisement", b"001e# service=git-upload-pack\n0000")):
        url, _ = server(lambda path, auth, kind=kind, body=body: (200, {"Content-Type": kind}, body))
        assert not gitauth.can_push(f"{url}/a/b", GOOD)


def test_a_server_anyone_may_push_to_proves_nothing(server):
    url, seen = server(lambda path, auth: (200, {"Content-Type": KIND}, REFS))
    assert not gitauth.can_push(f"{url}/a/b", GOOD)
    assert seen[-1][1] is None


def test_redirects_never_carry_the_login_along(server):
    other, seen = server(lambda path, auth: (200, {"Content-Type": KIND}, REFS))
    url, _ = server(lambda path, auth: (302, {"Location": other + path}, b""))
    assert not gitauth.can_push(f"{url}/a/b", GOOD)
    assert seen == []


def test_a_server_that_cannot_tell(server):
    url, _ = server(lambda path, auth: (503, {}, b""))
    for address in (url, "http://127.0.0.1:1"):
        with pytest.raises(gitauth.Unreachable):
            gitauth.can_push(f"{address}/a/b", GOOD)
