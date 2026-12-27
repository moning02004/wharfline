"""A small Kubernetes API client on the standard library: read a kubeconfig, then ask the API server.

Only what is needed to log in is taken from a kubeconfig and kept (one context: address, CA, certificate or token).
Parts that would run a program or read a file on the Wharfline server are refused.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import os
import ssl
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import yaml

TIMEOUT = 8.0
MAX_CONFIG = 256 * 1024
MAX_BODY = 32 * 1024 * 1024
MAX_NAMESPACES = 200
KINDS = {"Deployment": "deployments", "StatefulSet": "statefulsets"}


class ConfigError(ValueError):
    """The kubeconfig can't be used; the text says why, for the person who pasted it."""


class KubeError(Exception):
    """`kind`: connect (not reached, nothing was sent) | lost (no answer to what was sent) | auth | forbidden | missing | other"""

    def __init__(self, kind: str, text: str, status: int = 0):
        super().__init__(text)
        self.kind, self.status = kind, status


# ---------- kubeconfig ----------

def _named(doc: dict, key: str, name: str) -> dict:
    inner = {"clusters": "cluster", "users": "user", "contexts": "context"}[key]
    for x in doc.get(key) or []:
        if isinstance(x, dict) and x.get("name") == name:
            return x.get(inner) or {}
    raise ConfigError(f"kubeconfig에 {inner} '{name}'이(가) 없어요.")


def _pem(value: Any, what: str) -> str:
    try:
        text = base64.b64decode(str(value), validate=True).decode()
    except (binascii.Error, ValueError) as e:
        raise ConfigError(f"kubeconfig의 {what}을(를) 읽을 수 없어요.") from e
    if "-----BEGIN" not in text:
        raise ConfigError(f"kubeconfig의 {what}이(가) 인증서 형식이 아니에요.")
    return text


def read_config(text: str) -> dict[str, Any]:
    """The current context as {context, namespace, server, ca, auth, token | cert + key, tlsName}. Raises ConfigError."""
    if len(text) > MAX_CONFIG:
        raise ConfigError("kubeconfig가 너무 커요.")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError("kubeconfig를 읽을 수 없어요. 파일 내용을 그대로 붙여 넣어 주세요.") from e
    if not isinstance(doc, dict) or not doc.get("clusters"):
        raise ConfigError("kubeconfig가 아니에요. apiVersion, clusters, users가 있는 파일을 붙여 넣어 주세요.")
    name = doc.get("current-context") or ""
    contexts = [x.get("name") for x in doc.get("contexts") or [] if isinstance(x, dict)]
    if not name and len(contexts) == 1:
        name = contexts[0]
    if not name:
        raise ConfigError("kubeconfig에 current-context가 없어요. 쓸 컨텍스트를 하나 정해 주세요.")
    ctx = _named(doc, "contexts", name)
    cluster, user = _named(doc, "clusters", str(ctx.get("cluster"))), _named(doc, "users", str(ctx.get("user")))

    if user.get("exec") or user.get("auth-provider"):
        raise ConfigError("이 kubeconfig는 접속할 때 다른 프로그램(aws, gcloud 등)을 실행해야 해서 쓸 수 없어요. 아래 최소 권한 예시로 토큰을 만들어 주세요.")
    if any(user.get(k) for k in ("client-certificate", "client-key", "tokenFile")) or cluster.get("certificate-authority"):
        raise ConfigError("이 kubeconfig는 내 컴퓨터의 파일을 가리켜요. `kubectl config view --raw --flatten --minify`로 만든 내용을 붙여 넣어 주세요.")
    if cluster.get("insecure-skip-tls-verify"):
        raise ConfigError("서버 인증서를 확인하지 않는 kubeconfig(insecure-skip-tls-verify)는 쓸 수 없어요. certificate-authority-data를 넣어 주세요.")
    if cluster.get("proxy-url"):
        raise ConfigError("프록시를 거치는 kubeconfig(proxy-url)는 아직 쓸 수 없어요.")
    if user.get("as"):
        raise ConfigError("다른 사용자로 바꿔 접속하는 kubeconfig(as)는 쓸 수 없어요.")
    server = str(cluster.get("server") or "").rstrip("/")
    u = urllib.parse.urlsplit(server)
    if u.scheme != "https" or not u.hostname:
        raise ConfigError("클러스터 주소는 https://로 시작해야 해요.")
    out: dict[str, Any] = {"context": str(name), "namespace": str(ctx.get("namespace") or "default"), "server": server,
                           "ca": _pem(cluster["certificate-authority-data"], "CA 인증서") if cluster.get("certificate-authority-data") else "",
                           "tlsName": str(cluster.get("tls-server-name") or "")}
    if user.get("token"):
        return {**out, "auth": "token", "token": str(user["token"]).strip()}
    if user.get("client-certificate-data") and user.get("client-key-data"):
        return {**out, "auth": "cert", "cert": _pem(user["client-certificate-data"], "클라이언트 인증서"), "key": _pem(user["client-key-data"], "클라이언트 키")}
    raise ConfigError("kubeconfig에 로그인 정보가 없어요. 토큰이나 클라이언트 인증서가 들어 있어야 해요.")


