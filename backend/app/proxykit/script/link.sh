#!/bin/sh
# Runs in the linker container: joins each site's app container to the proxy network (alias = the name in the
# site's target), so nginx reaches app:3000 even after a deploy recreates the container. `once`: one pass.
NET=${PROXY_NETWORK:-proxy}

pass() {
    for f in /sites/*; do
        [ -f "$f" ] || continue
        t=$(sed -n 's/^TARGET=//p' "$f" | head -n 1)
        case "$t" in *:*) h=${t%:*} ;; *) continue ;; esac
        case "$h" in localhost|127.0.0.1|host|host.docker.internal) continue ;; esac
        echo "$h" | grep -Eq '^[0-9]+(\.[0-9]+){3}$' && continue
        ids=$(docker ps -q --filter "name=^/$h\$")
        [ -n "$ids" ] || ids=$(docker ps -q --filter "label=com.docker.compose.service=$h")
        for id in $ids; do
            if ! docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$id" | tr ' ' '\n' | grep -qx "$NET"; then
                docker network connect --alias "$h" "$NET" "$id" && echo "linked $h ($id)"
            fi
        done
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
