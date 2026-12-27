"""Jobs that apply a folder of yaml from a repo: what is read, what is refused, and the deploy (app/k8s/manifests.py, apply.py)."""

import asyncio
import os
import shutil
import subprocess

import pytest

from app import executor
from app.k8s import apply, manifests
from app.k8s.manifests import ManifestError
from tests.conftest import DEPLOYER, OWNER, VIEWER, log_text, wait_run
from tests.test_flow_kubernetes import kube, quick  # noqa: F401 - fixtures
from tests.test_flow_operator import operator  # noqa: F401 - a fixture

URL = "https://git.test/shop/deploy.git"
IMG = "registry.test/shop"


def work(name: str = "app1", image: str = f"{IMG}:0.1", kind: str = "Deployment", extra: str = "", env: str = "a") -> str:
    return f"""apiVersion: apps/v1
kind: {kind}
metadata: {{ name: {name} }}
spec:
  replicas: 2
  selector: {{ matchLabels: {{ app: {name} }} }}
  template:
    metadata: {{ labels: {{ app: {name} }} }}
    spec:
      {extra or "terminationGracePeriodSeconds: 5"}
      containers:
        - {{ name: app, image: "{image}", env: [{{ name: MODE, value: "{env}" }}] }}
"""


CONFIG = "apiVersion: v1\nkind: ConfigMap\nmetadata: { name: conf }\ndata: { greeting: %s }\n"


@pytest.fixture
def cluster(client, login, kube):  # noqa: F811
    """This file's own (its server is another one than test_flow_kubernetes.py's), and gone afterwards."""
    login(OWNER, sudo=True)
    kube.denied.clear()
    c = client.post("/api/clusters", json={"name": "fake-yaml", "env": "staging", "kubeconfig": kube.config()}).json()
    yield c
    login(OWNER, sudo=True)
    assert client.delete(f"/api/clusters/{c['id']}").status_code == 200


class Repo:
    def __init__(self, root):
        self.root = root
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)

    def git(self, *a: str) -> None:
        subprocess.run(["git", "-C", str(self.root), "-c", "user.email=t@t", "-c", "user.name=t", *a], check=True, capture_output=True)

    def put(self, files: dict[str, str | None], tag: str = "") -> None:
        for path, text in files.items():
            f = self.root / path
            if text is None:
                f.unlink()
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "x", "--allow-empty")
        if tag:
            self.git("tag", tag)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r, plain = Repo(tmp_path / "deploy"), executor._base_env
    monkeypatch.setattr(executor, "_base_env", lambda tmp: {**plain(tmp), "GIT_CONFIG_PARAMETERS": f"'url.{r.root.as_posix()}.insteadOf={URL}'"})
    return r


def read(repo: Repo, path: str = "", refs: tuple[str, ...] = ("main",)) -> manifests.Found:
    return asyncio.run(manifests.read({"url": URL, "auth": "공개 저장소", "kind": "git"}, list(refs), path))


# ---------- reading and refusing ----------

def test_yaml_is_read_the_way_kubectl_reads_it():
    a, b = manifests.parse("apiVersion: v1\nkind: ConfigMap\ndata: {d: 2026-01-01, p: 22:22, n: 0644, f: 1.5}\n---\n---\napiVersion: v1\nkind: List\nitems:\n- {apiVersion: v1, kind: Service}\n", "x")
    assert a["data"] == {"d": "2026-01-01", "p": "22:22", "n": 420, "f": 1.5} and b["kind"] == "Service"
    bomb = "apiVersion: v1\nkind: ConfigMap\na: &a [x,x,x,x,x,x,x,x,x]\n" + "".join(f"{c}: &{c} [{','.join([f'*{p}'] * 9)}]\n" for p, c in zip("abcdefg", "bcdefgh"))
    for text, says in (("a: [", "읽을 수 없어요"), ("name: x\n", "쿠버네티스 yaml이 아니에요"), (bomb, "너무 크거나"), ("apiVersion: v1\nkind: ConfigMap\nx: &x [*x]\n", "너무 깊어요"),
                       ("!!python/object/apply:os.system [x]", "읽을 수 없어요")):
        with pytest.raises(ManifestError, match=says):
            manifests.parse(text, "x")


