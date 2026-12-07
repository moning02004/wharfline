# Shared by the site scripts. Not run by itself.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
if [ -f .env ]; then . ./.env; fi
LETSENCRYPT_EMAIL=${LETSENCRYPT_EMAIL:-}
LETSENCRYPT_STAGING=${LETSENCRYPT_STAGING:-0}

die() { echo "✘ $*" >&2; exit 1; }
say() { echo "• $*"; }

dc() { docker compose "$@"; }

valid_domain() {
    echo "$1" | grep -Eq '^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$'
}

# TARGET → HOST, PORT, UPSTREAM (what nginx connects to) and DYNAMIC (1: a container name, looked up each time)
#   3000 / localhost:3000 / 127.0.0.1:3000  the server's own port
#   10.0.0.5:8080                           another address
#   app:3000                                a container (name, or compose service name) on this server
parse_target() {
    case "$1" in
        *:*) HOST=${1%:*}; PORT=${1##*:} ;;
        *) HOST=localhost; PORT=$1 ;;
    esac
    case "$PORT" in ''|*[!0-9]*) die "포트가 숫자가 아니에요: $1 (예: app:3000, 3000)" ;; esac
    [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "포트는 1~65535예요: $PORT"
    echo "$HOST" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$' || die "대상 이름이 올바르지 않아요: $HOST"
    DYNAMIC=0
    case "$HOST" in
        localhost|127.0.0.1|host|host.docker.internal) UPSTREAM="host.docker.internal:$PORT" ;;
        *)
            if echo "$HOST" | grep -Eq '^[0-9]+(\.[0-9]+){3}$'; then UPSTREAM="$HOST:$PORT"
            else UPSTREAM="$HOST:$PORT"; DYNAMIC=1; fi ;;
    esac
}

ensure_up() {
    docker network inspect proxy >/dev/null 2>&1 || docker network create proxy >/dev/null
    if [ -z "$(dc ps --status running -q nginx 2>/dev/null)" ]; then
        say "프록시를 띄워요"
        dc up -d
    fi
}

has_cert() {
    dc exec -T nginx test -f "/etc/letsencrypt/live/$1/fullchain.pem" 2>/dev/null
}

proxy_block() {
    if [ "$DYNAMIC" = 1 ]; then
        printf '        set $upstream http://%s;\n        proxy_pass $upstream;\n' "$UPSTREAM"
    else
        printf '        proxy_pass http://%s;\n' "$UPSTREAM"
    fi
    printf '        include /etc/nginx/snippets/proxy.inc;\n'
}

# render DOMAIN TARGET: conf.d/DOMAIN.conf, with https when the domain has a certificate
render() {
    D=$1
    parse_target "$2"
    {
        echo "# $D → $2 · written by script/add-site.sh; edits are replaced the next time it runs for this domain"
        if has_cert "$D"; then
            cat <<CONF
server {
    listen 80;
    server_name $D;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl;
    http2 on;
    server_name $D;

    ssl_certificate /etc/letsencrypt/live/$D/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$D/privkey.pem;
    include /etc/nginx/snippets/ssl.inc;

    location / {
$(proxy_block)
    }
}
CONF
        else
            cat <<CONF
server {
    listen 80;
    server_name $D;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
$(proxy_block)
    }
}
CONF
        fi
    } > "conf.d/$D.conf.new"
}

# apply DOMAIN: put conf.d/DOMAIN.conf.new in place if nginx accepts it, else keep what was there
apply() {
    D=$1
    OLD="conf.d/$D.conf.old"
    rm -f "$OLD"
    if [ -f "conf.d/$D.conf" ]; then mv "conf.d/$D.conf" "$OLD"; fi
    mv "conf.d/$D.conf.new" "conf.d/$D.conf"
    if ! dc exec -T nginx nginx -t >/dev/null 2>&1; then
        dc exec -T nginx nginx -t || true
        rm -f "conf.d/$D.conf"
        if [ -f "$OLD" ]; then mv "$OLD" "conf.d/$D.conf"; fi
        die "nginx가 설정을 받지 않아서 이전 상태로 되돌렸어요."
    fi
    rm -f "$OLD"
    dc exec -T nginx nginx -s reload >/dev/null 2>&1
}

target_of() {
    [ -f "sites/$1" ] || return 1
    sed -n 's/^TARGET=//p' "sites/$1" | head -n 1
}

link_now() {
    # the linker container joins app containers to the proxy network every few seconds; do it once now too
    dc exec -T linker sh /script/link.sh once >/dev/null 2>&1 || true
}
