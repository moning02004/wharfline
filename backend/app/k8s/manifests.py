"""The Kubernetes yaml a job applies: read from a folder of its Git repo (plain yaml, or kustomize), and checked.

The list of kinds is short on purpose. Everything lands in the job's namespace; what reaches beyond it is refused, and so
are Secrets, whose values don't belong in a repo. kustomize gets no network: only files of the same repo are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fastapi import HTTPException

from .. import executor, store as s

# (apiVersion, kind): the plural in its URL. In the order they are applied: what others need comes first.
ALLOWED = {
    ("v1", "ConfigMap"): "configmaps",
    ("v1", "Service"): "services",
    ("apps/v1", "Deployment"): "deployments",
    ("apps/v1", "StatefulSet"): "statefulsets",
    ("networking.k8s.io/v1", "Ingress"): "ingresses",
    ("autoscaling/v2", "HorizontalPodAutoscaler"): "horizontalpodautoscalers",
    ("autoscaling/v1", "HorizontalPodAutoscaler"): "horizontalpodautoscalers",
    ("batch/v1", "CronJob"): "cronjobs",
    ("batch/v1", "Job"): "jobs",
}
ORDER = list(dict.fromkeys(kind for _, kind in ALLOWED))
WORKLOADS = ("Deployment", "StatefulSet")
CLUSTER_WIDE = {"Namespace", "Node", "ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition", "PersistentVolume", "StorageClass", "IngressClass", "PriorityClass",
                "APIService", "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "RuntimeClass", "CSIDriver"}
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
KUSTOMIZATION = ("kustomization.yaml", "kustomization.yml", "Kustomization")
MAX_FILE, MAX_TOTAL, MAX_OBJECTS, MAX_NODES, MAX_DEPTH = 512 * 1024, 2 * 1024 * 1024, 100, 60_000, 60
BUILD_TIMEOUT = 30.0


class ManifestError(Exception):
    """The folder can't be deployed as it is. The text says what to change."""


class RepoAway(ManifestError):
    """The repo couldn't be fetched just now. Nothing says that the yaml is wrong."""


# ---------- yaml, the way kubectl reads it ----------

class _Loader(yaml.SafeLoader):
    """Without dates (2026-01-01 stays text) and base-60 numbers (22:22 stays text), which Kubernetes doesn't have."""


