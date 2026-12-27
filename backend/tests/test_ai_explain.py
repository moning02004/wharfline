"""The causes the rules know, one real log line each."""

import pytest

from app.ai import explain

LINES = [
    ("write /var/lib/docker/tmp: no space left on device", "disk_full"),
    ("toomanyrequests: You have reached your pull rate limit", "rate_limit"),
    ("Error response from daemon: unauthorized: authentication required", "registry_auth"),
    ("denied: requested access to the resource is denied", "registry_auth"),
    ("Error response from daemon: manifest for ghcr.io/a/b:v9 not found: manifest unknown", "image_missing"),
    ("Bind for 0.0.0.0:80 failed: port is already allocated", "port"),
    ("container api exited with code 137", "memory"),
    ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?", "docker_down"),
    ("deploy@10.0.0.1: Permission denied (publickey).", "ssh_auth"),
    ('required variable DB_URL is missing a value: set it', "env_missing"),
    ("yaml: line 3: mapping values are not allowed in this context", "compose"),
    ("mkdir /srv/app: permission denied", "permission"),
    ("lookup ghcr.io: no such host", "dns"),
    ("curl: (22) The requested URL returned error: 502", "health"),
    ("container api-1 is unhealthy", "health"),
    ("fatal: [web-1]: UNREACHABLE! => connection timed out", "connection"),
]


@pytest.mark.parametrize("line,key", LINES)
def test_a_known_line_names_its_cause(line, key):
    cause, shown = explain.find_cause(["PLAY [web]", line, "failed=1"])
    assert cause and cause.key == key and shown == line


def test_the_name_of_a_step_is_not_the_cause():
    lines = ["TASK [레지스트리 로그인 (읽기 전용 토큰, permission denied 때)] ****", "curl: (22) The requested URL returned error: 502", "PLAY RECAP ****", "web-1 : ok=5 changed=1 unreachable=0 failed=1"]
    assert explain.find_cause(lines)[0].key == "health" and explain.find_cause(lines[2:]) == (None, "")


def test_the_command_itself_is_not_the_cause():
    assert explain.find_cause(["$ curl -fsS http://127.0.0.1/health", "ok"]) == (None, "")


def test_the_end_of_a_long_log_is_kept():
    text, cut = explain.excerpt([f"line {i}" for i in range(500)], 10)
    assert text.splitlines()[-1] == "line 499" and cut == 490
    assert explain.excerpt(["x" * 100] * 50, 50, 1000)[1] == 41
