"""A pretend Kubernetes API server over real HTTPS: what the Kubernetes tests register and deploy to.

A workload's pods follow its image tag: "bad…" can't be pulled, "crash…" keeps dying, "big…" finds no room, anything else is ready.
"""

import base64
import datetime
import ipaddress
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

import yaml

TOKEN = "sa-token-that-must-never-be-shown"


def make_cert(folder) -> tuple[str, str]:
    """(PEM path with certificate and key, the certificate) for 127.0.0.1."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key, name, now = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake-kube")]), datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    path = folder / "fake-kube.pem"
    path.write_text(pem + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
    return str(path), pem


def pod(name: str, image: str, state: dict | None = None, ready: bool = True, conds: list | None = None, restarts: int = 0, last: dict | None = None, **labels) -> dict:
    return {"metadata": {"name": name, "labels": labels, "creationTimestamp": "2026-12-27T00:00:00Z"}, "spec": {"containers": [{"name": "app", "image": image, "env": [{"name": "API_TOKEN", "value": "plain-env-secret"}]}], "nodeName": "n1"},
            "status": {"phase": "Running" if ready else "Pending", "conditions": [{"type": "Ready", "status": "True" if ready else "False"}, *(conds or [])],
                       "containerStatuses": [{"name": "app", "ready": ready, "restartCount": restarts, "state": state or {"running": {"startedAt": "2026-12-27T00:00:00Z"}}, "lastState": last or {}}]}}


BAD = {
    "bad": dict(state={"waiting": {"reason": "ImagePullBackOff", "message": 'Back-off pulling image: "x": not found'}}),
    "crash": dict(state={"waiting": {"reason": "CrashLoopBackOff"}}, restarts=4, last={"terminated": {"exitCode": 1}}),
    "big": dict(conds=[{"type": "PodScheduled", "status": "False", "message": "0/2 nodes are available: 2 Insufficient cpu."}]),
}


class FakeKube:
    def __init__(self, folder):
        self.pem, self.ca = make_cert(folder)
        self.works: dict[tuple[str, str, str], dict] = {}
        self.objs: dict[tuple[str, str, str], dict] = {}  # what isn't a workload, by (namespace, plural, name)
        self.gone: list[str] = []  # pods deleted through the API
        self.denied: set[str] = set()  # path parts answered with 403
        self.token = TOKEN
        self.asked: list[tuple[str, str]] = []
        self.server: ThreadingHTTPServer | None = None
        self.port = 0
        self.up()

    def up(self) -> None:
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"null")
                code, data = fake.answer(self.command, unquote(urlsplit(self.path).path), body, self.headers.get("authorization"), unquote(urlsplit(self.path).query))
                raw = data.encode() if isinstance(data, str) else json.dumps(data).encode()
                self.send_response(code)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PATCH = do_DELETE = do

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.port = self.server.server_address[1]
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.pem)
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def down(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def add(self, name: str, image: str, kind: str = "Deployment", ns: str = "shop", replicas: int = 2) -> None:
        self.works[(ns, kind, name)] = {"image": image, "good": image, "replicas": replicas, "gen": 1}

    def config(self, **changes) -> str:
        user = {"token": self.token} if "user" not in changes else changes["user"]
        cluster = {"server": f"https://127.0.0.1:{self.port}", "certificate-authority-data": base64.b64encode(self.ca.encode()).decode(), **changes.get("cluster", {})}
        return yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "current-context": "c", "clusters": [{"name": "k", "cluster": cluster}],
                               "users": [{"name": "u", "user": user}], "contexts": [{"name": "c", "context": {"cluster": "k", "user": "u", "namespace": "shop"}}]})

    @staticmethod
    def broken(image: str) -> str:
        tag = image.partition("@")[0].rsplit(":", 1)[-1]
        return next((k for k in BAD if tag.startswith(k)), "")

    def pods(self, kind: str, name: str, w: dict) -> list[dict]:
        rev = lambda image: {"controller-revision-hash": f"{name}-{image}"}  # noqa: E731
        why = self.broken(w["image"])
        if not why:
            return [pod(f"{name}-{i}", w["image"], **rev(w["image"])) for i in range(w["replicas"])]
        old = [pod(f"{name}-{i}", w["good"], **rev(w["good"])) for i in range(w["replicas"] - 1)]
        return [*old, pod(f"{name}-new", w["image"], ready=False, **BAD[why], **rev(w["image"]))]

    def view(self, ns: str, kind: str, name: str) -> dict:
        w = self.works[(ns, kind, name)]
        ok, n = not self.broken(w["image"]), w["replicas"]
        spec = w.get("spec") or {"template": {"spec": {"containers": [{"name": "app", "image": w["image"]}]}}}
        return {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": name, "namespace": ns, "generation": w["gen"], "managedFields": [w["gen"]]},
                "spec": {**spec, "replicas": n, "selector": {"matchLabels": {"app": f"{kind}.{name}"}}},
                "status": {"observedGeneration": w["gen"], "replicas": n, "updatedReplicas": n if ok else 1, "readyReplicas": n if ok else n - 1, "availableReplicas": n if ok else n - 1,
                           "updateRevision": f"{name}-{w['image']}", "currentRevision": f"{name}-{w['image'] if ok else w['good']}"}}

    def apply(self, ns: str, plural: str, name: str, body: dict, dry: bool) -> tuple[int, dict]:
        """Server-side apply, near enough: the object becomes what was sent."""
        kind = {"deployments": "Deployment", "statefulsets": "StatefulSet"}.get(plural)
        if not kind:
            was = self.objs.get((ns, plural, name))
            if plural == "jobs" and was and was["spec"]["template"] != body["spec"]["template"]:
                return 422, {"message": "spec.template: Invalid value: field is immutable"}
            if not dry:
                self.objs[ns, plural, name] = body
            return 200, {**body, "metadata": {**body["metadata"], "resourceVersion": "9"}}
        key, was = (ns, kind, name), self.works.get((ns, kind, name))
        image = body["spec"]["template"]["spec"]["containers"][0]["image"]
        good = image if not was else was["good"] if self.broken(was["image"]) else was["image"]
        self.works[key] = {"image": image, "good": good, "replicas": body["spec"].get("replicas", 1), "gen": (was or {"gen": 0})["gen"] + 1, "spec": body["spec"]}
        out = self.view(*key)
        if dry:
            self.works.pop(key) if was is None else self.works.update({key: was})
        return 200, out

    def answer(self, method: str, path: str, body, auth, query: str = "") -> tuple[int, dict]:
        self.asked.append((method, path))
        if auth != f"Bearer {self.token}":
            return 401, {"message": "Unauthorized"}
        if path.endswith("/selfsubjectaccessreviews"):
            a = body["spec"]["resourceAttributes"]
            return 201, {"status": {"allowed": a.get("namespace") == "shop" and a["verb"] != "*"}}
        if any(x in path for x in self.denied):
            return 403, {"message": f"{path} is forbidden"}
        if path == "/version":
            return 200, {"gitVersion": "v1.31.0"}
        if path == "/api/v1/nodes":
            return 200, {"items": [{"status": {"conditions": [{"type": "Ready", "status": x}]}} for x in ("True", "True", "False")]}
        if path == "/api/v1/namespaces":
            return 200, {"items": [{"metadata": {"name": x}} for x in ("default", "shop")]}
        part = path.strip("/").split("/")
        if "fieldManager=" in query:
            return self.apply(part[-3], part[-2], part[-1], body, "dryRun=All" in query)
        if part[-2] in ("configmaps", "services", "ingresses", "horizontalpodautoscalers", "jobs", "cronjobs"):
            o = self.objs.get((part[-3], part[-2], part[-1]))
            return (200, o) if o else (404, {"message": "not found"})
        if part[0] == "apis":
            ns, kind = part[4], {"deployments": "Deployment", "statefulsets": "StatefulSet"}[part[5]]
            if len(part) == 6:
                return 200, {"items": [self.view(*k) for k in self.works if k[:2] == (ns, kind)]}
            key = (ns, kind, part[6])
            if key not in self.works:
                return 404, {"message": "not found"}
            if method == "PATCH":
                w = self.works[key]
                if not self.broken(w["image"]):
                    w["good"] = w["image"]
                w["image"], w["gen"] = body["spec"]["template"]["spec"]["containers"][0]["image"], w["gen"] + 1
            return 200, self.view(*key)
        if part[-1] == "log":
            if "previous=true" in query and "crash" not in part[-2] and not part[-2].endswith("-new"):
                return 400, {"message": "previous terminated container not found"}
            return 200, "2026-12-27T00:00:00Z started\n2026-12-27T00:00:01Z DB_PASSWORD=hunter22 url=postgres://app:pw123@db/x plain-env-secret\n"
        if method == "DELETE":
            self.gone.append(part[-1])
            return 200, {}
        return 200, {"items": [p for (ns, kind, name), w in self.works.items() if ns == part[3] and query == f"labelSelector=app={kind}.{name}" for p in self.pods(kind, name, w)]}