@pytest.mark.parametrize("text, says", [
    ("apiVersion: v1\nkind: Secret\nmetadata: {name: s}\n", "Secret은 저장소에서 받지 않아요"),
    ("apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: s}\n", "클러스터 전체"),
    ("apiVersion: v1\nkind: Namespace\nmetadata: {name: s}\n", "클러스터 전체"),
    ("apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata: {name: s}\n", "클러스터 전체"),
    ("apiVersion: rbac.authorization.k8s.io/v1\nkind: RoleBinding\nmetadata: {name: s}\n", "아직 적용할 수 없는 종류"),
    ("apiVersion: evil.io/v1\nkind: Deployment\nmetadata: {name: s}\n", "apps/v1"),
    ("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: s, namespace: kube-system}\n", "kube-system"),
    ("apiVersion: v1\nkind: ConfigMap\nmetadata: {generateName: s}\n", "metadata.name"),
    ("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: ../../x}\n", "metadata.name"),
    ("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: s}\n---\napiVersion: v1\nkind: ConfigMap\nmetadata: {name: s}\n", "두 번"),
    (work(extra="hostNetwork: true"), "hostNetwork"),
    (work(extra="volumes: [{ name: r, hostPath: { path: / } }]"), "hostPath"),
    (work(extra="initContainers: [{ name: i, image: x, securityContext: { privileged: true } }]"), "privileged"),
    ("apiVersion: batch/v1\nkind: CronJob\nmetadata: {name: s}\nspec: {jobTemplate: {spec: {template: {spec: {hostPID: true}}}}}\n", "hostPID"),
    ("", "없어요"),
])
def test_what_is_refused(text, says):
    with pytest.raises(ManifestError, match=says):
        manifests.check(manifests.parse(text, "x"), "shop")


def test_the_namespace_is_filled_in_the_order_set_and_the_image_put_in_everywhere_it_is_used():
    job = "apiVersion: batch/v1\nkind: Job\nmetadata: {name: j, namespace: shop}\nspec: {template: {spec: {containers: [{name: c, image: %s}]}}}\n"
    got = manifests.check(manifests.parse("---\n".join([job % f"{IMG}:old@sha256:{'a' * 64}", work(extra=f"initContainers: [{{ name: i, image: '{IMG}' }}, {{ name: k, image: '{IMG}-other:1' }}]"), CONFIG % "hi"]), "x"), "shop")
    assert [o["kind"] for o in got] == ["ConfigMap", "Deployment", "Job"] and {o["metadata"]["namespace"] for o in got} == {"shop"}
    assert manifests.pin(got, IMG, f"{IMG}:2@sha256:b") == 3
    assert [c["image"] for o in got for c in manifests.boxes(o)] == [f"{IMG}:2@sha256:b", f"{IMG}-other:1", f"{IMG}:2@sha256:b", f"{IMG}:2@sha256:b"]


def test_changes_are_named_and_only_harmless_values_shown():
    one = lambda **kw: manifests.parse(work(**kw), "x")[0]  # noqa: E731
    found = apply.words(apply.differences(one(), one(image=f"{IMG}:0.2@sha256:c", env="top-secret")))
    assert found == ["이미지 shop:0.1 → shop:0.2", "containers[app].env[MODE].value"]
    same = apply.differences(one(image=f"{IMG}:0.1@sha256:c"), one())
    assert apply.words(same, loose=True) == [] and "다이제스트" in apply.words(same)[0]
    assert apply.words(apply.differences({"spec": {"replicas": 2}, "data": {"k": "old"}}, {"spec": {"replicas": 3}, "data": {"k": "new"}})) == ["replicas 2 → 3", "data.k"]


def test_folders_are_found_and_nothing_outside_the_repo_is_read(repo):
    repo.put({"deploy/a.yaml": work(), "deploy/readme.md": "x", "chart/Chart.yaml": "name: x\n", "src/config.yaml": "a: 1\n", "over/prod/kustomization.yaml": "resources: [../../deploy/a.yaml]\n"})
    got = read(repo, "deploy/")
    assert got.folders == ["over/prod", "deploy"] and not got.kustomize and got.ref == "main" and [o["kind"] for o in got.objects] == ["Deployment"]
    assert read(repo, "deploy", ("v9", "main")).ref == "main"  # no such tag: the branch
    for path, says in (("../x", "저장소 안의 경로"), ("C:/x", "저장소 안의 경로"), ("/etc", "저장소 안의 경로"), (".git", "저장소 안의 경로"), ("nope", "폴더가 없어요"), ("chart", "Helm")):
        with pytest.raises(ManifestError, match=says):
            read(repo, path)
    with pytest.raises(manifests.RepoAway):
        asyncio.run(manifests.read({"url": "https://127.0.0.1:1/x/y.git", "auth": "공개 저장소"}, ["main"], "deploy"))


