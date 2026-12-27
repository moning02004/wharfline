FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# The deploy runner clones playbook repos (git) and runs ansible-playbook, which logs in with OpenSSH
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*

# kustomize, for jobs that apply a kustomize folder to a Kubernetes cluster
RUN python - <<'EOF'
import hashlib, io, platform, tarfile, urllib.request
arch, want = {"x86_64": ("amd64", "029a7f0f4e1932c52a0476cf02a0fd855c0bb85694b82c338fc648dcb53a819d"),
              "aarch64": ("arm64", "0953ea3e476f66d6ddfcd911d750f5167b9365aa9491b2326398e289fef2c142")}[platform.machine()]
raw = urllib.request.urlopen(f"https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv5.8.1/kustomize_v5.8.1_linux_{arch}.tar.gz", timeout=120).read()
assert hashlib.sha256(raw).hexdigest() == want, "kustomize: checksum mismatch"
tarfile.open(fileobj=io.BytesIO(raw)).extract("kustomize", "/usr/local/bin", filter="data")
EOF
RUN chmod 755 /usr/local/bin/kustomize

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# ansible-core ships without collections. Playbooks commonly use these (ansible.posix.authorized_key,
# community.general.ufw, community.docker.docker_compose_v2, …), so they are installed once, read-only, where
# ansible-playbook looks by default. Versions are pinned to ones that support ansible-core 2.17.
# From Ansible Galaxy, or from GitHub when it is down.
COPY ansible-collections.yml install_collections.py ./
RUN python install_collections.py ansible-collections.yml /usr/share/ansible/collections \
    && rm -rf /root/.ansible

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
# Wharfline's built-in playbooks (store.BUILTIN_URL)
COPY playbooks/builtin /var/lib/wharfline/playbooks/builtin

# Run as an unprivileged user
RUN useradd --create-home --uid 10001 wharf
USER wharf

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --retries=5 --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" || exit 1

# Migrations run separately (`python -m app.prestart`, the compose `migrate` service).
# The API refuses to start if the DB is behind or the master key is missing.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
