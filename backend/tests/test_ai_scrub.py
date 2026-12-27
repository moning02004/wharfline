"""Nothing secret goes to an AI: values Wharfline stores, and anything shaped like a secret."""

import base64
import json
from urllib.parse import quote

import pytest

from app.ai.scrub import MASK, Scrubber

KNOWN = Scrubber(secrets=["S3cr3t!pa ss/x"], variables=[("DB_HOST", "db.internal.acme"), ("DB_PASSWORD", "abc"), ("PORT", "8080"), ("MODE", "production"), ("APP", "api-server")],
                 public=["api-server"])


@pytest.mark.parametrize("shown", ["S3cr3t!pa ss/x", quote("S3cr3t!pa ss/x", safe=""), base64.b64encode(b"S3cr3t!pa ss/x").decode(), json.dumps("S3cr3t!pa ss/x")])
def test_a_stored_secret_is_hidden_however_it_is_written(shown):
    assert KNOWN.text(f"값은 {shown} 이에요").count(MASK) == 1 and "S3cr3t" not in KNOWN.text(shown) and shown.strip('"') not in KNOWN.text(shown)


def test_variables_are_hidden_but_ordinary_words_and_public_names_stay():
    said = KNOWN.text("connect db.internal.acme:8080 as abc in production for api-server, abcde")
    assert said == f"connect {MASK}:8080 as {MASK} in production for api-server, abcde"


def test_a_switch_or_a_digit_is_no_secret_whatever_its_name():
    s = Scrubber(variables=[("TOKEN_LIMIT", "1"), ("USE_AUTH", "true"), ("DB_PASSWORD", "1234")])
    assert s.text("v1.1.0 on web-1 is true, 1234") == f"v1.1.0 on web-1 is true, {MASK}"
    assert s.text("TOKEN_LIMIT=1") == f"TOKEN_LIMIT={MASK}"


def test_a_secret_of_many_lines_is_hidden_line_by_line():
    s = Scrubber(secrets=["line-one-secret\nline-two-secret"])
    assert "secret" not in s.text("a line-two-secret b\nline-one-secret")


def test_the_longer_of_two_overlapping_secrets_goes_first():
    assert Scrubber(secrets=["hunter", "hunter-long-tail"]).text("hunter-long-tail") == MASK


SECRETS = [
    ("postgres://app:pw12345@db:5432/x", "pw12345"),
    ("redis://:onlypass@cache", "onlypass"),
    ("Authorization: Bearer abcdef1234567890", "abcdef1234567890"),
    ("curl -H 'Authorization: Basic dXNlcjpwYXNz' x", "dXNlcjpwYXNz"),
    ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.c2lnbmF0dXJl end", "eyJzdWIi"),
    ("using sk-ant-api03-AbCdEfGhIjKl", "AbCdEfGhIjKl"),
    ("ghp_abcdefghijklmnopqrst123456", "abcdefghijklmnop"),
    ("wfl_abcdefghijklmnopqrst123456", "abcdefghijklmnop"),
    ("AKIAIOSFODNN7EXAMPLE", "IOSFODNN7"),
    ("https://hooks.slack.com/services/T0/B0/zzz", "T0/B0"),
    ("DB_PASSWORD=hunter2", "hunter2"),
    ("  api_key: 'quoted value'", "quoted value"),
    ('{"clientSecret": "xyz123"}', "xyz123"),
    ("docker login --password hunter2 -u me", "hunter2"),
    ("MYSQL_ROOT_PASSWORD: hunter2", "hunter2"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\nAAAA\n-----END OPENSSH PRIVATE KEY-----", "b3Blbn"),
    ("-----BEGIN RSA PRIVATE KEY-----\ncut off", "cut off"),
    ("random Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNb here", "Zx9Qw8"),
]


@pytest.mark.parametrize("text,secret", SECRETS)
def test_shapes_of_secrets_are_hidden_even_when_unknown(text, secret):
    said = Scrubber().text(text)
    assert secret not in said and MASK in said


@pytest.mark.parametrize("text", [
    "unauthorized: authentication required",
    "Error response from daemon: manifest for ghcr.io/acme/api:v1.2.0 not found: manifest unknown",
    "curl: (22) The requested URL returned error: 502",
    "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "commit 77d1e0b2c3d4e5f60718293a4b5c6d7e8f901234",
    "basic health check failed",
    "failed: [web-1] => port is already allocated",
])
def test_what_explains_a_failure_stays_readable(text):
    assert Scrubber().text(text) == text


def test_data_is_scrubbed_all_the_way_down():
    assert KNOWN.data({"a": ["db.internal.acme", 3, {"b": "abc"}], "c": None}) == {"a": [MASK, 3, {"b": MASK}], "c": None}