# ---------- the API ----------

def _tls(conn: dict[str, Any]) -> ssl.SSLContext:
    try:
        ctx = ssl.create_default_context(cadata=conn["ca"] or None)
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT  # many clusters' own CAs lack extensions the strict check asks for
        if conn["auth"] == "cert":  # Python loads a client certificate only from a file: written for a moment, readable by us alone
            fd, path = tempfile.mkstemp(prefix="wharfline-kube-")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(conn["cert"].rstrip() + "\n" + conn["key"])
                ctx.load_cert_chain(path)
            finally:
                os.unlink(path)
        return ctx
    except (ssl.SSLError, ValueError) as e:
        raise KubeError("auth", "kubeconfig의 인증서를 읽지 못했어요") from e


class _Https(http.client.HTTPSConnection):
    """Checks the certificate against `tls_name` when the kubeconfig names one."""

    tls_name = ""

    def connect(self) -> None:
        http.client.HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.tls_name or self.host)


def _why(e: Exception) -> str:
    if isinstance(e, ssl.SSLCertVerificationError):
        return "클러스터 인증서가 kubeconfig의 CA와 맞지 않아요"
    if isinstance(e, TimeoutError):
        return "클러스터가 응답하지 않아요 (시간 초과)"
    if isinstance(e, ConnectionRefusedError):
        return "클러스터 주소에서 연결을 거부했어요"
    return "클러스터에 연결할 수 없어요"


class Kube:
    """One cluster. Blocking: call it from a thread. A connection per request, so it can be shared between threads."""

    def __init__(self, conn: dict[str, Any], timeout: float = TIMEOUT):
        u = urllib.parse.urlsplit(conn["server"])
        self.conn, self.timeout, self.tls = conn, timeout, _tls(conn)
        self.host, self.port, self.base = u.hostname or "", u.port or 443, u.path

    def call(self, method: str, path: str, body: Any = None, ctype: str = "application/json", text: bool = False) -> Any:
        c = _Https(self.host, self.port, timeout=self.timeout, context=self.tls)
        c.tls_name = self.conn.get("tlsName") or ""
        headers = {"Accept": "*/*" if text else "application/json", "User-Agent": "wharfline"}
        if self.conn["auth"] == "token":
            headers["Authorization"] = f"Bearer {self.conn['token']}"
        if body is not None:
            headers["Content-Type"] = ctype
        try:
            try:
                c.connect()
            except OSError as e:
                raise KubeError("connect", _why(e)) from e
            try:
                c.request(method, self.base + path, None if body is None else json.dumps(body).encode(), headers)
                r = c.getresponse()
                raw = r.read(MAX_BODY + 1)
            except (OSError, http.client.HTTPException) as e:
                # A refused client certificate also ends here with TLS 1.3: the first answer is the alert.
                if isinstance(e, ssl.SSLError):
                    raise KubeError("auth", "클러스터가 이 인증서를 받아 주지 않아요") from e
                raise KubeError("lost", _why(e)) from e
        finally:
            c.close()
        if text and r.status < 300:
            return raw.decode("utf8", "replace")
        try:
            data = json.loads(raw) if len(raw) <= MAX_BODY else None
        except ValueError:
            data = None
        if r.status < 300 and isinstance(data, dict):
            return data
        said = data.get("message", "") if isinstance(data, dict) else ""
        if r.status == 401:
            raise KubeError("auth", "클러스터가 로그인을 거부했어요. 토큰이나 인증서가 만료됐을 수 있어요", 401)
        if r.status == 403:
            raise KubeError("forbidden", f"권한이 없어요: {said}"[:400], 403)
        if r.status == 404:
            raise KubeError("missing", "찾을 수 없어요", 404)
        raise KubeError("other", f"클러스터가 요청을 받아 주지 않았어요 ({r.status}): {said}"[:400] if r.status >= 300 else "클러스터의 답을 읽을 수 없어요", r.status)

    def get(self, path: str) -> dict[str, Any]:
        return self.call("GET", path)

    def items(self, path: str) -> list[dict[str, Any]]:
        return self.get(path).get("items") or []

    # ---------- what is asked ----------

    def may(self, verb: str, group: str, resource: str, namespace: str = "") -> bool:
        """Does this login have the right? Everyone who can log in may ask, so this also proves that the login works."""
        attrs = {"verb": verb, "group": group, "resource": resource, **({"namespace": namespace} if namespace else {})}
        r = self.call("POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                      {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview", "spec": {"resourceAttributes": attrs}})
        return bool((r.get("status") or {}).get("allowed"))

    def workload_path(self, namespace: str, kind: str, name: str = "") -> str:
        q = urllib.parse.quote
        return f"/apis/apps/v1/namespaces/{q(namespace, safe='')}/{KINDS[kind]}" + (f"/{q(name, safe='')}" if name else "")

    def workload(self, t: dict[str, Any]) -> dict[str, Any]:
        return self.get(self.workload_path(t["namespace"], t["kind"], t["name"]))

    def pods(self, namespace: str, selector: dict[str, Any]) -> list[dict[str, Any]]:
        q = urllib.parse.quote
        return self.items(f"/api/v1/namespaces/{q(namespace, safe='')}/pods?labelSelector={q(selector_text(selector), safe='')}")

    def set_image(self, t: dict[str, Any], image: str) -> dict[str, Any]:
        body = {"spec": {"template": {"spec": {"containers": [{"name": t["container"], "image": image}]}}}}  # merged by container name
        return self.call("PATCH", self.workload_path(t["namespace"], t["kind"], t["name"]), body, "application/strategic-merge-patch+json")

    def object_path(self, o: dict[str, Any]) -> str:
        """Of an object from manifests.check: it has a namespace, and its kind is one of the known ones."""
        from .manifests import ALLOWED

        q, api = urllib.parse.quote, o["apiVersion"]
        return f"{'/api' if api == 'v1' else '/apis'}/{api}/namespaces/{q(o['metadata']['namespace'], safe='')}/{ALLOWED[api, o['kind']]}/{q(o['metadata']['name'], safe='')}"

    def apply(self, o: dict[str, Any], dry: bool = False) -> dict[str, Any]:
        """Server-side apply: makes it or changes it, and what an earlier apply set but this one doesn't is taken off again."""
        ask = "fieldManager=wharfline&force=true" + ("&dryRun=All" if dry else "")
        return self.call("PATCH", f"{self.object_path(o)}?{ask}", o, "application/apply-patch+yaml")  # JSON is YAML

    def log(self, namespace: str, pod: str, container: str, lines: int, max_bytes: int, previous: bool = False) -> str:
        q = urllib.parse.quote
        ask = urllib.parse.urlencode({"container": container, "tailLines": lines, "limitBytes": max_bytes, "timestamps": "true", **({"previous": "true"} if previous else {})})
        return self.call("GET", f"/api/v1/namespaces/{q(namespace, safe='')}/pods/{q(pod, safe='')}/log?{ask}", text=True)

    def delete_pod(self, namespace: str, name: str) -> None:
        q = urllib.parse.quote
        self.call("DELETE", f"/api/v1/namespaces/{q(namespace, safe='')}/pods/{q(name, safe='')}")


