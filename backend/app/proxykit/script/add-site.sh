#!/bin/sh
# Route a domain to an app on this server, with https from Let's Encrypt.
#   ./script/add-site.sh test.domain.com test:3000      container (or compose service) "test", port 3000
#   ./script/add-site.sh test.domain.com 3000           the server's own port 3000
#   ./script/add-site.sh test.domain.com test:3000 --no-https
# Running it again for the same domain changes where it goes.
. "$(dirname "$0")/lib.sh"

[ $# -ge 2 ] || die "사용법: $0 <도메인> <대상> [--no-https]   예: $0 test.domain.com test:3000"
D=$(echo "$1" | tr 'A-Z' 'a-z'); T=$2; HTTPS=1
[ "${3:-}" = "--no-https" ] && HTTPS=0
valid_domain "$D" || die "도메인이 올바르지 않아요: $1"
parse_target "$T"

ensure_up
mkdir -p sites
printf 'TARGET=%s\n' "$T" > "sites/$D.new"
mv "sites/$D.new" "sites/$D"
if [ "$DYNAMIC" = 1 ]; then
    link_now
    if ! docker ps --format '{{.Names}} {{.Label "com.docker.compose.service"}}' | tr ' ' '\n' | grep -qx "$HOST"; then
        say "지금 '$HOST' 컨테이너가 없어요. 앱이 뜨면 자동으로 연결돼요."
    fi
fi
render "$D" "$T"   # https right away when the domain already has a certificate
apply "$D"

if has_cert "$D"; then
    say "✔ https://$D → $T"
elif [ "$HTTPS" = 1 ]; then
    say "$D → $T (http). 이어서 인증서를 받아요."
    if "$ROOT/script/issue-cert.sh" "$D"; then
        :
    else
        echo "! 인증서를 받지 못해서 http://$D 로만 열려 있어요. DNS를 확인한 뒤 ./script/issue-cert.sh $D 를 실행해 주세요." >&2
        exit 1
    fi
else
    say "✔ http://$D → $T"
fi
