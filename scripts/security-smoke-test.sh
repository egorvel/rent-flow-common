#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}/.."
if [[ "${1:-}" == --combined && $# == 1 ]]; then
    [[ "${COMPOSE_PROJECT_NAME:-}" == rentflow-common-smoke && -n "${SECURITY_STATE_DIR:-}" ]] \
        || { printf 'ERROR: combined smoke requires its isolated project/state\n' >&2; exit 1; }
    exec python3 scripts/security/smoke.py
fi
[[ $# == 0 || ( $# == 1 && ( "$1" == --inventory || "$1" == --pricing ) ) ]] \
    || { printf 'Usage: %s [--combined|--inventory|--pricing]\n' "$0" >&2; exit 1; }
if [[ "${1:-}" == --inventory || "${1:-}" == --pricing ]]; then
    export INVENTORY_PORT="${INVENTORY_SECURITY_SMOKE_PORT:-28080}"
    export POSTGRES_PORT="${INVENTORY_SECURITY_POSTGRES_PORT:-25432}"
    export KAFKA_PORT="${INVENTORY_SECURITY_KAFKA_PORT:-29092}"
fi
if [[ "${1:-}" == --pricing ]]; then
    export PRICING_PORT="${PRICING_SECURITY_SMOKE_PORT:-28081}"
    export REDIS_PORT="${PRICING_SECURITY_REDIS_PORT:-26379}"
fi
export COMPOSE_PROJECT_NAME=rentflow-security-smoke
export KEYCLOAK_REALM=rentflow-smoke
export KEYCLOAK_HTTP_PORT="${KEYCLOAK_SMOKE_PORT:-18180}"
export KEYCLOAK_PKCE_PORT="${KEYCLOAK_SMOKE_PKCE_PORT:-18765}"
export SECURITY_STATE_DIR
SECURITY_STATE_DIR="$(mktemp -d /tmp/rentflow-security-smoke.XXXXXXXX)"
export INFRASTRUCTURE_STATE_DIR
INFRASTRUCTURE_STATE_DIR="$(mktemp -d /tmp/rentflow-security-infrastructure.XXXXXXXX)"
cleanup() {
    docker compose down --volumes --remove-orphans >/dev/null 2>&1 || true
    python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$SECURITY_STATE_DIR"
    python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$INFRASTRUCTURE_STATE_DIR"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
./scripts/local-redis.sh init
./scripts/local-redis.sh prepare
python3 scripts/security/smoke.py
if [[ $# == 1 ]]; then
    ./scripts/local-kafka.sh init
    ./scripts/local-kafka.sh policy apply
fi
if [[ "${1:-}" == --inventory ]]; then
    python3 scripts/security/inventory_smoke.py
elif [[ "${1:-}" == --pricing ]]; then
    python3 scripts/security/pricing_smoke.py
fi