_INT = re.compile(r"^(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+)$")
_FLOAT = re.compile(r"^(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+]?[0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$")
_SWAP = {"tag:yaml.org,2002:int": _INT, "tag:yaml.org,2002:float": _FLOAT}
_Loader.yaml_implicit_resolvers = {ch: [(tag, _SWAP.get(tag, rx)) for tag, rx in found if tag != "tag:yaml.org,2002:timestamp"]
                                   for ch, found in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def _count(x: Any, left: int, depth: int = 0) -> int:
    """How many more nodes fit. Aliases can make a small file unfold into a huge one, or into a loop."""
    if left <= 0 or depth > MAX_DEPTH:
        raise ManifestError("yaml이 너무 크거나 너무 깊어요.")
    left -= 1
    for v in x.values() if isinstance(x, dict) else x if isinstance(x, list) else ():
        left = _count(v, left, depth + 1)
    return left


def parse(text: str, name: str) -> list[dict[str, Any]]:
    try:
        docs = [d for d in yaml.load_all(text, Loader=_Loader) if d is not None]  # noqa: S506 - a SafeLoader
    except (yaml.YAMLError, ValueError, RecursionError) as e:
        mark = getattr(e, "problem_mark", None)
        raise ManifestError(f"{name}을(를) 읽을 수 없어요{f' ({mark.line + 1}번째 줄)' if mark else ''}. yaml 형식을 확인해 주세요.") from None
    _count(docs, MAX_NODES)
    out: list[dict[str, Any]] = []
    for d in docs:
        if not isinstance(d, dict) or not isinstance(d.get("kind"), str) or not isinstance(d.get("apiVersion"), str):
            raise ManifestError(f"{name}은(는) 쿠버네티스 yaml이 아니에요 (apiVersion과 kind가 있어야 해요). 쿠버네티스 yaml만 있는 폴더를 골라 주세요.")
        if d["apiVersion"] == "v1" and d["kind"] == "List":
            items = d.get("items") or []
            if not isinstance(items, list) or not all(isinstance(x, dict) and isinstance(x.get("kind"), str) and isinstance(x.get("apiVersion"), str) for x in items):
                raise ManifestError(f"{name}의 List를 읽을 수 없어요.")
            out += items
        else:
            out.append(d)
    return out


# ---------- what may be applied ----------

def _dict(x: Any) -> dict[str, Any]:
    return x if isinstance(x, dict) else {}


def pod_spec(o: dict[str, Any]) -> dict[str, Any]:
    """The pods an object makes; {} when it makes none."""
    spec = _dict(o.get("spec"))
    if o.get("kind") == "CronJob":
        spec = _dict(_dict(spec.get("jobTemplate")).get("spec"))
    return _dict(_dict(spec.get("template")).get("spec")) if o.get("kind") in (*WORKLOADS, "CronJob", "Job") else {}


def boxes(o: dict[str, Any]) -> list[dict[str, Any]]:
    spec = pod_spec(o)
    return [c for key in ("initContainers", "containers") for c in spec.get(key) or [] if isinstance(c, dict)]


def _refused(o: dict[str, Any], namespace: str) -> str:
    """Why this object isn't applied; "" when it is."""
    api, kind, meta = o["apiVersion"], o["kind"], _dict(o.get("metadata"))
    name = meta.get("name")
    label = f"{kind} {name if isinstance(name, str) else ''}".strip()
    if kind == "Secret":
        return f"{label}: Secret은 저장소에서 받지 않아요. 비밀 값은 클러스터에 직접 만들어 두고 이름으로 가리켜 주세요"
    if kind in CLUSTER_WIDE:
        return f"{label}: 네임스페이스를 벗어나 클러스터 전체에 영향을 주는 종류라서 적용하지 않아요"
    if (api, kind) not in ALLOWED:
        known = next((a for a, k in ALLOWED if k == kind), "")
        return f"{label}: apiVersion을 {known}(으)로 바꿔 주세요 (지금 {api[:60]})" if known else f"{label[:120]}: 아직 적용할 수 없는 종류예요 (되는 것: {', '.join(ORDER)})"
    if not isinstance(name, str) or not NAME_RE.match(name):
        return f"{kind}: metadata.name이 없거나 쓸 수 없는 이름이에요"
    if meta.get("namespace") not in (None, "", namespace):
        return f"{label}: 네임스페이스가 {str(meta['namespace'])[:80]}(으)로 적혀 있어요. 이 작업은 {namespace}에만 배포해요"
    spec = pod_spec(o)
    host = [k for k in ("hostNetwork", "hostPID", "hostIPC") if spec.get(k)]
    host += ["hostPath"] if any(_dict(v).get("hostPath") is not None for v in spec.get("volumes") or []) else []
    host += ["privileged"] if any(_dict(c.get("securityContext")).get("privileged") for c in boxes(o)) else []
    return f"{label}: 파드가 노드 자체에 손댈 수 있는 설정({', '.join(host)})이 있어서 적용하지 않아요" if host else ""


def check(found: list[dict[str, Any]], namespace: str) -> list[dict[str, Any]]:
    """The objects as they will be applied, in order. Raises ManifestError naming everything that is refused."""
    if not found:
        raise ManifestError("이 폴더에 적용할 쿠버네티스 yaml이 없어요.")
    if len(found) > MAX_OBJECTS:
        raise ManifestError(f"리소스가 {len(found)}개예요. 한 번에 {MAX_OBJECTS}개까지 적용할 수 있어요.")
    if why := [w for o in found if (w := _refused(o, namespace))]:
        raise ManifestError(" / ".join(why[:5]) + (f" / 외 {len(why) - 5}개" if len(why) > 5 else ""))
    out, seen = [], set()
    for o in found:
        key = (o["kind"], o["metadata"]["name"])
        if key in seen:
            raise ManifestError(f"{key[0]} {key[1]}이(가) 두 번 있어요. 하나만 남겨 주세요.")
        seen.add(key)
        meta = {k: v for k, v in o["metadata"].items() if k not in ("managedFields", "resourceVersion", "uid", "creationTimestamp", "generation", "selfLink")}
        out.append({**{k: v for k, v in o.items() if k != "status"}, "metadata": {**meta, "namespace": namespace}})
    out = json.loads(json.dumps(out, default=str))  # aliases become copies: changing one image must not change another
    if len(json.dumps(out)) > MAX_TOTAL:
        raise ManifestError("yaml이 모두 합쳐 2MB를 넘어요.")
    return sorted(out, key=lambda o: ORDER.index(o["kind"]))


def repo_of(image: Any) -> str:
    """The image without its tag and digest; "" when it isn't one (an unfilled template, say)."""
    try:
        return s.parse_image(str(image or "").partition("@")[0])[0]
    except HTTPException:
        return ""


def pin(objects: list[dict[str, Any]], image: str, ref: str) -> int:
    """Put this deploy's image on every container that uses the job's image, whatever tag is written there. How many."""
    n = 0
    for o in objects:
        for c in boxes(o):
            if c.get("image") and repo_of(c["image"]) == image:
                c["image"], n = ref, n + 1
    return n


def workloads(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the job form offers, in the shape of state.workloads."""
    return [{"kind": o["kind"], "name": o["metadata"]["name"], "want": 0, "ready": 0,
             "containers": [{"name": c.get("name", ""), "image": str(c.get("image") or "")} for c in pod_spec(o).get("containers") or [] if isinstance(c, dict)]}
            for o in objects if o["kind"] in WORKLOADS]


# ---------- from the repo ----------

@dataclass
class Found:
    ref: str
    commit: str
    folders: list[str]  # that hold Kubernetes yaml
    path: str
    kustomize: bool
    objects: list[dict[str, Any]]  # as written: not checked yet


def clean_path(path: str) -> str:
    """"." is the repo's top folder. Raises ManifestError for a path that leaves the repo."""
    path = path.strip().replace("\\", "/").rstrip("/") or "."
    if path.startswith("/") or ":" in path or len(path) > 200 or ".." in path.split("/") or ".git" in path.split("/"):
        raise ManifestError("폴더는 저장소 안의 경로로 적어 주세요. 예: deploy/k8s")
    return "/".join(p for p in path.split("/") if p not in ("", ".")) or "."


async def _checkout(repo: dict[str, Any], refs: list[str], tmp: Path) -> tuple[Path, str, str]:
    env = executor._base_env(tmp)
    genv, _ = executor._git_env(repo, env, tmp)
    for i, ref in enumerate(refs):
        dest = tmp / f"src{i}"
        proc = await asyncio.create_subprocess_exec("git", "clone", "--depth", "1", "--single-branch", "--branch", ref, "--", repo["url"], str(dest),
                                                    cwd=str(tmp), env=genv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            said, _ = await asyncio.wait_for(proc.communicate(), executor.GIT_READ_TIMEOUT)
        except asyncio.TimeoutError:
            raise RepoAway(f"{executor.GIT_READ_TIMEOUT:.0f}초 안에 저장소를 받지 못했어요.") from None
        finally:
            if proc.returncode is None:  # too slow, or the run was cancelled
                proc.kill()
                await proc.wait()
        lines = said.decode(errors="replace").splitlines()
        if proc.returncode == 0:
            _, head = await executor._capture(["git", "rev-parse", "--short", "HEAD"], dest, env)
            for at, dirs, files in os.walk(dest):  # a link could lead out of the repo
                for x in (*dirs, *files):
                    if (p := Path(at, x)).is_symlink():
                        p.unlink()
            return dest, ref, head
        if not executor.GIT_MISSING_REF.search("\n".join(lines)):
            raise RepoAway(executor.git_clone_hint(lines, repo["url"], ref, repo["auth"]))
    raise ManifestError(f"저장소에 {refs[-1]} 브랜치가 없어요. 브랜치 이름을 확인해 주세요.")


_KIND = re.compile(r"^kind:\s*[\"']?(" + "|".join(ORDER) + r")\b", re.M)


def _folders(src: Path) -> list[str]:
    out: dict[str, bool] = {}
    seen = 0
    for at, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d not in executor.SKIP_REPO_DIRS)
        rel = Path(at).relative_to(src).as_posix()
        if any(k in files for k in KUSTOMIZATION):
            out[rel] = True
            continue
        for f in files:
            if f.lower().endswith((".yaml", ".yml")) and seen < 2000:
                seen += 1
                with open(Path(at, f), encoding="utf-8", errors="replace") as fh:
                    if _KIND.search(fh.read(64 * 1024)):
                        out[rel] = False
                        break
    return sorted(out, key=lambda p: (not out[p], p.count("/"), p))[:100]


def _text(file: Path, name: str) -> str:
    if file.stat().st_size > MAX_FILE:
        raise ManifestError(f"{name}이(가) 512KB를 넘어요.")
    try:
        return file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ManifestError(f"{name}은(는) 텍스트 파일이 아니에요.") from None


async def _load(src: Path, path: str, tmp: Path) -> tuple[bool, list[dict[str, Any]]]:
    folder = (src / path).resolve()
    if not folder.is_dir() or not folder.is_relative_to(src.resolve()):
        raise ManifestError(f"저장소에 {path} 폴더가 없어요.")
    if any((folder / k).is_file() for k in KUSTOMIZATION):
        _only_local(src.resolve(), folder, set())
        return True, parse(await _build(folder, tmp), "kustomize 결과")
    if (folder / "Chart.yaml").is_file():
        raise ManifestError("Helm 차트는 아직 적용할 수 없어요. yaml이나 kustomize 폴더를 골라 주세요.")
    files = sorted(f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in (".yaml", ".yml"))
    return False, [o for f in files for o in parse(_text(f, f.name), f.name)]


async def read(repo: dict[str, Any], refs: list[str], path: str = "") -> Found:
    """The folder at the first of `refs` that the repo has; path "": the likeliest one. Nothing is kept. Raises ManifestError."""
    path = clean_path(path) if path else ""
    with tempfile.TemporaryDirectory(prefix="wharfline-kube-", ignore_cleanup_errors=True) as d:
        src, ref, commit = await _checkout(repo, refs, Path(d))
        folders = await asyncio.to_thread(_folders, src)
        if not path and not folders:
            raise ManifestError("저장소에서 쿠버네티스 yaml이 있는 폴더를 찾지 못했어요.")
        path = path or folders[0]
        kustomize, objects = await _load(src, path, Path(d))
        return Found(ref, commit, folders, path, kustomize, objects)


# ---------- kustomize ----------

PLACES = ("resources", "bases", "components")  # folders or files
FILES = ("crds", "configurations", "patches", "patchesStrategicMerge", "patchesJson6902", "replacements", "openapi", "configMapGenerator", "secretGenerator")
NOT_YET = ("helmCharts", "helmChartInflationGenerator", "helmGlobals", "generators", "transformers", "validators")  # may run or fetch other things
_REMOTE = re.compile(r"(^|=)\s*[a-z][a-z0-9+.-]*://", re.I)


def _strings(x: Any, key: str = ""):
    """Every string that may name a file. Written-out values and patches aren't."""
    if isinstance(x, dict):
        for k, v in x.items():
            if k not in ("literals", "patch", "options", "target", "source", "targets"):
                yield from _strings(v, k)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v, key)
    elif isinstance(x, str) and "\n" not in x:
        yield x


def _only_local(root: Path, folder: Path, seen: set[Path]) -> None:
    """Follow the kustomization files: everything they use must be in the repo, so a build never fetches anything."""
    if folder in seen:
        return
    seen.add(folder)
    file = next((folder / k for k in KUSTOMIZATION if (folder / k).is_file()), None)
    where = folder.relative_to(root).as_posix()
    if file is None:
        raise ManifestError(f"{where} 폴더에 kustomization.yaml이 없어요.")
    try:
        doc = yaml.load(_text(file, f"{where}/{file.name}"), Loader=_Loader)  # noqa: S506 - a SafeLoader
    except (yaml.YAMLError, ValueError, RecursionError):
        raise ManifestError(f"{where}/{file.name}을(를) 읽을 수 없어요. yaml 형식을 확인해 주세요.") from None
    doc = _dict(doc)
    _count(doc, MAX_NODES)
    known = {k.lower(): k for k in (*PLACES, *FILES, *NOT_YET)}
    if odd := [k for k in doc if known.get(str(k).lower(), k) != k]:  # kustomize would take "Resources" for resources
        raise ManifestError(f"{where}/{file.name}의 {', '.join(map(str, odd))}은(는) 대소문자가 달라요. {', '.join(known[str(k).lower()] for k in odd)}(으)로 적어 주세요.")
    if used := [k for k in NOT_YET if doc.get(k)]:
        raise ManifestError(f"{where}/{file.name}의 {', '.join(used)}은(는) 아직 쓸 수 없어요.")
    for x in _strings({k: doc.get(k) for k in FILES}):
        if _REMOTE.search(x):
            raise ManifestError(f"{where}/{file.name}이(가) 다른 곳의 파일을 가져와요: {x[:120]}. 저장소 안의 파일만 쓸 수 있어요.")
    for x in [v for k in PLACES for v in doc.get(k) or []]:
        to = (folder / str(x)).resolve() if not _REMOTE.search(str(x)) and "\n" not in str(x) else None
        if to is None or not to.is_relative_to(root) or not to.exists():
            raise ManifestError(f"{where}/{file.name}이(가) 가리키는 {str(x)[:120]}이(가) 저장소에 없어요. 저장소 안의 파일과 폴더만 쓸 수 있어요.")
        if to.is_dir():
            _only_local(root, to, seen)


async def _build(folder: Path, tmp: Path) -> str:
    exe = shutil.which(os.environ.get("WHARFLINE_KUSTOMIZE") or "kustomize")
    if not exe:
        raise ManifestError("kustomize 폴더인데 Wharfline 서버에 kustomize가 없어요. Wharfline 이미지를 새로 받거나, 다른 폴더를 골라 주세요.")
    # Without PATH it finds no git, and web requests go to a proxy that isn't there: a second lock behind _only_local
    env = {**executor._base_env(tmp), "PATH": "", "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
    proc = await asyncio.create_subprocess_exec(exe, "build", str(folder), cwd=str(folder), env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), BUILD_TIMEOUT)
    except asyncio.TimeoutError:
        raise ManifestError(f"kustomize가 {BUILD_TIMEOUT:.0f}초 안에 끝나지 않았어요.") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        said = " ".join(err.decode(errors="replace").replace(str(folder), folder.name).split())
        raise ManifestError(f"kustomize build가 실패했어요: {said[-400:]}")
    if len(out) > MAX_TOTAL * 2:
        raise ManifestError("kustomize 결과가 너무 커요.")
    return out.decode(errors="replace")
