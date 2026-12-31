#!/bin/sh
# Runs in the linker container: joins each site's app container to the proxy network (alias = the name in the
# site's target), so nginx reaches app:3000 even after a deploy recreates the container. `once`: one pass.
#
# nginx spreads requests over every container that answers to the alias, so only real app containers join:
#   - `docker compose run` containers (a migration, a check or a test a deploy starts for a moment) never join;
#   - a container labelled wharfline.proxy=off never joins (a test copy started some other way);
#   - when the service name is in more than one compose project (e.g. a test project started next to the app),
#     only the project that is already on the proxy network joins; with none on it yet, none joins and it says so.
NET=${PROXY_NETWORK:-proxy}

on_net() {
    docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$1" 2>/dev/null | tr ' ' '\n' | grep -qx "$NET"
}

# id|project|oneoff|wharfline.proxy for each running container that matches
FMT='{{.ID}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.oneoff"}}|{{.Label "wharfline.proxy"}}'

candidates() {
    rows=$(docker ps --filter "name=^/$1\$" --format "$FMT")
    [ -n "$rows" ] || rows=$(docker ps --filter "label=com.docker.compose.service=$1" --format "$FMT")
    printf '%s\n' "$rows" | while IFS='|' read -r id project oneoff optout; do
        [ -n "$id" ] || continue
        [ "$oneoff" = True ] && continue
        [ "$optout" = off ] && continue
        if on_net "$id"; then on=1; else on=0; fi
        printf '%s %s %s\n' "$id" "${project:--}" "$on"
    done
}

link_target() {
    h=$1
    rows=$(candidates "$h")
    [ -n "$rows" ] || return 0
    projects=$(printf '%s\n' "$rows" | awk '{print $2}' | sort -u)
    if [ "$(printf '%s\n' "$projects" | wc -l)" -gt 1 ]; then
        keep=$(printf '%s\n' "$rows" | awk '$3 == 1 {print $2}' | sort -u)
        if [ -z "$keep" ] || [ "$(printf '%s\n' "$keep" | wc -l)" -gt 1 ]; then
            echo "$h: 서비스 이름이 여러 compose 프로젝트($(echo $projects | tr ' ' ','))에 있어서 붙이지 않았어요. 사이트 대상을 컨테이너 이름으로 써 주세요."
            return 0
        fi
        rows=$(printf '%s\n' "$rows" | awk -v p="$keep" '$2 == p')
    fi
    printf '%s\n' "$rows" | while read -r id project on; do
        [ "$on" = 1 ] && continue
        docker network connect --alias "$h" "$NET" "$id" && echo "linked $h ($id)"
    done
}

pass() {
    for f in /sites/*; do
        [ -f "$f" ] || continue
        t=$(sed -n 's/^TARGET=//p' "$f" | head -n 1)
        case "$t" in *:*) h=${t%:*} ;; *) continue ;; esac
        case "$h" in localhost|127.0.0.1|host|host.docker.internal) continue ;; esac
        echo "$h" | grep -Eq '^[0-9]+(\.[0-9]+){3}$' && continue
        link_target "$h"
    done
}

if [ "${1:-}" = once ]; then pass; exit 0; fi
trap 'kill 0; exit 0' TERM INT
pass
# a container that starts (a deploy, docker rollout's new copy) is linked right away; a pass every 30 s catches the rest
docker events --filter type=container --filter event=start --format '{{.ID}}' | while read -r _; do pass; done &
while :; do
    sleep 30 & wait $!
    pass
done
