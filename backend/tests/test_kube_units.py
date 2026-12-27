"""Reading a kubeconfig and saying what pods are doing (app/k8s), without a server or a database."""

import base64

import pytest
import yaml

from app.k8s import client, logs, state
from app.k8s.client import ConfigError, read_config, selector_text
from tests.kube_kit import BAD, pod

PEM = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n").decode()


def config(user: dict | None = None, cluster: dict | None = None, **top) -> str:
    return yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "current-context": "a",
                           "clusters": [{"name": "k", "cluster": {"server": "https://k.test:6443/", "certificate-authority-data": PEM, **(cluster or {})}},
                                        {"name": "other", "cluster": {"server": "https://other.test"}}],
                           "users": [{"name": "u", "user": {"token": "t"} if user is None else user}, {"name": "root", "user": {"token": "root-token"}}],
                           "contexts": [{"name": "a", "context": {"cluster": "k", "user": "u"}}, {"name": "b", "context": {"cluster": "other", "user": "root"}}], **top})


def test_only_the_current_context_is_kept():
    c = read_config(config())
    assert (c["context"], c["server"], c["namespace"], c["auth"], c["token"]) == ("a", "https://k.test:6443", "default", "token", "t")
    assert "root-token" not in str(c) and "other.test" not in str(c)
    assert read_config(config({"client-certificate-data": PEM, "client-key-data": PEM}))["auth"] == "cert"


@pytest.mark.parametrize("text,says", [
    ("nope", "kubeconfig가 아니에요"), ("a: [", "읽을 수 없어요"),
    (config({"exec": {"command": "aws"}}), "다른 프로그램"), (config({"auth-provider": {"name": "gcp"}}), "다른 프로그램"),
    (config({"tokenFile": "/etc/passwd"}), "파일을 가리켜요"), (config({"client-certificate": "/a", "client-key": "/b"}), "파일을 가리켜요"),
    (config(cluster={"certificate-authority": "/a"}), "파일을 가리켜요"), (config(cluster={"insecure-skip-tls-verify": True}), "인증서를 확인하지 않는"),
    (config(cluster={"server": "http://k.test"}), "https://"), (config(cluster={"proxy-url": "http://p"}), "프록시"),
    (config({"token": "t", "as": "admin"}), "다른 사용자"), (config({}), "로그인 정보가 없어요"), (config(**{"current-context": "zz"}), "zz"),
    (config(cluster={"certificate-authority-data": "!!"}), "CA 인증서"),
])
def test_a_kubeconfig_that_could_run_or_read_something_here_is_refused(text, says):
    with pytest.raises(ConfigError, match=says):
        read_config(text)


@pytest.mark.parametrize("kw,code,says", [
    (dict(), "ready", "준비됨"),
    (dict(ready=False, **BAD["bad"]), "image", "레지스트리에 이 태그가 없어요"),
    (dict(ready=False, state={"waiting": {"reason": "ErrImagePull", "message": "401 unauthorized"}}), "image", "로그인을 요구해요"),
    (dict(ready=False, **BAD["crash"]), "crash", "계속 죽어요 (4번 다시 시작) · 종료 코드 1"),
    (dict(ready=False, state={"waiting": {"reason": "CrashLoopBackOff"}}, restarts=2, last={"terminated": {"reason": "OOMKilled", "exitCode": 137}}), "crash", "메모리를 너무 많이"),
    (dict(ready=False, **BAD["big"]), "resources", "모자란 것: CPU"),
    (dict(ready=False, conds=[{"type": "PodScheduled", "status": "False", "message": "node(s) had untolerated taint"}]), "node", "들어갈 수 있는 노드가 없어요"),
    (dict(ready=False, state={"waiting": {"reason": "CreateContainerConfigError", "message": 'secret "db" not found'}}), "config", 'secret "db" not found'),
    (dict(ready=False), "starting", "준비 확인을 통과하지 못했어요"),
    (dict(ready=False, state={"waiting": {"reason": "ContainerCreating"}}), "starting", "시작하는 중"),
])
def test_what_a_pod_is_doing_in_plain_words(kw, code, says):
    v = state.pod_view(pod("p", "x:1", **kw), "app")
    assert v["state"] == code and says in v["text"] and v["image"] == "x:1"
    assert (code in state.BROKEN) == (v["tone"] == "bad")


@pytest.mark.parametrize("sure,kw", [
    (True, BAD["bad"]), (True, BAD["crash"]), (False, {**BAD["crash"], "restarts": 2}), (False, BAD["big"]),
    (False, dict(state={"waiting": {"reason": "ErrImagePull", "message": "dial tcp: i/o timeout"}})),
    (False, dict(state={"waiting": {"reason": "ErrImagePull", "message": "pull access denied, repository does not exist or may require authorization"}})),
])
def test_only_failures_that_waiting_can_not_fix_are_sure(sure, kw):
    assert state.pod_view(pod("p", "x:1", ready=False, **kw), "app")["sure"] is sure


def dep(gen=2, seen=2, want=3, new=3, total=3, up=3, conds=()):
    return {"metadata": {"generation": gen}, "spec": {"replicas": want}, "status": {"observedGeneration": seen, "updatedReplicas": new, "replicas": total, "availableReplicas": up, "conditions": list(conds)}}


def test_a_rollout_is_over_only_when_every_new_pod_is_up_and_no_old_one_is_left():
    assert state.rolled_out(dep(), "Deployment") == (True, "")
    for x in (dep(seen=1), dep(new=2), dep(total=4), dep(up=2)):
        assert state.rolled_out(x, "Deployment") == (False, "")
    assert "progressDeadlineSeconds" in state.rolled_out(dep(new=1, conds=[{"type": "Progressing", "reason": "ProgressDeadlineExceeded"}]), "Deployment")[1]


def test_a_log_hides_what_looks_like_a_secret():
    text = """GET /health 200 in 3ms, retry: 5
password=hunter2 user=bob
{"db_password": "a b\\"c", "port": 5432, "apiKey":"k-1"}
Authorization: Bearer abc.def.ghijkl
connecting to redis://:s3cret@cache:6379 and https://u:pw@h/x
token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln AKIAABCDEFGHIJKLMNOP
-----BEGIN RSA PRIVATE KEY-----
MIIabc
-----END RSA PRIVATE KEY-----
known-value here"""
    out = logs.hide(text, ["known-value", "abc"[:2]])
    for x in ("hunter2", 'b\\"c', "k-1", "abc.def", "s3cret", ":pw@", "eyJ", "AKIA", "MIIabc", "known-value"):
        assert x not in out, x
    for x in ("GET /health 200 in 3ms, retry: 5", "user=bob", '"port": 5432', "@cache:6379", "@h/x"):
        assert x in out, x


def test_selectors_with_expressions():
    assert selector_text({"matchLabels": {"a": "1"}, "matchExpressions": [{"key": "b", "operator": "In", "values": ["x", "y"]}, {"key": "c", "operator": "Exists"}]}) == "a=1,b in (x,y),c"


def test_a_name_can_not_leave_its_path():
    k = client.Kube({"server": "https://k.test", "ca": "", "auth": "token", "token": "t"})
    assert k.workload_path("a/../../x", "Deployment", "b/c") == "/apis/apps/v1/namespaces/a%2F..%2F..%2Fx/deployments/b%2Fc"
