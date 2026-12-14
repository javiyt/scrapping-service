#!/usr/bin/env bash
# =============================================================================
# deploy.sh — Deploy scraper-api to a remote Raspberry Pi (or any Linux host)
#              running Podman + Quadlet.
# =============================================================================
# Usage:
#   ./scripts/deploy.sh user@raspberry-host          # basic deploy (build locally)
#   ./scripts/deploy.sh user@host --tag v1.0.0       # pull pre-built image from GHCR
#   ./scripts/deploy.sh user@host --with-env         # overwrite remote .env
#   ./scripts/deploy.sh user@host --without-config   # skip YAML config
#   ./scripts/deploy.sh user@host --pull-only        # only pull, don't build
#   ./scripts/deploy.sh user@host --no-healthcheck   # skip health check
#   ./scripts/deploy.sh user@host --key-path ~/.ssh/id_rsa --port 2222
#
# Default remote directory: /home/<remote-user>/scraper-api
# =============================================================================

set -euo pipefail

# Cleanup temp files on exit.
cleanup() {
    [[ -n "${QUADLET_PATCHED:-}" && -f "$QUADLET_PATCHED" ]] && rm -f "$QUADLET_PATCHED"
}
trap cleanup EXIT

# ------------------------------------------------------------------- config
REMOTE_USER=""
REMOTE_HOST=""
REMOTE_DIR=""
SSH_PORT=22
KEY_PATH=""
WITH_ENV=false
WITHOUT_CONFIG=false
PULL_ONLY=false
NO_HEALTHCHECK=false
SHOW_HELP=false
IMAGE_TAG=""
IMAGE_REGISTRY="ghcr.io/javiyt/scrapping-service"
PRESERVE_DIAGNOSTICS=true

