# Wharfline 리버스 프록시

이 서버의 80/443 포트를 nginx가 받아서 도메인별로 앱에 넘겨요. https 인증서는 Let's Encrypt에서 받고 자동으로 갱신해요.

```sh
cd /srv/nginx
./script/add-site.sh test.domain.com test:3000     # 도메인 추가 + https
./script/list-sites.sh                             # 사이트 목록
./script/issue-cert.sh test.domain.com             # 인증서 다시 받기 (DNS를 나중에 연결했을 때)
./script/remove-site.sh test.domain.com            # 도메인 빼기 (--delete-cert: 인증서도 지우기)
```

Wharfline 배포 작업의 **링크·도메인**에 도메인을 넣으면, 배포가 끝날 때 Wharfline이 `add-site.sh`를 대신 실행해요.
그렇게 연결한 사이트는 `sites/<도메인>`에 `WHARFLINE_JOB=<작업 id>`가 붙고, 작업에서 도메인을 빼면 다음 배포 때 지워져요.

## 대상 쓰는 법

| 대상 | 뜻 |
| --- | --- |
| `test:3000` | 이 서버의 컨테이너 `test`(컨테이너 이름 또는 compose 서비스 이름)의 3000 포트 |
| `3000` | 이 서버에 열린 3000 포트 (`ports: "3000:3000"`) |
| `10.0.0.5:8080` | 다른 주소 |

nginx는 docker 네트워크 `proxy`에 있어요(`docker network create proxy`). 컨테이너 대상은 앱의 compose 파일을 바꿀
필요가 없어요. `linker`가 그 컨테이너를 `proxy` 네트워크에 붙여 주고, 배포로 컨테이너가 새로 만들어져도 다시 붙여요.
서비스 이름이 여러 프로젝트에 겹치면 컨테이너 이름을 써 주세요(예: `myapp-web-1:3000`).

`linker`는 실제 앱 컨테이너만 붙여요. nginx는 같은 이름으로 붙은 컨테이너 모두에 요청을 나눠 보내기 때문이에요.

- `docker compose run`으로 잠깐 띄운 컨테이너(마이그레이션, 점검, 시험 등)는 붙이지 않아요.
- 다른 방법으로 띄우는 시험용 컨테이너는 `wharfline.proxy=off` 라벨을 달면 붙이지 않아요.
- 같은 서비스 이름이 여러 compose 프로젝트에 있으면, 이미 `proxy` 네트워크에 붙어 있는 프로젝트만 붙여요.
  붙어 있는 프로젝트가 없으면 아무것도 붙이지 않고 linker 로그에 알려요.

앱의 compose 파일에서 직접 붙여도 돼요:

```yaml
services:
  test:
    networks: [default, proxy]
networks:
  proxy:
    external: true
```

## 인증서

- 도메인의 DNS A 레코드가 이 서버의 공인 IP를 가리키고, 80 포트가 밖에서 열려 있어야 해요.
- 인증서를 못 받으면 사이트는 http로 열려 있어요. DNS를 고친 뒤 `./script/issue-cert.sh <도메인>`을 실행해 주세요.
- 만료 알림 이메일은 `.env`의 `LETSENCRYPT_EMAIL`에 넣어요. 시험할 때는 `LETSENCRYPT_STAGING=1`(브라우저가 믿지 않는 시험용 인증서).

## 파일

- `sites/<도메인>`: 도메인의 대상. `conf.d/<도메인>.conf`: 스크립트가 만드는 nginx 설정이에요. 직접 고친 내용은 다음에 스크립트를 돌리면 바뀌어요.
- `docker-compose.yml`, `script/`, `snippets/`, `conf.d/00-default.conf`는 Wharfline이 서버를 다시 설정할 때 새로 써요.
