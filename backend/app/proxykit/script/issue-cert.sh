#!/bin/sh
# Get (or renew now) the Let's Encrypt certificate of a site added with add-site.sh, and switch it to https.
#   ./script/issue-cert.sh test.domain.com [email]
# The domain's DNS must point at this server and port 80 must be open. Renewal is automatic afterwards.
. "$(dirname "$0")/lib.sh"

[ $# -ge 1 ] || die "사용법: $0 <도메인> [이메일]"
D=$(echo "$1" | tr 'A-Z' 'a-z')
EMAIL=${2:-$LETSENCRYPT_EMAIL}
T=$(target_of "$D") || die "$D 사이트가 없어요. 먼저 ./script/add-site.sh $D <대상> 을 실행해 주세요."

ensure_up
set -- certonly --webroot -w /var/www/certbot -d "$D" --agree-tos --non-interactive --keep-until-expiring
if [ -n "$EMAIL" ]; then set -- "$@" --email "$EMAIL" --no-eff-email; else set -- "$@" --register-unsafely-without-email; fi
[ "$LETSENCRYPT_STAGING" = 1 ] && set -- "$@" --staging
say "$D 인증서를 받는 중…"
if ! dc run --rm --no-deps --entrypoint certbot certbot "$@"; then
    die "인증서를 받지 못했어요. $D 의 DNS(A 레코드)가 이 서버의 공인 IP를 가리키는지, 80 포트가 밖에서 열려 있는지 확인해 주세요."
fi
render "$D" "$T"
apply "$D"
say "✔ https://$D → $T"