# ---------------------------------------------------------- read server port
# Reads the server port from (in priority order):
#   1. SCRAPER_SERVER_PORT env var (exported in shell)
#   2. .env file (SCRAPER_SERVER_PORT=...)
#   3. configs/config.yaml "port:" field under the "server" section
#   Default: 8080
_read_port() {
    local port="${SCRAPER_SERVER_PORT:-}"
    local project_root
    project_root="$(cd "$(dirname "$0")/.." && pwd)"

    # 2. Read from local .env file.
    if [[ -z "$port" ]]; then
        local env_file="${project_root}/.env"
        if [[ -f "$env_file" ]]; then
            port=$(grep -E '^SCRAPER_SERVER_PORT=' "$env_file" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
        fi
    fi

    # 3. Read from configs/config.yaml server section.
    if [[ -z "$port" ]]; then
        local config_file="${project_root}/configs/config.yaml"
        if [[ -f "$config_file" ]]; then
            # Extract port from the server section (avoids matching cache/scraper ports)
            port=$(sed -n '/^server:/,/^[a-z]/{ /port:/ { s/.*port:[[:space:]]*//; p } }' "$config_file" 2>/dev/null | head -1)
        fi
    fi

    echo "${port:-8080}"
}

APP_PORT=$(_read_port)

# Sanitize port to plain digits (strips any \r, spaces, etc.)
APP_PORT=$(echo "$APP_PORT" | tr -cd '0-9')

# ---------------------------------------------------------- read log level
_read_log_level() {
    local log_level="${LOG_LEVEL:-}"
    local project_root
    project_root="$(cd "$(dirname "$0")/.." && pwd)"

    if [[ -z "$log_level" ]]; then
        local env_file="${project_root}/.env"
        if [[ -f "$env_file" ]]; then
            log_level=$(grep -E '^LOG_LEVEL=' "$env_file" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
        fi
    fi

    echo "${log_level:-info}"
}

LOG_LEVEL=$(_read_log_level)

# ---------------------------------------------------------- read other uvicorn params
_read_timeout_keep_alive() {
    local timeout="${TIMEOUT_KEEP_ALIVE:-}"
    local project_root
    project_root="$(cd "$(dirname "$0")/.." && pwd)"

    if [[ -z "$timeout" ]]; then
        local env_file="${project_root}/.env"
        if [[ -f "$env_file" ]]; then
            timeout=$(grep -E '^TIMEOUT_KEEP_ALIVE=' "$env_file" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
        fi
    fi

    echo "${timeout:-30}"
}

_read_limit_max_requests() {
    local limit="${LIMIT_MAX_REQUESTS:-}"
    local project_root
    project_root="$(cd "$(dirname "$0")/.." && pwd)"

    if [[ -z "$limit" ]]; then
        local env_file="${project_root}/.env"
        if [[ -f "$env_file" ]]; then
            limit=$(grep -E '^LIMIT_MAX_REQUESTS=' "$env_file" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)
        fi
    fi

    echo "${limit:-5000}"
}

TIMEOUT_KEEP_ALIVE=$(_read_timeout_keep_alive)
LIMIT_MAX_REQUESTS=$(_read_limit_max_requests)

# Prepares a patched copy of the Quadlet file with the correct configuration.
# Patches Environment= lines with actual values from config.
# The app/run.py wrapper script normalizes LOG_LEVEL and reads these env vars.
QUADLET_SRC="$(dirname "$0")/../remote/scraper-api.container"
QUADLET_PATCHED=""
if [[ "$APP_PORT" != "8080" ]] || [[ "$LOG_LEVEL" != "info" ]] || [[ "$TIMEOUT_KEEP_ALIVE" != "30" ]] || [[ "$LIMIT_MAX_REQUESTS" != "5000" ]]; then
    echo "▸ Patching Quadlet configuration..."
    echo "  Port: ${APP_PORT}"
    echo "  Log level: ${LOG_LEVEL}"
    echo "  Timeout keep-alive: ${TIMEOUT_KEEP_ALIVE}"
    echo "  Limit max requests: ${LIMIT_MAX_REQUESTS}"
    QUADLET_PATCHED="$(mktemp /tmp/scraper-api.container.XXXXXX)"
    sed -e "s/^Environment=SCRAPER_SERVER_PORT=8080$/Environment=SCRAPER_SERVER_PORT=${APP_PORT}/" \
        -e "s/^Environment=LOG_LEVEL=info$/Environment=LOG_LEVEL=${LOG_LEVEL}/" \
        -e "s/^Environment=TIMEOUT_KEEP_ALIVE=30$/Environment=TIMEOUT_KEEP_ALIVE=${TIMEOUT_KEEP_ALIVE}/" \
        -e "s/^Environment=LIMIT_MAX_REQUESTS=5000$/Environment=LIMIT_MAX_REQUESTS=${LIMIT_MAX_REQUESTS}/" \
        -e "s|http://127.0.0.1:8080/health/deep|http://127.0.0.1:${APP_PORT}/health/deep|" \
        "$QUADLET_SRC" > "$QUADLET_PATCHED"
fi

# ------------------------------------------------------------------ helpers

remote_exec() {
    local ssh_cmd="ssh"
    [[ -n "$KEY_PATH" ]] && ssh_cmd="$ssh_cmd -i $KEY_PATH"
    [[ -n "$SSH_PORT" ]] && ssh_cmd="$ssh_cmd -p $SSH_PORT"
    $ssh_cmd "${REMOTE_USER}@${REMOTE_HOST}" "$@"
}

remote_copy() {
    local src="$1"
    local dst="$2"
    local scp_cmd="scp"
    [[ -n "$KEY_PATH" ]] && scp_cmd="$scp_cmd -i $KEY_PATH"
    [[ -n "$SSH_PORT" ]] && scp_cmd="$scp_cmd -P $SSH_PORT"
    $scp_cmd "$src" "${REMOTE_USER}@${REMOTE_HOST}:${dst}"
}

remote_copy_dir() {
    local src="$1"
    local dst="$2"
    local scp_cmd="scp -r"
    [[ -n "$KEY_PATH" ]] && scp_cmd="$scp_cmd -i $KEY_PATH"
    [[ -n "$SSH_PORT" ]] && scp_cmd="$scp_cmd -P $SSH_PORT"
    $scp_cmd "$src" "${REMOTE_USER}@${REMOTE_HOST}:${dst}"
}

remote_exec_retry_podman_lock() {
    local cmd="$1"
    local attempts="${2:-5}"
    local delay="${3:-8}"
    local output=""
    local status=0

    for ((attempt = 1; attempt <= attempts; attempt++)); do
        if output=$(remote_exec "$cmd" 2>&1); then
            [[ -n "$output" ]] && printf '%s\n' "$output"
            return 0
        else
            status=$?
        fi

        [[ -n "$output" ]] && printf '%s\n' "$output" >&2

        if ! grep -qi 'database is locked' <<< "$output"; then
            return "$status"
        fi

        if ((attempt == attempts)); then
            echo "✗ Podman database stayed locked after ${attempts} attempts." >&2
            return "$status"
        fi

        echo "⚠ Podman database is locked; retrying in ${delay}s (${attempt}/${attempts})..." >&2
        sleep "$delay"
        delay=$((delay * 2))
    done
}

preserve_remote_diagnostics() {
    [[ "$PRESERVE_DIAGNOSTICS" != "true" ]] && return 0

    echo "▸ Preserving pre-deploy diagnostics..."
    remote_exec "set -u
        ts=\$(date +%Y%m%d-%H%M%S)
        diag_dir='${REMOTE_DIR}/diagnostics/predeploy-'\$ts
        mkdir -p \"\$diag_dir\"
        chmod 700 \"${REMOTE_DIR}/diagnostics\" \"\$diag_dir\"

        {
            echo \"timestamp=\$(date -Is)\"
            echo \"host=\$(hostname)\"
            echo \"uptime=\$(uptime -p 2>/dev/null || true)\"
            echo
            df -h 2>&1 || true
            echo
            free -h 2>&1 || true
        } > \"\$diag_dir/system.txt\" 2>&1

        timeout 5s systemctl --user status scraper-api.service --no-pager > \"\$diag_dir/systemctl-status.txt\" 2>&1 || true
        timeout 5s systemctl --user show scraper-api.service --no-pager > \"\$diag_dir/systemctl-show.txt\" 2>&1 || true
        timeout 8s journalctl --user -u scraper-api.service --since '72 hours ago' --no-pager -o short-iso > \"\$diag_dir/journal-72h.txt\" 2>&1 || true

        timeout 5s podman ps -a > \"\$diag_dir/podman-ps.txt\" 2>&1 || true
        timeout 5s podman images > \"\$diag_dir/podman-images.txt\" 2>&1 || true
        timeout 5s podman inspect scraper-api > \"\$diag_dir/podman-inspect-scraper-api.json\" 2>&1 || true
        timeout 8s podman logs --since 72h scraper-api > \"\$diag_dir/podman-logs-scraper-api-72h.log\" 2>&1 || true

        chmod 600 \"\$diag_dir\"/* 2>/dev/null || true
        ln -sfn \"\$diag_dir\" \"${REMOTE_DIR}/diagnostics/latest-predeploy\"
        echo \"  Saved diagnostics to \$diag_dir\"
    " || echo "⚠ Warning: could not preserve pre-deploy diagnostics."
}

# ------------------------------------------------------------- parse args
POSITIONAL=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --key-path)     KEY_PATH="$2";     shift 2 ;;
        --port)         SSH_PORT="$2";     shift 2 ;;
        --app-dir)      REMOTE_DIR="$2";   shift 2 ;;
        --with-env)     WITH_ENV=true;     shift ;;
        --without-config) WITHOUT_CONFIG=true; shift ;;
        --pull-only)    PULL_ONLY=true;    shift ;;
        --no-healthcheck) NO_HEALTHCHECK=true; shift ;;
        --no-predeploy-diagnostics) PRESERVE_DIAGNOSTICS=false; shift ;;
        --tag)          IMAGE_TAG="$2";    shift 2 ;;
        --image-tag)    IMAGE_TAG="$2";    shift 2 ;;
        --help)         SHOW_HELP=true;    shift ;;
        *)              POSITIONAL+=("$1"); shift ;;
    esac
