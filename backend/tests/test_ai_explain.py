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


CHECKED = [
    ("20초를 기다렸지만 응답이 502 이에요. 기대한 응답은 200 이에요.", "verify_status"), ("60초 동안 연결되지 않았어요.", "verify_silent"),
    ("이 서버에 curl도 wget도 없어서 주소를 확인할 수 없어요.", "verify_cannot"), ("이 계정으로는 docker를 볼 수 없어서 컨테이너를 확인할 수 없어요.", "verify_cannot"),
    ("api-1: 계속 재시작돼요 (종료 코드 1)", "verify_crash"), ("20초 동안 정상이 되지 않았어요. api-1: 준비 중이에요", "verify_slow"),
]


@pytest.mark.parametrize("line,key", CHECKED)
def test_what_the_check_after_a_deploy_said(line, key):
    cause, shown = explain.find_cause(["ok: [web-1]", line, "failed: [web-1]"], explain.VERIFY_CAUSES + explain.CAUSES)
    assert cause and cause.key == key and shown == line


KUBE = [
    ("web-1: 이미지를 받지 못했어요 · 레지스트리가 로그인을 요구해요 (imagePullSecrets를 확인해 주세요)", "registry_auth"), ("web-1: 이미지를 받지 못했어요", "image_pull"),
    ("web-1: 계속 죽어요 (3번 다시 시작) · 메모리를 너무 많이 써서 꺼졌어요", "memory"), ("web-1: 설정을 찾지 못해 시작하지 못했어요 (ConfigMap·Secret 확인) · x", "kube_config"),
    ("네임스페이스에 정해 둔 자원 한도를 넘어서 파드를 만들지 못했어요", "resources"), ("web-1: 들어갈 수 있는 노드가 없어요 · x", "node"),
    ("✘ shop 네임스페이스에 Deployment web이(가) 없어요", "workload"), ("✘ 권한이 없어요: deployments is forbidden", "kube_auth"),
    ("✘ 클러스터가 응답하지 않아요 (시간 초과)", "connection"), ("✘ 5분 안에 새 파드가 모두 준비되지 않았어요", "not_ready"),
    ("✘ 클러스터가 받아 주지 않는 것이 있어서 아무것도 적용하지 않았어요", "manifest_refused"), ("✘ Secret db: Secret은 저장소에서 받지 않아요. 비밀 값은", "manifest_refused"),
    ("✘ 저장소에 deploy 폴더가 없어요.", "manifest_repo"), ("✘ 이 작업의 저장소가 지워졌어요. 작업을 편집해서", "manifest_repo"),
    ("✘ Job x: Job은 한 번 만들면 이미지나 명령을 바꿀 수 없어요.", "manifest_fixed"), ("1.0을(를) 이 자리에 배포했을 때의 매니페스트 기록이 없어서 되돌릴 수 없어요.", "manifest_kept"),
]


@pytest.mark.parametrize("line,key", KUBE)
def test_what_a_cluster_said(line, key):
    cause, shown = explain.find_cause(["준비된 파드 1/2", line, "✘ 배포 실패"], explain.KUBE_CAUSES)
    assert cause and cause.key == key and shown == line
    assert "서버에서" not in cause.why + cause.fix


def test_a_folder_of_yaml_in_a_log_is_not_a_cause():
    lines = ["deploy · main · 커밋 abc · deploy/k8s 폴더 (kustomize)", "web-1: 계속 죽어요 (3번 다시 시작) · 종료 코드 1", "✘ 기다려도 나아지지 않을 실패라서 제한 시간 전에 끝냈어요"]
    assert explain.find_cause(lines, explain.KUBE_CAUSES)[0].key == "crash"