def selector_text(sel: dict[str, Any]) -> str:
    out = [f"{k}={v}" for k, v in (sel.get("matchLabels") or {}).items()]
    for x in sel.get("matchExpressions") or []:
        op, key, vals = x.get("operator"), x["key"], ",".join(x.get("values") or [])
        out.append({"In": f"{key} in ({vals})", "NotIn": f"{key} notin ({vals})", "Exists": key, "DoesNotExist": f"!{key}"}[op])
    return ",".join(out)


# ---------- connection test ----------

def probe(conn: dict[str, Any]) -> dict[str, Any]:
    """{version, nodes, nodesReady, namespaces: [{name, deploy}], broad}. nodes None: not allowed to count. Raises KubeError."""
    k = Kube(conn)
    broad = k.may("*", "*", "*")  # first: it proves the login, which /version may not ask for
    out: dict[str, Any] = {"version": k.get("/version").get("gitVersion") or "", "broad": broad, "nodes": None, "nodesReady": None}
    try:
        nodes = k.items(f"/api/v1/nodes?limit=1000")
        out["nodes"] = len(nodes)
        out["nodesReady"] = sum(any(c.get("type") == "Ready" and c.get("status") == "True" for c in (n.get("status") or {}).get("conditions") or []) for n in nodes)
    except KubeError as e:
        if e.kind != "forbidden":
            raise
    try:
        names = [n["metadata"]["name"] for n in k.items(f"/api/v1/namespaces?limit={MAX_NAMESPACES}")]
        out["listed"] = True
    except KubeError as e:
        if e.kind != "forbidden":
            raise
        names, out["listed"] = [conn["namespace"]], False
    if broad:
        allowed = [True] * len(names)
    else:
        with ThreadPoolExecutor(8) as pool:
            allowed = list(pool.map(lambda ns: k.may("patch", "apps", "deployments", ns) or k.may("patch", "apps", "statefulsets", ns), names))
    out["namespaces"] = [{"name": n, "deploy": ok} for n, ok in zip(names, allowed)]
    return out
