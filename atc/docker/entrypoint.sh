#!/usr/bin/env bash
# ATC bot container entrypoint: install/update the app, then run it.
#
# The image is a thin runtime; the code lives in a persistent volume. On every
# start we fetch the selected ref (first time and after), sync the
# Python env from uv.lock, make sure the Whisper model + Piper voices are
# present, then hand off to run_server.sh (so the web Restart/Stop buttons keep
# working). Restarts reuse ATC_REF unless a different ref is selected.
set -euo pipefail

ATC_REPO="${ATC_REPO:-https://github.com/GruffyPuffy/dcs-atc.git}"
ATC_REF="${ATC_REF:-main}"
ATC_DIR="${ATC_DIR:-/data/atc/src}"
ATC_AIRFIELD="${ATC_AIRFIELD:-Kutaisi}"
ATC_DEBUG="${ATC_DEBUG:-0}"
# Hostnames the bot dials. In the compose network these are the service names;
# override for a different topology.
ATC_SRS_HOST="${ATC_SRS_HOST:-srs-server}"
ATC_STATE_HOST="${ATC_STATE_HOST:-dcs-server}"
ATC_STATE_PORT="${ATC_STATE_PORT:-10309}"
ATC_MAP_PORT="${ATC_MAP_PORT:-8090}"
# STT: empty model/device/compute => the bot auto-selects (GPU: large-v3,
# CPU: medium.en). Set them to force a choice.
ATC_STT_MODEL="${ATC_STT_MODEL:-}"
ATC_STT_DEVICE="${ATC_STT_DEVICE:-}"
ATC_STT_COMPUTE="${ATC_STT_COMPUTE:-}"
ATC_LLM_ASSIST="${ATC_LLM_ASSIST:-0}"
ATC_LLM_DEBUG="${ATC_LLM_DEBUG:-0}"
ATC_LLM_PROVIDER="${ATC_LLM_PROVIDER:-codex}"
ATC_LLM_MODEL="${ATC_LLM_MODEL:-}"
ATC_LLM_TIMEOUT="${ATC_LLM_TIMEOUT:-4}"
CODEX_HOME="${CODEX_HOME:-/data/atc/codex-home}"
export ATC_LLM_ASSIST ATC_LLM_DEBUG ATC_LLM_PROVIDER ATC_LLM_MODEL
export ATC_LLM_TIMEOUT CODEX_HOME

log() { echo "[atc-entrypoint] $*"; }

# --- 0. Drop to the host UID/GID (so volume files are not root-owned) -------
# Runs as root, fixes ownership of the data volume, then re-execs as the host
# user. PUID/PGID come from the compose .env (same convention as the DCS image).
if [[ "$(id -u)" == "0" && -n "${PUID:-}" && -n "${PGID:-}" ]]; then
    mkdir -p /data/atc
    chown -R "$PUID:$PGID" /data/atc
    exec gosu "$PUID:$PGID" "$0" "$@"
fi

# --- 1. Get/update the code -------------------------------------------------
# ATC_SKIP_UPDATE=1 uses whatever is already at ATC_DIR (e.g. a bind-mounted
# working tree) without touching git — handy for local testing.
if [[ "${ATC_SKIP_UPDATE:-0}" == "1" && -d "$ATC_DIR" ]]; then
    log "ATC_SKIP_UPDATE=1: using existing $ATC_DIR (no git update)"
elif [[ -d "$ATC_DIR/.git" ]]; then
    log "Updating $ATC_DIR ($ATC_REF)..."
    git -C "$ATC_DIR" fetch --depth 1 origin "$ATC_REF"
    git -C "$ATC_DIR" checkout -q FETCH_HEAD
else
    log "Initializing $ATC_DIR at $ATC_REF..."
    mkdir -p "$(dirname "$ATC_DIR")"
    mkdir -p "$ATC_DIR"
    git -C "$ATC_DIR" init -q
    git -C "$ATC_DIR" remote add origin "$ATC_REPO"
    git -C "$ATC_DIR" fetch --depth 1 origin "$ATC_REF"
    git -C "$ATC_DIR" checkout -q --detach FETCH_HEAD
fi

# Publish the checked-out version to both web pages and the container log.
# The selected ref may be a commit SHA, and the shallow ref fetch above does
# not necessarily fetch tags that point at that commit. Fetch tag refs so an
# exact release tag can be shown even when ATC_REF was a SHA.
git -C "$ATC_DIR" fetch --quiet --depth 1 origin '+refs/tags/*:refs/tags/*'
ATC_VERSION="$(git -C "$ATC_DIR" describe --tags --exact-match HEAD 2>/dev/null \
    || git -C "$ATC_DIR" rev-parse --short=12 HEAD)"
