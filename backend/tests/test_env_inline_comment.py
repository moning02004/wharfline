"""A comment after a value (` # …`) is a comment, as docker compose reads it, and stays a comment when deployed."""

import pytest

from app import bundles, executor
from app import store as s

CASES = [
    ("APP_HOST_PATTERN=10.0.0.%    # MySQL 앱 유저 접속 허용 대역", "10.0.0.%"),
    ("A=1 # note", "1"),
    ("A=1\t# tab before it", "1"),
    ("A=abc#123", "abc#123"),  # no space before #: part of the value
    ("A=#not-a-comment", "#not-a-comment"),
    ("A= # only a comment", ""),
    ("A='a # b' # note", "a # b"),  # inside quotes it is the value
    ('A="a # b"   # note', "a # b"),
    ("A='it''s'", "it''s"),  # quotes that don't make one pair stay as they are, as before
    ('A="say \\"hi\\"" # note', 'say \\"hi\\"'),  # an escaped quote doesn't end the value
    ("A='unclosed # x", "'unclosed"),
    ("export A=1 # note", "1"),
    ("A=  spaced value  ", "spaced value"),
    ("A=\"\"", ""),
    ("A='x'y", "'x'y"),
]


@pytest.mark.parametrize("line,value", CASES)
def test_values(line, value):
    assert s.env_line(line) == ("A" if not line.startswith("APP") else "APP_HOST_PATTERN", value)
    assert bundles.parse_env(line) == [[s.env_line(line)[0], value]]


def test_deployed_env_keeps_the_comment_as_a_comment():
    text = "# DB\nAPP_HOST_PATTERN=10.0.0.%    # MySQL 앱 유저 접속 허용 대역\nPASSWORD='p a$s' # 바꾸지 마세요\nPLAIN=1\n"
    vars_ = s.parse_env_text(text)
    assert vars_ == [["APP_HOST_PATTERN", "10.0.0.%"], ["PASSWORD", "p a$s"], ["PLAIN", "1"]]
    assert executor.env_file_text(vars_, layout=text) == (
        "# DB\nAPP_HOST_PATTERN=10.0.0.%  # MySQL 앱 유저 접속 허용 대역\nPASSWORD='p a$s'  # 바꾸지 마세요\nPLAIN=1\n")
    # docker --env-file reads everything after = as the value: no comment on a variable's line.
    assert executor.env_file_text(vars_, "docker", layout=text) == "# DB\nAPP_HOST_PATTERN=10.0.0.%\nPASSWORD=p a$s\nPLAIN=1\n"
    # A value changed in the editor keeps its line's comment.
    assert executor.env_file_text([["APP_HOST_PATTERN", "10.0.%"]], layout=text).splitlines()[1] == "APP_HOST_PATTERN=10.0.%  # MySQL 앱 유저 접속 허용 대역"


def test_saved_and_uploaded_sets(client, login):
    from tests.conftest import OWNER

    login(OWNER, sudo=True)
    text = "APP_HOST_PATTERN=10.0.0.%    # MySQL 앱 유저 접속 허용 대역\n"
    r = client.post("/api/envs", json={"name": "inline-comment", "vars": [], "text": text})
    assert r.status_code == 200, r.text
    values = client.get(f"/api/envs/{r.json()['id']}/values?purpose=edit").json()
    assert values["vars"] == [["APP_HOST_PATTERN", "10.0.0.%"]] and values["text"] == text
