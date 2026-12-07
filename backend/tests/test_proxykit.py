"""A new server can come with an nginx reverse proxy (/srv/nginx) and the scripts that add sites with https."""

import base64
import re
import subprocess

import pytest

from app import proxykit, serverinit
from tests.conftest import OWNER
from tests.test_serverinit import IMAGE, URL, _body, _inventory


def test_the_proxy_is_a_choice_and_comes_before_the_agent():
    assert proxykit.install_lines() and serverinit.PROXY_STEP not in serverinit.step_names(False)
    assert serverinit.step_names(True, True)[-3:] == ["sudo 권한", serverinit.PROXY_STEP, "에이전트"]
    assert "/srv/nginx" not in serverinit.init_script("deploy", "/srv", False, URL, IMAGE)
    text = serverinit.init_script("deploy", "/srv", False, URL, IMAGE, proxy=True, proxy_email="ops@acme.kr")
    assert text.index(serverinit.MARK + serverinit.PROXY_STEP) < text.index(serverinit.MARK + "에이전트")


def test_every_kit_file_is_written_as_it_is_and_the_sites_are_kept():
    text = "\n".join(proxykit.install_lines("ops@acme.kr"))
    for path, mode in proxykit.FILES:
        m = re.search(rf"echo (\S+) \| base64 -d > /srv/nginx/{re.escape(path)}\.tmp && chmod {mode:o} ", text)
        assert m, path
        assert base64.b64decode(m.group(1)) == (proxykit.HERE / path).read_bytes()
    # what the sites made is never overwritten: their targets, nginx files, certificates, and .env once it exists
    assert not re.search(r"> /srv/nginx/(sites/|certbot/|\.env)", text)
    assert "[ -f /srv/nginx/.env ] || cp /srv/nginx/env.example /srv/nginx/.env" in text
    assert "LETSENCRYPT_EMAIL=ops@acme.kr" in text
    assert "certbot/conf" not in text.split("chown -R")[1].split("\n")[0]  # the keys stay root's


def test_a_proxy_that_cannot_start_warns_and_the_setup_carries_on():
    names = serverinit.step_names(False, True)
    out = "".join(f"{serverinit.MARK}{n}\n" for n in names[:-1])
    out += f"{serverinit.WARN}{serverinit.PROXY_STEP}\n80/443 포트를 다른 프로그램이 쓰는지 확인해 주세요\n{serverinit.MARK}에이전트\n"
    r = serverinit.read_output(out, 0, names, [])
    assert r["ok"] is True
    proxy = next(x for x in r["steps"] if x["name"] == serverinit.PROXY_STEP)
    assert proxy["status"] == "warn" and "80/443" in proxy["note"]
    assert all(x["status"] == "ok" for x in r["steps"] if x["name"] != serverinit.PROXY_STEP)


def test_the_email_is_checked():
    assert proxykit.clean_email(" ops@acme.kr ") == "ops@acme.kr" and proxykit.clean_email("") == ""
    for bad in ("not-an-email", "a@b.c'; rm -rf /", "x@y"):
        with pytest.raises(ValueError):
            proxykit.clean_email(bad)


@pytest.mark.parametrize("path", [p for p, _ in proxykit.FILES if p.endswith(".sh")])
def test_scripts_are_valid_sh(path):
    r = subprocess.run(["sh", "-n", str(proxykit.HERE / path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_init_endpoint_sets_up_the_proxy_when_asked(client, login):
    login(OWNER, sudo=True)
    inv = _inventory(client, "staging")
    url = f"/api/inventory/{inv['id']}/hosts/init"
    assert client.post(url, json=_body(name="px-bad", ip="10.9.6.2", proxy=True, proxyEmail="nope")).status_code == 400
    r = client.post(url, json=_body(name="px-1", ip="10.9.6.3", proxy=True, proxyEmail="ops@acme.kr"))
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert serverinit.PROXY_STEP in [x["name"] for x in r.json()["steps"]]
