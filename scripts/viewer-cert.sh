#!/usr/bin/env bash
# Get or renew the Let's Encrypt certificate of the public viewer, and install it.
#
#   ./scripts/viewer-cert.sh [HOSTNAME]
#
# No port has to be open: Let's Encrypt looks for a code in the DNS of the domain.
# The script shows that code, waits until you have added it, and does the rest.
# Run it again whenever you like: it only asks for a new certificate when the old one
# has less than 30 days left, and otherwise installs the one it has.
#
# HOSTNAME is remembered from the last time. Files are kept in ~/atc-cert
# (ATC_CERT_DIR); the certificate goes to the container dcs-atc-bot
# (ATC_CERT_CONTAINER). By asking for one you accept the terms of Let's Encrypt.
set -euo pipefail

dir="${ATC_CERT_DIR:-$HOME/atc-cert}"
container="${ATC_CERT_CONTAINER:-dcs-atc-bot}"
port="${ATC_VIEWER_PORT:-18443}"
target=/data/atc/src/atc
job="atc-certbot-$$"

fail() { echo "[!] $*" >&2; exit 1; }
for tool in docker dig openssl; do
  command -v "$tool" >/dev/null || fail "$tool is not installed"
done

mkdir -p "$dir"
chmod 700 "$dir"
host="${1:-}"
if [[ -z "$host" ]]; then
  known=("$dir"/config/live/*/fullchain.pem)
  [[ ${#known[@]} -eq 1 && -f "${known[0]}" ]] || fail "usage: $0 HOSTNAME"
  host="$(basename "$(dirname "${known[0]}")")"
fi
[[ "$host" =~ ^[A-Za-z0-9.-]+\.[A-Za-z]+$ ]] || fail "not a host name: $host"

# Whose DNS is it? The first part of the name that has name servers.
zone="$host"
while servers="$(dig +short +time=3 NS "$zone" | grep '\.$' || true)"; [[ -z "$servers" ]]; do
  [[ "$zone" == *.*.* ]] || fail "no name servers found for $host"
  zone="${zone#*.}"
done
record="_acme-challenge.$host"
name="${record%."$zone"}"

# certbot calls this with the code, and goes on when the file "go" is there.
cat > "$dir/wait.sh" <<'HOOK'
#!/bin/sh
rm -f /w/go
echo "$CERTBOT_VALIDATION" > /w/code.new && mv /w/code.new /w/code
while [ ! -e /w/go ]; do sleep 2; done
HOOK
chmod +x "$dir/wait.sh"
rm -f "$dir/code" "$dir/go"

echo "[*] Certificate for $host"
docker run --rm --name "$job" --user "$(id -u):$(id -g)" -v "$dir:/w" \
  certbot/certbot certonly --manual --preferred-challenges dns \
  --manual-auth-hook /w/wait.sh --non-interactive --keep-until-expiring \
  --agree-tos --register-unsafely-without-email \
  --config-dir /w/config --work-dir /w/work --logs-dir /w/logs \
  -d "$host" > "$dir/certbot.out" 2>&1 &
pid=$!
trap 'docker rm -f "$job" >/dev/null 2>&1 || true' EXIT

while kill -0 "$pid" 2>/dev/null && [[ ! -s "$dir/code" ]]; do sleep 1; done
if [[ -s "$dir/code" ]] && kill -0 "$pid" 2>/dev/null; then
  code="$(cat "$dir/code")"
  cat <<TEXT

    Add this record to the DNS of $zone (at Squarespace: DNS Settings,
    Custom records, ADD RECORD), and remove an older one of the same name:

        Type   TXT
        Name   $name
        Text   $code

    Nothing more to do here: this goes on by itself when the record is there.
    Ctrl+C stops it; the next time there will be another code.

TEXT
  everywhere() {
    local server
    for server in $servers; do
      dig +short +time=3 +tries=1 TXT "$record" "@$server" | tr -d '"' \
        | grep -qxF -- "$code" || return 1
    done
  }
  until everywhere; do
    kill -0 "$pid" 2>/dev/null || { echo; fail "stopped; nothing was changed"; }
    printf '.'
    sleep 5
  done
  echo
  echo "[*] The record is there. Asking for the certificate..."
  sleep 5
  touch "$dir/go"
fi
wait "$pid" || { tail -n 25 "$dir/certbot.out" >&2; fail "no certificate; nothing was changed"; }
grep -q "not yet due" "$dir/certbot.out" && echo "[*] The certificate is still good; not renewed."

live="$dir/config/live/$host"
[[ "$(openssl x509 -in "$live/fullchain.pem" -noout -pubkey)" \
  == "$(openssl pkey -in "$live/privkey.pem" -pubout)" ]] || fail "certificate and key do not match"
echo "[*] Valid until $(openssl x509 -in "$live/fullchain.pem" -noout -enddate | cut -d= -f2)"

# Written into the files that are there, so their owner and rights stay the same.
docker exec "$container" test -d "$target" 2>/dev/null || fail "container $container is not running; run this again when it is"
user="$(docker exec "$container" stat -c %u:%g "$target")"
put() {
  docker exec -i -u "$user" "$container" sh -c \
    'umask 077; [ ! -f "$1" ] || cp -p "$1" "$1.old"; cat > "$1"; chmod "$2" "$1"' sh "$target/$2" "$3" < "$1"
}
put "$live/privkey.pem" .viewer-key.pem 600
put "$live/fullchain.pem" .viewer-cert.pem 644

serial() { openssl x509 -noout -serial 2>/dev/null; }
wanted="$(serial < "$live/fullchain.pem")"
sleep 1
served="$(timeout 10 openssl s_client -connect "127.0.0.1:$port" -servername "$host" \
  </dev/null 2>/dev/null | serial || true)"
if [[ "$served" == "$wanted" ]]; then
  echo "[*] Installed, and in use: https://$host:$port/"
else
  echo "[*] Installed. The viewer still uses the old one: restart the bot when nobody flies."
fi
echo "[*] The TXT record $name may be deleted now."