done

[[ $SHOW_HELP == true ]] && {
    echo ""
    echo "Deploy scraper-api to a remote host via SSH."
    echo ""
    echo "Usage:"
    echo "  $0 user@host [options]"
    echo ""
    echo "Options:"
    echo "  --key-path PATH        SSH private key path"
    echo "  --port PORT            SSH port (default: 22)"
    echo "  --app-dir PATH         Remote app directory (default: ~/scraper-api)"
    echo "  --with-env             Upload local .env (default: preserve remote)"
    echo "  --tag TAG             Pull pre-built image from GHCR (e.g. v1.0.0, latest)"
    echo "  --without-config       Skip uploading config YAML"
    echo "  --pull-only            Only pull base image, skip build (local build mode)"
    echo "  --no-healthcheck       Skip health check after deploy"
    echo "  --no-predeploy-diagnostics"
    echo "                          Skip saving remote status/logs before restart"
    echo "  --help                 Show this help"
    echo ""
    exit 0
}

# Parse user@host
if [[ ${#POSITIONAL[@]} -eq 0 ]]; then
    echo "Error: remote host required (user@host)"
    echo "Usage: $0 user@host [options]"
    exit 1
fi

REMOTE_TARGET="${POSITIONAL[0]}"
if [[ "$REMOTE_TARGET" == *"@"* ]]; then
    REMOTE_USER="${REMOTE_TARGET%%@*}"
    REMOTE_HOST="${REMOTE_TARGET#*@}"
else
    echo "Error: invalid format '$REMOTE_TARGET'. Use user@host"
    exit 1
fi

[[ -z "$REMOTE_DIR" ]] && REMOTE_DIR="/home/${REMOTE_USER}/scraper-api"

# Strip leading "v" from image tags for GHCR compatibility
# (the CI publishing workflow strips it: v1.0.0 → 1.0.0)
IMAGE_TAG="${IMAGE_TAG#v}"

echo "═══ Deploying scraper-api to ${REMOTE_USER}@${REMOTE_HOST} ═══"
if [[ -n "$IMAGE_TAG" ]]; then
    IMAGE_REF="${IMAGE_REGISTRY}:${IMAGE_TAG}"
    echo "  Mode:        Pull from GHCR (${IMAGE_REF})"
else
    IMAGE_REF="localhost/scraper-api:latest"
    echo "  Mode:        Build locally on remote"
fi
echo "  Remote dir:  $REMOTE_DIR"
echo "  SSH port:    $SSH_PORT"
echo "  App port:    $APP_PORT"
echo "  With .env:   $WITH_ENV"
echo "  Pull only:   $PULL_ONLY"
echo ""

# ------------------------------------------------------------- setup remote
echo "▸ Creating remote directories..."
remote_exec "mkdir -p ${REMOTE_DIR}/{app,configs,data,debug,logs,remote}"
# The container runs as the "scraper" user (non-root). Make data, debug
# and logs world-writable so the container can create files in them.
remote_exec "chmod 777 ${REMOTE_DIR}/{data,debug,logs}"

# ----------------------------------------------------------- preserve .env
if [[ "$WITH_ENV" != "true" ]]; then
    echo "▸ Preserving remote .env (if exists)..."
    remote_exec "[[ -f ${REMOTE_DIR}/.env ]] && cp ${REMOTE_DIR}/.env ${REMOTE_DIR}/.env.backup || true"
fi

# --------------------------------------------------------------- copy files
if [[ -z "$IMAGE_TAG" ]]; then
    # Local build mode — copy source code and Dockerfile
    echo "▸ Copying source files..."
    remote_exec "rm -rf ${REMOTE_DIR}/app"
    remote_copy_dir "$(dirname "$0")/../app"      "${REMOTE_DIR}/"
    remote_copy "${QUADLET_PATCHED:-$QUADLET_SRC}" "${REMOTE_DIR}/remote/scraper-api.container"

    remote_copy "$(dirname "$0")/../requirements.txt"         "${REMOTE_DIR}/requirements.txt"
    remote_copy "$(dirname "$0")/../Dockerfile"               "${REMOTE_DIR}/Dockerfile"
    remote_copy "$(dirname "$0")/../.dockerignore"            "${REMOTE_DIR}/.dockerignore"
    remote_copy "$(dirname "$0")/../openapi.yaml"             "${REMOTE_DIR}/openapi.yaml"
else
    # GHCR mode — only copy the Quadlet file
    echo "▸ Copying Quadlet files..."
    remote_copy "${QUADLET_PATCHED:-$QUADLET_SRC}" "${REMOTE_DIR}/remote/scraper-api.container"
fi

if [[ "$WITHOUT_CONFIG" != "true" ]]; then
    echo "▸ Copying config..."
    remote_copy "$(dirname "$0")/../configs/config.yaml" "${REMOTE_DIR}/configs/config.yaml"
fi

if [[ "$WITH_ENV" == "true" ]]; then
    local_env="$(dirname "$0")/../.env"
    if [[ -f "$local_env" ]]; then
        # Refuse to deploy a .env that still carries the placeholder API key.
        if grep -qE '^SCRAPER_API_KEY=change-me' "$local_env"; then
            echo "✗ Aborting: local .env has SCRAPER_API_KEY=change-me (the default placeholder)."
            echo "  Set a real key in .env before deploying with --with-env."
            exit 1
        fi
        remote_copy "$local_env" "${REMOTE_DIR}/.env"
    fi
    remote_exec "chmod 600 ${REMOTE_DIR}/.env"
fi

# ------------------------------------------------------------- build / pull image
if [[ -n "$IMAGE_TAG" ]]; then
    echo "▸ Pulling pre-built image ${IMAGE_REF}..."
    remote_exec_retry_podman_lock "podman pull ${IMAGE_REF}"
elif [[ "$PULL_ONLY" == "true" ]]; then
    echo "▸ Pulling base image (no build)..."
    remote_exec_retry_podman_lock "cd ${REMOTE_DIR} && podman pull python:3.12-slim-bookworm"
else
    echo "▸ Building container image (this may take a while on a Pi)..."
    remote_exec "cd ${REMOTE_DIR} && podman build --target production -t localhost/scraper-api:latest -f Dockerfile ."
fi

# ----------------------------------------------------------- deploy Quadlet
echo "▸ Deploying Quadlet service..."
remote_exec "mkdir -p ~/.config/containers/systemd/"
remote_exec "cp ${REMOTE_DIR}/remote/scraper-api.container ~/.config/containers/systemd/"

# When pulling from GHCR, update the Quadlet image reference so systemd
# uses the remote image (and survives reboots/restarts).
if [[ -n "$IMAGE_TAG" ]]; then
    echo "▸ Patching Quadlet image reference to ${IMAGE_REF}..."
    remote_exec "sed -i 's|^Image=.*|Image=${IMAGE_REF}|' ~/.config/containers/systemd/scraper-api.container"
fi

# Verify the Quadlet file is in place
echo "▸ Verifying Quadlet installation..."
remote_exec "ls -la ~/.config/containers/systemd/scraper-api.container"

# Remove any stale static service file left over from a previous
# "podman generate systemd" fallback — it takes precedence over
# the Quadlet-generated unit and would pin the old image + port mapping.
echo "▸ Cleaning up stale static service (if any)..."
remote_exec "rm -f ~/.config/systemd/user/scraper-api.service"

# Enable user linger FIRST so the user's systemd instance is active.
# Quadlet won't generate units without a running systemd --user.
echo "▸ Enabling user linger and reloading systemd..."
remote_exec "loginctl enable-linger ${REMOTE_USER} 2>/dev/null || true"
remote_exec "systemctl --user daemon-reload"

echo "▸ Checking generated service..."
SERVICE_EXISTS=false
SERVICE_STARTED=false

# daemon-reload is synchronous but give Quadlet extra time on slower hosts.
for attempt in 1 2 3; do
    sleep 2
    if remote_exec "systemctl --user list-unit-files | grep -q scraper-api.service" 2>/dev/null; then
        SERVICE_EXISTS=true
        break
    fi
done

if [[ "$SERVICE_EXISTS" == "true" ]]; then
    preserve_remote_diagnostics

    # Force-remove any stale container so systemd creates a fresh one
    # with the updated Quadlet configuration (image, ports, env vars).
    echo "▸ Removing stale container (if any)..."
    remote_exec "podman rm -f scraper-api systemd-scraper-api 2>/dev/null || true"

    echo "▸ Starting / restarting service..."
    remote_exec "systemctl --user restart scraper-api.service" && SERVICE_STARTED=true || {
        echo "⚠ Warning: restart failed. Trying start..."
        remote_exec "systemctl --user start scraper-api.service" && SERVICE_STARTED=true || true
    }
else
    echo "⚠ Quadlet did not generate the service. Diagnosing..."
    echo ""
    echo "  # Podman version:"
    remote_exec "podman version --format '{{.Version}}' 2>/dev/null || podman --version" || true
    echo ""
    echo "  # Quadlet generator (should exist at one of these paths):"
    remote_exec "ls -la /usr/lib/systemd/user-generators/podman-user-generator 2>/dev/null || echo '  not found at /usr/lib/systemd/user-generators/'"
    remote_exec "ls -la /usr/libexec/podman/quadlet 2>/dev/null || echo '  not found at /usr/libexec/podman/quadlet'" || true
    echo ""
    echo "  # Quadlet file syntax (dry-run):"
    remote_exec "/usr/libexec/podman/quadlet --dryrun --user 2>&1 || true"
    echo ""
    echo "  # Falling back to podman run..."
    echo ""

    # Ensure data dirs exist and are writable by the container's scraper user.
    remote_exec "mkdir -p ${REMOTE_DIR}/{data,debug,logs}" || true
    remote_exec "chmod 777 ${REMOTE_DIR}/{data,debug,logs}" || true

    preserve_remote_diagnostics

    PODMAN_RUN_CMD="podman run -d --name scraper-api --replace \
        -p ${APP_PORT}:8080 \
        -v ${REMOTE_DIR}/configs/config.yaml:/config/config.yaml:ro,z \
        -v ${REMOTE_DIR}/data:/data:z \
        -v ${REMOTE_DIR}/debug:/debug:z \
        -v ${REMOTE_DIR}/logs:/logs:z \
        --env CONFIG_PATH=/config/config.yaml \
        --env SCRAPER_CACHE_SQLITE_PATH=/data/scraper-cache.db \
        --env SCRAPER_DEBUG_DIR=/debug \
        --env-file ${REMOTE_DIR}/.env \
        --health-cmd \"python -c 'import urllib.request; import sys; urllib.request.urlopen(\\\"http://127.0.0.1:${APP_PORT}/health/deep\\\"); sys.exit(0)'\" \
        --health-interval 30s \
        --health-timeout 10s \
        --health-retries 3 \
        --health-start-period 60s \
        --health-on-failure kill \
        --restart always \
        ${IMAGE_REF}"

    echo "▸ Starting container with podman run..."
    remote_exec "$PODMAN_RUN_CMD" && SERVICE_STARTED=true || {
        echo "⚠ podman run failed. Trying to start existing container..."
        remote_exec "podman start scraper-api" && SERVICE_STARTED=true || true
    }

    if [[ "$SERVICE_STARTED" == "true" ]]; then
        # Give the container a moment to initialize.
        sleep 3
        CONTAINER_OK=false
        FALLBACK_CONTAINER_ID=$(remote_exec "podman ps --filter name=scraper-api --filter status=running -q" 2>/dev/null || echo "")
        if [[ -n "$FALLBACK_CONTAINER_ID" ]]; then
            CONTAINER_OK=true
        fi

        if [[ "$CONTAINER_OK" == "true" ]]; then
            echo "▸ Generating systemd service from running container..."
            remote_exec "mkdir -p ~/.config/systemd/user"
            remote_exec "podman generate systemd --new --name scraper-api > ~/.config/systemd/user/scraper-api.service" || true
            remote_exec "systemctl --user daemon-reload"
            remote_exec "systemctl --user enable scraper-api.service" || true
            # systemctl restart starts a fresh container via the generated unit.
            remote_exec "systemctl --user restart scraper-api.service" && SERVICE_STARTED=true || true
            echo "✓ Systemd service installed (survives reboots)"
        else
            echo "✗ Container exited after podman run. Checking logs..."
            remote_exec "podman logs scraper-api 2>&1 | tail -15" || true
            SERVICE_STARTED=false
        fi
    else
        echo "✗ Fallback also failed."
    fi
fi

# ----------------------------------------------------------- health check
if [[ "$NO_HEALTHCHECK" != "true" && "$SERVICE_STARTED" == "true" ]]; then
    echo "▸ Waiting for container to be ready..."
    sleep 5

    # Health check from the deploy machine targeting the remote host directly.
    # Rootless Podman on Raspberry Pi can fail to serve published ports via
    # localhost within the same SSH session (pasta/slirp4netns quirk), but
    # external access always works — and the deploy machine can already reach
    # the Pi (it just SSHed in). Runs curl locally, no SSH hop needed.
    HEALTH_OK=false
    for i in $(seq 1 24); do
        HEALTH_RESPONSE=$(curl -s -w '%{http_code}' -o /dev/null \
            --connect-timeout 5 --max-time 10 \
            "http://${REMOTE_HOST}:${APP_PORT}/health" 2>/dev/null) \
            || HEALTH_RESPONSE="FAILED"
        if [[ "$HEALTH_RESPONSE" == "200" ]]; then
            HEALTH_OK=true
            break
        fi
        echo "   Attempt $i/24 (http_code=$HEALTH_RESPONSE)..."
        sleep 5
    done

    if [[ "$HEALTH_OK" == "true" ]]; then
        echo "✓ Health check passed — container is responding on port ${APP_PORT}"
    else
        echo "✗ Health check failed after 24 attempts. Debugging:"
        echo ""

        # Find the actual container for debugging
        CONTAINER_ID=$(remote_exec "podman ps -a --filter 'name=scraper-api' -q | head -1" 2>/dev/null || echo "")
        if [[ -n "$CONTAINER_ID" ]]; then
            echo "  # Container status:"
            remote_exec "podman inspect $CONTAINER_ID --format='Status={{.State.Status}}' 2>&1 || true" || true
            echo ""
            echo "  # Container logs:"
            CONTAINER_LOGS=$(remote_exec "podman logs --tail 30 $CONTAINER_ID 2>&1" || true)
            echo "$CONTAINER_LOGS"
            echo ""

            # Surface a specific fix hint for the most common startup failures.
            if echo "$CONTAINER_LOGS" | grep -q "API key must be changed"; then
                echo "  ⚠ Root cause: SCRAPER_API_KEY is still the default 'change-me'."
                echo "    Fix on the Pi:"
                echo "      ssh ${REMOTE_USER}@${REMOTE_HOST} \\"
                echo "        \"sed -i 's/^SCRAPER_API_KEY=.*/SCRAPER_API_KEY=<your-secret>/' ${REMOTE_DIR}/.env\""
                echo "    Or edit your local .env and redeploy with --with-env."
                echo ""
            elif echo "$CONTAINER_LOGS" | grep -q "ValidationError"; then
                echo "  ⚠ Root cause: configuration validation failed (see logs above)."
                echo "    Check ${REMOTE_DIR}/.env on the Pi and correct the offending value."
                echo ""
            elif echo "$CONTAINER_LOGS" | grep -q "PermissionError"; then
                echo "  ⚠ Root cause: a mounted file is not readable by the container user."
                echo "    Check volume mounts and file permissions on the Pi."
                echo ""
            fi

            echo "  # Deployed Quadlet port config:"
            remote_exec "grep -E '(PublishPort|SCRAPER_SERVER_PORT|ContainerName)' ~/.config/containers/systemd/scraper-api.container" || true
            echo ""
            echo "  # Port mapping:"
            remote_exec "podman port $CONTAINER_ID" || true
            echo ""
        fi

        echo "  # Manual health check from the Raspberry Pi:"
        echo "  ssh ${REMOTE_USER}@${REMOTE_HOST} 'curl -v http://localhost:${APP_PORT}/health'"
        echo ""
        echo "  # Service status:"
        echo "  ssh ${REMOTE_USER}@${REMOTE_HOST} 'systemctl --user status scraper-api.service'"
        echo "  ssh ${REMOTE_USER}@${REMOTE_HOST} 'journalctl --user -u scraper-api.service --no-pager | tail -30'"
        echo ""
    fi
fi

# ----------------------------------------------------------- restore .env
if [[ "$WITH_ENV" != "true" ]]; then
    echo "▸ Restoring preserved .env (if exists)..."
    remote_exec "[[ -f ${REMOTE_DIR}/.env.backup ]] && mv ${REMOTE_DIR}/.env.backup ${REMOTE_DIR}/.env || true"
fi

# ------------------------------------------------------------- print summary
echo ""
if [[ "$SERVICE_STARTED" == "true" ]]; then
    if [[ "$NO_HEALTHCHECK" == "true" ]] || [[ "$HEALTH_OK" == "true" ]]; then
        echo "═══ Deploy complete — container is running ═══"
    else
        echo "═══ Deploy complete — container is running BUT health check FAILED ═══"
        echo ""
        echo "The container is up but not responding on port ${APP_PORT}."
        echo "Check the debug output above. Common causes:"
        echo "  - Port mismatch: the image may be hardcoded to a different port"
        echo "  - Check: podman logs --tail 20 scraper-api"
        echo "  - Check: podman port scraper-api"
    fi
    echo ""
    echo "Management commands:"
    echo ""
    echo "  # View logs"
    echo "  journalctl --user -u scraper-api.service -f"
    echo ""
    echo "  # Check status"
    echo "  systemctl --user status scraper-api.service"
    echo ""
    echo "  # Restart"
    echo "  systemctl --user restart scraper-api.service"
    echo ""
    echo "  # Stop"
    echo "  systemctl --user stop scraper-api.service"
else
    echo "═══ Deploy incomplete — container was not started ═══"
    echo ""
    echo "Review the debug output above, or log into the Pi and check:"
    echo ""
    echo "  podman images"
    echo "  systemctl --user daemon-reload"
    echo "  systemctl --user list-unit-files | grep scraper"
    echo "  journalctl --user -u scraper-api.service 2>&1 | tail -20"
    echo "  cat ~/.config/containers/systemd/scraper-api.container"
fi
echo ""
echo "  # Test the API"
echo "  curl -s http://${REMOTE_HOST}:${APP_PORT}/health"
echo "  curl -s -H 'Authorization: Bearer \$(cat ${REMOTE_DIR}/.env | grep SCRAPER_API_KEY | cut -d= -f2)' \\"
echo "       -H 'Content-Type: application/json' \\"
echo "       -d '{\"url\":\"https://example.com\"}' \\"
echo "       http://${REMOTE_HOST}:${APP_PORT}/v1/scrape"
echo ""
