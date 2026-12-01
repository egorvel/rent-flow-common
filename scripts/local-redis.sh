#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: ${0} <command>

Commands:
  init           Initialize Redis credentials, Pricing IDE files and the rendered ACL.
  prepare        Prepare Redis, Pricing and exporter recipient files without starting services.
  recipients apply [name]
                 Refresh all Redis recipients or just redis, redis-monitor or pricing.
  policy plan|apply|verify
                 Plan/apply Redis policy or verify the loaded server policy.
                 Apply recreates Redis and already-running Pricing/exporter callers.
  verify [--containers]
                 Check private Redis files; optionally verify recipient container mounts.
  cli <identity> <command> [arguments]
                 Run a Redis command with a private-file credential.
  rotate-credential <identity> --local-only
                 Rotate an unprovisioned Redis source credential only.
  start          Start Redis with the prepared/applied policy and wait until healthy.
  stop           Stop Redis.
  status         Show the Redis container status.
  logs           Follow the Redis container logs.
  help           Show this help.

Initial setup: init; policy apply. Redis setup does not require Kafka state.
EOF
}

readonly COMMAND="${1:-help}"
if (($# > 0)); then
    shift
fi

case "$COMMAND" in
    init | prepare | recipients | policy | verify | cli | rotate-credential)
        command -v python3 >/dev/null 2>&1 || fail "python3 is required for Redis setup"
        exec python3 "${SCRIPT_DIR}/infrastructure/manage.py" redis "$COMMAND" "$@"
        ;;
esac
(($# == 0)) || fail "${COMMAND} does not accept arguments"
case "$COMMAND" in
    help | --help | -h)
        usage
        exit 0
        ;;
    start | stop | status | logs) ;;
    *)
        usage >&2
        fail "unknown command: ${COMMAND}"
        ;;
esac

command -v docker >/dev/null 2>&1 || fail "docker is required"
docker compose version >/dev/null
compose() {
    docker compose --project-directory "$PROJECT_ROOT" --file "${PROJECT_ROOT}/compose.yaml" "$@"
}
case "$COMMAND" in
    start)
        command -v python3 >/dev/null 2>&1 || fail "python3 is required for Redis management"
        python3 "${SCRIPT_DIR}/infrastructure/manage.py" redis check
        compose up --detach --wait rentflow-redis
        ;;
    stop) compose stop rentflow-redis ;;
    status) compose ps --all rentflow-redis ;;
    logs) compose logs --follow --tail 100 rentflow-redis ;;
esac
