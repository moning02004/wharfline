"""Which services run an image, so the deploy dialog names a version by the service, not by its variable."""

from app import bundles

COMPOSE = """services:
  backend:
    image: ghcr.io/acme/shop:${BACKEND_TAG}
  worker:
    image: "ghcr.io/acme/shop:${BACKEND_TAG:-latest}"
  admin:
    image: ghcr.io/acme/shop:${ADMIN_TAG}
  front:
    image: ghcr.io/Acme/Front:${APP_VERSION}
  db:
    image: postgres:16
  app:
    image: ghcr.io/acme/main:${IMAGE_TAG}
  built:
    build: .
"""
OVERRIDE = "services:\n  backend:\n    environment: {A: 1}\n  cron:\n    image: ghcr.io/acme/shop:${BACKEND_TAG}\n"
K8S = """apiVersion: apps/v1
kind: Deployment
metadata: {name: api}
spec:
  template:
    spec:
      containers:
        - name: api
          image: ghcr.io/acme/api:${API_TAG}
        - name: sidecar
          image: nginx:1.27
---
apiVersion: batch/v1
kind: CronJob
metadata: {name: report}
spec:
  jobTemplate:
    spec:
      template:
        spec:
          containers:
            - image: ghcr.io/acme/api:${API_TAG}
"""


def test_services_by_image_and_variable():
    got = bundles.image_services([{"path": "docker-compose.yml", "content": COMPOSE}, {"path": "docker-compose.override.yml", "content": OVERRIDE},
                                  {"path": "k8s/api.yaml", "content": K8S}])
    assert got == {
        "ghcr.io/acme/shop|BACKEND": ["backend", "worker", "cron"],
        "ghcr.io/acme/shop|ADMIN": ["admin"],
        "ghcr.io/acme/front|APP_VERSION": ["front"],  # the ref as Wharfline stores it: lower case
        "ghcr.io/acme/main|": ["app"],  # ${IMAGE_TAG}: the main image
        "ghcr.io/acme/api|API": ["api", "report"],
    }  # images with a written tag (postgres:16, nginx:1.27) have no version to pick


def test_files_that_are_not_yaml_or_have_no_services():
    files = [{"path": "README.md", "content": "image: x"}, {"path": "bad.yml", "content": "services: [\n"},
             {"path": "c.yml", "content": "services:\n  a: 1\n"}, {"path": "empty.yml", "content": ""}]
    assert bundles.image_services(files) == {}
