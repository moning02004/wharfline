#!/bin/sh
# Sites this proxy routes:  ./script/list-sites.sh
. "$(dirname "$0")/lib.sh"

found=0
for f in sites/*; do
    [ -f "$f" ] || continue
    found=1
    D=${f#sites/}
    if has_cert "$D"; then s="https"; else s="http "; fi
    printf '%s  %-40s → %s\n' "$s" "$D" "$(target_of "$D")"
done
[ "$found" = 1 ] || echo "사이트가 없어요. ./script/add-site.sh <도메인> <대상> 으로 추가해 주세요."