@pytest.mark.skipif(os.name == "nt", reason="links need rights on Windows")
def test_a_link_out_of_the_repo_is_not_followed(repo, tmp_path):
    (tmp_path / "outside.yaml").write_text(CONFIG % "x")
    repo.put({"deploy/a.yaml": work()})
    os.symlink(tmp_path / "outside.yaml", repo.root / "deploy" / "b.yaml")
    repo.put({})
    assert [o["kind"] for o in read(repo, "deploy").objects] == ["Deployment"]


@pytest.mark.parametrize("text, says", [
    ("resources: [https://evil.test/x.yaml]", "저장소에 없어요"), ("resources: ['github.com/a/b?ref=main']", "저장소에 없어요"), ("bases: [../../..]", "저장소에 없어요"),
    ("resources: [/etc]", "저장소에 없어요"), ("components: ['git@github.com:a/b']", "저장소에 없어요"), ("resources: [../plain]", "kustomization.yaml이 없어요"),
    ("resources: [../far]", "다른 곳의 파일"), ("configMapGenerator: [{name: c, files: ['k=https://evil.test/x']}]", "다른 곳의 파일"),
    ("patches: [{path: HTTPS://evil.test/x}]", "다른 곳의 파일"), ("helmCharts: [{name: x, repo: https://evil.test}]", "helmCharts"), ("transformers: [x.yaml]", "transformers"),
    ("Resources: ['http://127.0.0.1/x']", "대소문자"),
])
def test_kustomize_uses_only_files_of_the_repo(repo, text, says):
    repo.put({"k/kustomization.yaml": text + "\n", "plain/a.txt": "x", "far/kustomization.yaml": "patchesStrategicMerge: ['http://evil.test/x']\n"})
    with pytest.raises(ManifestError, match=says):
        read(repo, "k")


@pytest.mark.skipif(not shutil.which(os.environ.get("WHARFLINE_KUSTOMIZE") or "kustomize"), reason="kustomize isn't installed")
def test_a_kustomize_folder_is_built(repo):
    repo.put({"base/kustomization.yaml": "resources: [a.yaml]\nconfigMapGenerator: [{name: conf, literals: ['URL=https://ok.test']}]\n", "base/a.yaml": work(),
              "over/kustomization.yaml": "resources: [../base]\nnamePrefix: p-\nnamespace: shop\n"})
    got = manifests.check(read(repo, "over").objects, "shop")
    assert [(o["kind"], o["metadata"]["name"]) for o in got][1] == ("Deployment", "p-app1") and got[0]["data"] == {"URL": "https://ok.test"}
    repo.put({"base/kustomization.yaml": "resources: [a.yaml]\nsecretGenerator: [{name: s, literals: [a=b]}]\n"})
    with pytest.raises(ManifestError, match="Secret은"):
        manifests.check(read(repo, "over").objects, "shop")
    repo.put({"base/kustomization.yaml": "resources: [a.yaml]\npatches: [{path: nope.yaml}]\n"})
    with pytest.raises(ManifestError, match="kustomize build가 실패"):
        read(repo, "over")


# ---------- the deploy ----------

@pytest.fixture
def shop(client, login, kube, cluster, repo):  # noqa: F811
    """(job, deploy(tag, **run) -> run) for an app that isn't in the cluster yet."""
    kube.works.clear(), kube.objs.clear()
    repo.put({"k8s/app.yaml": work(), "k8s/conf.yaml": CONFIG % "one"})
    body = {"name": "manifest shop", "protected": False, "git": {"url": URL, "branch": "main"},
            "kube": {"cluster": cluster["id"], "namespace": "shop", "kind": "Deployment", "name": "app1", "container": "app", "timeout": 1, "mode": "manifest", "path": "k8s"}}
    r = client.post("/api/kube-jobs", json=body)
    assert r.status_code == 200, r.text
    job = r.json()

    def deploy(tag: str, **kw) -> dict:
        r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": tag, **kw})
        assert r.status_code == 200, r.text
        return wait_run(client, r.json()["no"])

    yield job, deploy, body
    login(OWNER, sudo=True)
    client.delete(f"/api/jobs/{job['id']}")


def test_the_form_reads_the_repo_and_says_what_is_in_it(client, login, kube, cluster, repo):  # noqa: F811
    repo.put({"k8s/app.yaml": work(), "bad/s.yaml": "apiVersion: v1\nkind: Secret\nmetadata: {name: s}\n---\n" + CONFIG % "x"})
    got = client.post("/api/kube-manifests", json={"url": URL, "namespace": "shop"}).json()
    assert got["path"] == "bad" and "Secret" in got["error"] and got["workloads"] == []
    got = client.post("/api/kube-manifests", json={"url": URL, "namespace": "shop", "path": "k8s"}).json()
    assert got["error"] == "" and got["workloads"][0]["containers"] == [{"name": "app", "image": f"{IMG}:0.1"}] and got["folders"] == ["bad", "k8s"]
    login(VIEWER)
    assert client.post("/api/kube-manifests", json={"url": URL, "namespace": "shop"}).status_code == 403


