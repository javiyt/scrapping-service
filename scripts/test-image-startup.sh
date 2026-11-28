#!/usr/bin/env bash
# Exercise the image's default command and the commands used by Quadlet.
set -euo pipefail

image=${1:?Usage: test-image-startup.sh IMAGE}
container_id=""
cleanup() {
    if [[ -n "$container_id" ]]; then
        docker logs "$container_id" 2>&1 || true
        docker rm -f "$container_id" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

check_startup() {
    local label=$1
    shift
    echo "Checking startup: $label"
    container_id=$(docker run -d -p 127.0.0.1::8080 \
        -e SCRAPER_API_KEY=ci-smoke-test-key "$image" "$@")
    local port
    port=$(docker port "$container_id" 8080/tcp | sed 's/.*://')

    for ((attempt = 1; attempt <= 60; attempt++)); do
        if curl --fail --silent --max-time 2 "http://127.0.0.1:${port}/health" >/dev/null; then
            echo "Health check passed: $label"
            docker rm -f "$container_id" >/dev/null
            container_id=""
            return 0
        fi
        if [[ $(docker inspect --format '{{.State.Running}}' "$container_id") != true ]]; then
            echo "Container exited during startup: $label" >&2
            return 1
        fi
        sleep 1
    done
    echo "Health check timed out: $label" >&2
    return 1
}

check_startup 'image default'
for quadlet in remote/scraper-api.container remote/scraper-api-full.container; do
    command_line=$(sed -n 's/^Exec=//p' "$quadlet")
    if [[ -z "$command_line" || "$command_line" == *$'\n'* ]]; then
        echo "Expected one Exec directive in $quadlet" >&2
        exit 1
    fi
    read -r -a command_args <<< "$command_line"
    check_startup "$quadlet" "${command_args[@]}"
done
