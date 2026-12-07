#!/bin/sh
# Stop routing a domain.  ./script/remove-site.sh test.domain.com [--delete-cert]
# The certificate is kept (adding the site again reuses it) unless --delete-cert.
. "$(dirname "$0")/lib.sh"

[ $# -ge 1 ] || die "사용법: $0 <도메인> [--delete-cert]"
D=$(echo "$1" | tr 'A-Z' 'a-z')
[ -f "sites/$D" ] || [ -f "conf.d/$D.conf" ] || die "$D 사이트가 없어요. ./script/list-sites.sh 로 확인해 주세요."

ensure_up
rm -f "sites/$D" "conf.d/$D.conf" "conf.d/$D.conf.new" "conf.d/$D.conf.old"
dc exec -T nginx nginx -t >/dev/null 2>&1 && dc exec -T nginx nginx -s reload >/dev/null 2>&1
say "$D 라우팅을 지웠어요."
if [ "${2:-}" = "--delete-cert" ]; then
    dc run --rm --no-deps --entrypoint certbot certbot delete --cert-name "$D" --non-interactive && say "$D 인증서도 지웠어요."
fi