def test_a_first_deploy_makes_everything_and_the_preview_says_so_first(client, kube, repo, shop):  # noqa: F811
    job, deploy, _ = shop
    assert (job["image"], job["tagNow"], job["playbook"]["repo"], job["playbook"]["path"]) == (IMG, "-", "shop/deploy", "k8s 폴더")
    see = lambda tag: {x["name"]: (x["what"], x["changes"]) for x in client.post(f"/api/jobs/{job['id']}/kube-preview", json={"tag": tag}).json()["items"]}  # noqa: E731
    assert see("1.0") == {"conf": ("new", []), "app1": ("new", [])} and not kube.works and not kube.objs
    r = deploy("1.0")
    text = log_text(r)
    assert r["status"] == "ok" and "만들어짐: Deployment app1" in text and kube.works[("shop", "Deployment", "app1")]["image"].startswith(f"{IMG}:1.0@sha256:")
    assert see("1.0") == {"conf": ("same", []), "app1": ("same", [])}
    assert see("1.1")["app1"] == ("changed", ["이미지 shop:1.0 → shop:1.1"])
    repo.put({"k8s/conf.yaml": CONFIG % "hidden-value"})
    r = deploy("1.0")
    text = log_text(r)
    assert r["status"] == "ok" and "바뀜: ConfigMap conf · data.greeting" in text and "그대로: Deployment app1" in text
    assert "hidden-value" not in text and "다시 시작하지 않아요" in text
    assert "objects" not in client.get(f"/api/runs/{r['no']}").text


def test_going_back_applies_what_was_applied_then_not_what_the_repo_has_now(client, kube, repo, shop):  # noqa: F811
    job, deploy, _ = shop
    assert deploy("1.0")["status"] == "ok"
    repo.put({"k8s/conf.yaml": CONFIG % "two", "k8s/app.yaml": work(env="b")})
    r = deploy("bad1")
    assert r["status"] == "bad" and r["failure"]["kind"] == "change" and "이 태그가 없어요" in log_text(r)
    assert kube.objs[("shop", "configmaps", "conf")]["data"] == {"greeting": "two"}
    r = deploy("1.0", rollback=True)
    assert r["status"] == "ok" and "그대로 다시 적용해요" in log_text(r)
    assert kube.objs[("shop", "configmaps", "conf")]["data"] == {"greeting": "one"}
    assert kube.works[("shop", "Deployment", "app1")]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] == "a"
    r = deploy("0.9", rollback=True)
    assert r["status"] == "bad" and "기록이 없어서" in log_text(r) and r["failure"]["kind"] == "config"
    from app import models as m
    from app.db import SessionLocal
    from app.ops import jobconfig

    with SessionLocal() as db:
        assert not jobconfig.of(db, db.get(m.Job, job["id"]))["remote"]


def test_the_yaml_of_the_versions_own_git_tag_is_used(client, kube, repo, shop):  # noqa: F811
    _, deploy, _ = shop
    repo.put({"k8s/app.yaml": work(env="tagged")}, tag="2.0")
    repo.put({"k8s/app.yaml": work(env="later")})
    for tag, env in (("2.0", "tagged"), ("2.1", "later")):
        assert deploy(tag)["status"] == "ok"
        assert kube.works[("shop", "Deployment", "app1")]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] == env


def test_one_refusal_means_nothing_is_applied(client, kube, repo, shop):  # noqa: F811
    job, deploy, _ = shop
    assert deploy("1.0")["status"] == "ok"
    before = dict(kube.works[("shop", "Deployment", "app1")])
    repo.put({"k8s/role.yaml": "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata: {name: all}\n"})
    r = deploy("1.1")
    assert r["status"] == "bad" and "클러스터 전체" in log_text(r) and r["failure"]["kind"] == "config"
    assert client.post(f"/api/jobs/{job['id']}/kube-preview", json={"tag": "1.1"}).status_code == 400
    batch = "apiVersion: batch/v1\nkind: Job\nmetadata: {name: migrate}\nspec: {template: {spec: {restartPolicy: Never, containers: [{name: c, image: %s}]}}}\n" % IMG
    repo.put({"k8s/role.yaml": batch})
    assert deploy("1.0")["status"] == "ok"
    before = dict(kube.works[("shop", "Deployment", "app1")])
    r = deploy("1.1")
    assert r["status"] == "bad" and "Job은 한 번 만들면" in log_text(r) and "아무것도 적용하지 않았어요" in log_text(r)
    kube.denied.add("/configmaps")
    r = deploy("1.0")
    assert r["status"] == "bad" and "권한이 없어요" in log_text(r)
    assert kube.works[("shop", "Deployment", "app1")] == before