ATC_GIT_SHA="$(git -C "$ATC_DIR" rev-parse HEAD)"
export ATC_REF ATC_VERSION ATC_GIT_SHA
log "Running version $ATC_VERSION (${ATC_GIT_SHA:0:12})"

cd "$ATC_DIR/atc"
mkdir -p "$CODEX_HOME"
chmod 700 "$CODEX_HOME"

# --- 2. Python environment --------------------------------------------------
# ATC_GPU=1 also installs the CUDA runtime libs (cuBLAS/cuDNN) for GPU STT.
log "Syncing Python environment (uv)..."
uv_groups=()
if [[ "${ATC_GPU:-0}" == "1" ]]; then
    uv_groups+=(--group gpu)
fi
case "${ATC_LLM_ASSIST,,}" in
    1|true|yes|on)
        if [[ "$ATC_LLM_PROVIDER" == "codex" ]]; then
            uv_groups+=(--group codex)
        fi
        ;;
esac
uv sync --frozen "${uv_groups[@]}"

case "${ATC_LLM_ASSIST,,}" in
    1|true|yes|on)
        if [[ -s "$CODEX_HOME/auth.json" ]]; then
            log "LLM assist enabled (provider=$ATC_LLM_PROVIDER, model=$ATC_LLM_MODEL; Codex credential file present)."
        else
            log "LLM assist enabled (provider=$ATC_LLM_PROVIDER, model=$ATC_LLM_MODEL; Codex login missing). Run ./scripts/dcs.sh llm-import or llm-login."
        fi
        ;;
    *) log "LLM assist disabled (default)." ;;
esac

# --- 3. Whisper model + Piper voices (persist in the volume) ----------------
# The model downloads into HF_HOME on first use; voices are fetched here.
log "Ensuring Piper voices..."
uv run python -m piper.download_voices \
    en_US-amy-medium en_US-ryan-medium en_US-lessac-medium en_US-joe-medium \
    en_GB-alan-medium \
    --download-dir voices || log "voice download failed (will retry next start)"

# --- 4. Viewer credentials ---------------------------------------------------
# The public viewer (started by run_server.sh below) needs an auth file. It is
# created here on a fresh volume only — an existing file is never touched.
# Set ATC_VIEWER_USER / ATC_VIEWER_PASSWORD in deploy/dcs/.env to choose the
# account. If unset, a random password is generated and printed ONCE to the
# log (the username defaults to "viewer") — nothing personal or guessable is
# ever baked into the image.
AUTH_FILE="$ATC_DIR/atc/.viewer-auth.json"
if [[ ! -f "$AUTH_FILE" ]]; then
    VUSER="${ATC_VIEWER_USER:-viewer}"
    VPASS="${ATC_VIEWER_PASSWORD:-}"
    if [[ -z "$VPASS" ]]; then
        VPASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))')"
        log "No ATC_VIEWER_PASSWORD set — generated a random one (printed below)."
        log "Set ATC_VIEWER_USER / ATC_VIEWER_PASSWORD in deploy/dcs/.env to"
        log "choose your own; this log line is the only place it appears:"
        log "  viewer login -> user: $VUSER  password: $VPASS"
    fi
    log "Creating viewer auth file: $AUTH_FILE (user: $VUSER)"
    python3 - "$VUSER" "$VPASS" "$AUTH_FILE" <<'PY'
import json, sys
user, password, path = sys.argv[1:4]
with open(path, "w", encoding="utf-8") as f:
    json.dump({"users": {user: password}}, f)
    f.write("\n")
PY
fi

# --- 5. Run -----------------------------------------------------------------
# run_server.sh loops on exit code 75 (web-driven restart) and reads the
# airfield from atc/.control, so the map's Restart/Stop buttons work.
# The SRS host comes from ATC_SRS_HOST (start_bot.sh reads it); the state host
# is passed here. The map defaults to 8090 in start_bot.sh.
export ATC_SRS_HOST ATC_STT_MODEL ATC_STT_DEVICE ATC_STT_COMPUTE
log "Starting ATC bot (airfield=$ATC_AIRFIELD, debug=$ATC_DEBUG, " \
    "stt=${ATC_STT_MODEL:-auto}/${ATC_STT_DEVICE:-auto})..."
exec ./run_server.sh \
    --state-host "$ATC_STATE_HOST" --state-port "$ATC_STATE_PORT" \
    --airfield "$ATC_AIRFIELD" \
    $([[ "$ATC_DEBUG" == "1" ]] && echo --debug)