def test_every_workload_in_the_folder_is_watched(client, kube, repo, shop):  # noqa: F811
    _, deploy, _ = shop
    repo.put({"k8s/other.yaml": work("side", "registry.test/side:crash", "StatefulSet")})
    r = deploy("1.0")
    assert r["status"] == "bad" and "— StatefulSet side" in log_text(r) and "계속 죽어요" in log_text(r)
    repo.put({"k8s/other.yaml": work("side", "registry.test/side:3", "StatefulSet")})
    assert deploy("1.0")["status"] == "ok"


def test_editing_and_who_may_look(client, login, kube, shop, repo):  # noqa: F811
    job, _, body = shop
    n = len(kube.asked)
    r = client.put(f"/api/kube-jobs/{job['id']}", json={**body, "name": "renamed"})
    assert r.status_code == 200 and r.json()["playbook"]["repo"] == "shop/deploy" and len(kube.asked) == n  # the target is the same: nothing is asked
    for change, says in (({"path": "nope"}, "폴더가 없어요"), ({"name": "nope"}, "없어요"), ({"path": "../x"}, "저장소 안의")):
        r = client.put(f"/api/kube-jobs/{job['id']}", json={**body, "kube": {**body["kube"], **change}})
        assert r.status_code == 400 and says in r.json()["detail"], r.text
    assert client.post("/api/kube-jobs", json={**body, "name": "x", "git": None}).status_code == 400
    login(VIEWER)
    assert client.post(f"/api/jobs/{job['id']}/kube-preview", json={"tag": "1.0"}).status_code == 403
    login(OWNER, sudo=True)


def test_a_retry_of_going_back_still_goes_back(client, shop):  # noqa: F811
    from app import models as m
    from app.db import SessionLocal
    from app.k8s.deployer import going_back

    job, _, _ = shop
    with SessionLocal() as db:
        def add(no, trigger, origin):
            db.add(m.Run(no=no, job=job["name"], job_id=job["id"], target="", tag="1.0", status="bad", by="", trigger=trigger, time="", duration="", origin=origin))

        add(900001, "수동 실행", "manual"), add(900002, "자동 재시도", "retry"), add(900003, "되돌리기", "manual"), add(900004, "자동 재시도", "retry"), add(900005, "자동 재시도", "retry"), add(900006, "자동 되돌리기", "rollback")
        db.flush()
        assert [going_back(db, 900000 + i) for i in range(1, 7)] == [False, False, True, True, True, True]
        db.rollback()


def test_the_check_before_a_deploy_knows_that_the_first_one_makes_the_app(client, login, kube, repo, shop, operator):  # noqa: F811
    from tests.ops_kit import change

    job, deploy, _ = shop
    look = lambda tag="1.0": client.post(f"/api/jobs/{job['id']}/preflight", json={"tag": tag}).json()  # noqa: E731
    got = look()
    by = {c["key"]: c for c in got["checks"]}
    assert not got["blocked"] and by["workload"]["state"] == "pass" and "새로 만들어요" in by["workload"]["reason"]
    assert (got["changes"]["kube"]["path"], got["changes"]["kube"]["repo"]) == ("k8s", "shop/deploy")
    assert deploy("1.0")["status"] == "ok"
    assert "2개가 모두" in str(look()["checks"]) or "준비돼" in str(look()["checks"])
    change("Job", job["id"], editors={"groups": [], "members": [DEPLOYER, operator, VIEWER]})
    seen = {}
    for who in (DEPLOYER, operator, VIEWER):  # what an Operator may look at is what a Deployer may
        login(who)
        pod = client.get(f"/api/jobs/{job['id']}/pods").json()["pods"][0]["name"]
        seen[who] = (client.get(f"/api/jobs/{job['id']}/pods/{pod}/log").status_code, client.post(f"/api/jobs/{job['id']}/kube-preview", json={"tag": "1.0"}).status_code)
    assert seen == {DEPLOYER: (200, 200), operator: (200, 200), VIEWER: (403, 403)}
    login(OWNER, sudo=True)
    change("Job", job["id"], repo=None)
    assert look()["blocked"] and "저장소가 지워졌어요" in str(look()["checks"])
