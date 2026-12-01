#!/usr/bin/env bash

set -Eeuo pipefail

readonly PROJECT_NAME="rentflow-common-smoke"
readonly INVENTORY_PORT="${INVENTORY_PORT:-8080}"
readonly PRICING_PORT="${PRICING_PORT:-8081}"
readonly RESERVATION_PORT="${RESERVATION_PORT:-8082}"
readonly INVENTORY_BASE_URL="http://localhost:${INVENTORY_PORT}"
readonly PRICING_BASE_URL="http://localhost:${PRICING_PORT}"
readonly RESERVATION_BASE_URL="http://localhost:${RESERVATION_PORT}"
readonly SERIAL_NUMBER="SMOKE-001"
readonly PRICING_CACHE_KEY="rentflow:pricing:v1:pricingBySerial::${SERIAL_NUMBER}"
readonly KAFKA_SMOKE_TOPIC="rentflow.smoke.events.v1"
readonly KAFKA_SMOKE_MESSAGE='{"eventId":"SMOKE-001","eventType":"smoke-test"}'
readonly CANCELLATION_SERIAL_NUMBER="SMOKE-CANCEL-001"
readonly CANCELLATION_SOURCE_TOPIC="rentflow.reservation.cancelled.v1"
readonly CANCELLATION_DLT_TOPIC="rentflow.inventory.reservation-cancellation.dlt.v1"
readonly CANCELLATION_GROUP="rentflow.inventory.reservation-cancellation.v1"
readonly CANCELLATION_CREATION_KEY="d880f919-2b5c-4f7e-a56d-e047e7d932a6"
readonly CANCELLATION_CREATION_REQUEST='{"orderId":"SMOKE-ORDER","items":[{"serialNumber":"SMOKE-CANCEL-001","startDate":"9999-12-30","endDate":"9999-12-31"}]}'
readonly CANCELLATION_ITEM_RESERVED='{"serialNumber":"SMOKE-CANCEL-001","type":"Industrial drill","name":"Cancellation smoke drill","status":"RESERVED"}'
readonly CANCELLATION_ITEM_AVAILABLE='{"serialNumber":"SMOKE-CANCEL-001","type":"Industrial drill","name":"Cancellation smoke drill","status":"AVAILABLE"}'
readonly EXPIRATION_SERIAL_NUMBER="SMOKE-EXPIRE-001"
readonly EXPIRATION_CONFIRMED_SERIAL_NUMBER="SMOKE-EXPIRE-CONFIRMED-001"
readonly EXPIRATION_ITEM_AVAILABLE='{"serialNumber":"SMOKE-EXPIRE-001","type":"Industrial drill","name":"Expiration smoke drill","status":"AVAILABLE"}'
readonly EXPIRATION_CONFIRMED_ITEM_AVAILABLE='{"serialNumber":"SMOKE-EXPIRE-CONFIRMED-001","type":"Industrial drill","name":"Confirmed expiration smoke drill","status":"AVAILABLE"}'
readonly EXPECTED_ITEM='{"serialNumber":"SMOKE-001","type":"Industrial drill","name":"Smoke drill","status":"AVAILABLE"}'
readonly CREATE_ITEM_REQUEST='{"serialNumber":"SMOKE-001","type":"Industrial drill","name":"Smoke drill","status":"AVAILABLE"}'
readonly EXPECTED_PRICING='{"serialNumber":"SMOKE-001","price":125.50,"weekendRate":1.2500,"longRentalCondition":7,"longRentalDiscount":0.1000,"deposit":300.00}'
readonly CREATE_PRICING_REQUEST='{"serialNumber":"SMOKE-001","price":125.50,"weekendRate":1.2500,"longRentalCondition":7,"longRentalDiscount":0.1000,"deposit":300.00}'
readonly PRICING_CREATION_TRACE_ID="d44b7f0bc3f448d78f6afde7f4b13401"
readonly RESERVATION_CREATION_TRACE_ID="7dcfc683d9344929a91b3451aed49402"
CANCELLATION_RESERVATION_ID=""
EXPIRATION_RESERVATION_ID=""
EXPIRATION_CONFIRMED_RESERVATION_ID=""

export RESERVATION_CANCELLATION_EXPIRATION_HOLD_DURATION="15s"
export COMPOSE_PROJECT_NAME="$PROJECT_NAME"
export COMPOSE_PROFILES="observability"
export TRACING_EXPORT_ENABLED="true"
export TRACING_SAMPLING_PROBABILITY="1.0"
export INVENTORY_PORT PRICING_PORT RESERVATION_PORT
export KEYCLOAK_REALM=rentflow-smoke
export KEYCLOAK_HTTP_PORT="${KEYCLOAK_SMOKE_PORT:-18180}"
export KEYCLOAK_PKCE_PORT="${KEYCLOAK_SMOKE_PKCE_PORT:-18765}"
export SMOKE_HTTP_PROXY="http://127.0.0.1:$((KEYCLOAK_PKCE_PORT + 2))"
export SECURITY_STATE_DIR
SECURITY_STATE_DIR="$(mktemp -d /tmp/rentflow-common-security.XXXXXXXX)"
export INFRASTRUCTURE_STATE_DIR
INFRASTRUCTURE_STATE_DIR="$(mktemp -d /tmp/rentflow-common-infrastructure.XXXXXXXX)"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

cd "$PROJECT_ROOT"

compose() {
    docker compose --project-name "$PROJECT_NAME" "$@"
}

cleanup() {
    compose down --volumes --remove-orphans >/dev/null 2>&1 || true
}

finish_cleanup() {
    docker rm --force "${PROJECT_NAME}-security-proxy" >/dev/null 2>&1 || true
    cleanup
    python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$SECURITY_STATE_DIR"
    python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$INFRASTRUCTURE_STATE_DIR"
}

diagnose_failure() {
    compose ps >&2 || true
    docker logs --tail 12 "${PROJECT_NAME}-security-proxy" >&2 || true
    compose logs --tail 25 inventory pricing reservation >&2 || true
    compose logs --tail 60 rentflow-alloy rentflow-prometheus rentflow-loki rentflow-tempo rentflow-grafana >&2 || true
}

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

auth_curl() {
    command curl --noproxy "" --proxy "$SMOKE_HTTP_PROXY" \
        --proxy-header "@${SECURITY_STATE_DIR}/runtime/smoke-proxy-header" "$@"
}

info() {
    printf '%s\n' "$*"
}

wait_for_service_health() {
    local service="$1"
    local max_attempts="$2"
    local attempt=1
    local container_id
    local health

    while ((attempt <= max_attempts)); do
        container_id="$(compose ps --quiet "$service")"
        if [[ -n "$container_id" ]]; then
            health="$(docker inspect \
                --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
                "$container_id" 2>/dev/null || true)"
            if [[ "$health" == "healthy" ]]; then
                return
            fi
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    compose ps >&2 || true
    fail "$service did not become healthy within ${max_attempts}s"
}

wait_for_http_status() {
    local expected_status="$1"
    local url="$2"
    local max_attempts="$3"
    local attempt=1
    local actual_status

    while ((attempt <= max_attempts)); do
        actual_status="$(auth_curl \
            --silent \
            --output /dev/null \
            --write-out '%{http_code}' \
            --max-time 2 \
            "$url" 2>/dev/null || true)"
        if [[ "$actual_status" == "$expected_status" ]]; then
            return
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    fail "$url did not return HTTP $expected_status within ${max_attempts}s"
}

assert_http_status() {
    local expected_status="$1"
    local url="$2"
    local max_time="${3:-2}"
    local actual_status

    actual_status="$(auth_curl \
        --silent \
        --output /dev/null \
        --write-out '%{http_code}' \
        --max-time "$max_time" \
        "$url" 2>/dev/null || true)"
    [[ "$actual_status" == "$expected_status" ]] \
        || fail "$url returned HTTP $actual_status instead of $expected_status"
}

assert_redis_ping() {
    local response

    response="$(./scripts/local-redis.sh cli redis-monitor PING)"
    [[ "$response" == "PONG" ]] || fail "Redis did not respond to PING"
}

assert_pricing_cache_entry() {
    local exists
    local ttl

    exists="$(./scripts/local-redis.sh cli redis-admin EXISTS "$PRICING_CACHE_KEY")"
    [[ "$exists" == "1" ]] || fail "Pricing did not populate its Redis cache entry"

    ttl="$(./scripts/local-redis.sh cli redis-admin TTL "$PRICING_CACHE_KEY")"
    [[ "$ttl" =~ ^[0-9]+$ ]] && ((ttl > 0)) \
        || fail "Pricing cache entry does not have a positive TTL"
}

assert_pricing_cache_hits() {
    local before after response
    before="$(./scripts/local-redis.sh cli redis-admin INFO stats | awk -F: '/^keyspace_hits:/ {gsub(/\r/, "", $2); print $2}')"
    assert_pricing_cached
    response="$(auth_curl --fail --silent --show-error --max-time 5 --request POST \
        --header 'Content-Type: application/json' --data '["SMOKE-001"]' \
        "${PRICING_BASE_URL}/api/v1/pricing/batch/cached")"
    [[ "$response" == "[$EXPECTED_PRICING]" ]] || fail "Cached batch pricing did not match the persisted pricing"
    after="$(./scripts/local-redis.sh cli redis-admin INFO stats | awk -F: '/^keyspace_hits:/ {gsub(/\r/, "", $2); print $2}')"
    [[ "$before" =~ ^[0-9]+$ && "$after" =~ ^[0-9]+$ ]] && ((after >= before + 2)) \
        || fail "Single and batch pricing reads did not produce Redis cache hits"
}

assert_bootstrap_state() {
    local postgres_user="${POSTGRES_USER:-rentflow_admin}"
    local postgres_db="${POSTGRES_DB:-rentflow}"
    local inventory_user="${INVENTORY_DB_USER:-inventory}"
    local pricing_user="${PRICING_DB_USER:-pricing}"
    local reservation_user="${RESERVATION_DB_USER:-reservation}"
    local expected_role_state
    local role_state
    local table_state

    role_state="$(compose exec --no-TTY rentflow-postgres \
        psql \
        --username "$postgres_user" \
        --dbname "$postgres_db" \
        --tuples-only \
        --no-align \
        --command "
            SELECT namespace.nspname
                   || ':' || role.rolname
                   || ':' || role.rolcanlogin
                   || ':' || role.rolsuper
                   || ':' || role.rolcreatedb
                   || ':' || role.rolcreaterole
            FROM pg_catalog.pg_namespace AS namespace
            JOIN pg_catalog.pg_roles AS role ON role.oid = namespace.nspowner
            WHERE namespace.nspname IN ('inventory', 'pricing', 'reservation')
            ORDER BY namespace.nspname;
        ")"
    expected_role_state="$(printf \
        'inventory:%s:true:false:false:false\npricing:%s:true:false:false:false\nreservation:%s:true:false:false:false' \
        "$inventory_user" \
        "$pricing_user" \
        "$reservation_user")"
    [[ "$role_state" == "$expected_role_state" ]] \
        || fail "Service role/schema bootstrap state is invalid"

    table_state="$(compose exec --no-TTY rentflow-postgres \
        psql \
        --username "$postgres_user" \
        --dbname "$postgres_db" \
        --tuples-only \
        --no-align \
        --command "
            SELECT service_schema.name || ':' || count(app_table.table_name)
            FROM (VALUES ('inventory'), ('pricing'), ('reservation')) AS service_schema(name)
            LEFT JOIN information_schema.tables AS app_table
                ON app_table.table_schema = service_schema.name
            GROUP BY service_schema.name
            ORDER BY service_schema.name;
        ")"
    [[ "$table_state" == $'inventory:0\npricing:0\nreservation:0' ]] \
        || fail "The database bootstrap created application or migration tables"
}

create_kafka_smoke_event() {
    compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-topics.sh \
        --bootstrap-server localhost:19092 \
        --create \
        --if-not-exists \
        --topic "$KAFKA_SMOKE_TOPIC" \
        --partitions 1 \
        --replication-factor 1 >/dev/null

    printf '%s\n' "$KAFKA_SMOKE_MESSAGE" | compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-console-producer.sh \
        --bootstrap-server localhost:19092 \
        --topic "$KAFKA_SMOKE_TOPIC"
}

assert_cancellation_topics() {
    local source_description
    local source_config
    local dlt_description
    local dlt_config

    source_description="$(compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-topics.sh \
        --bootstrap-server localhost:19092 \
        --describe \
        --topic "$CANCELLATION_SOURCE_TOPIC")"
    source_config="$(compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-configs.sh \
        --bootstrap-server localhost:19092 \
        --entity-type topics \
        --entity-name "$CANCELLATION_SOURCE_TOPIC" \
        --describe)"
    dlt_description="$(compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-topics.sh \
        --bootstrap-server localhost:19092 \
        --describe \
        --topic "$CANCELLATION_DLT_TOPIC")"
    dlt_config="$(compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-configs.sh \
        --bootstrap-server localhost:19092 \
        --entity-type topics \
        --entity-name "$CANCELLATION_DLT_TOPIC" \
        --describe)"

    [[ "$source_description" == *"PartitionCount: 3"* ]] \
        || fail "Cancellation source topic does not have three partitions"
    [[ "$source_config" == *"cleanup.policy=delete"* && "$source_config" == *"retention.ms=604800000"* ]] \
        || fail "Cancellation source topic policy is invalid"
    [[ "$dlt_description" == *"PartitionCount: 3"* ]] \
        || fail "Cancellation DLT does not have three partitions"
    [[ "$dlt_config" == *"cleanup.policy=delete"* && "$dlt_config" == *"retention.ms=2592000000"* ]] \
        || fail "Cancellation DLT policy is invalid"
}

create_cancellation_item() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        --request POST \
        --header 'Content-Type: application/json' \
        --data "$CANCELLATION_ITEM_AVAILABLE" \
        "${INVENTORY_BASE_URL}/api/v1/inventory")"
    [[ "$response" == "$CANCELLATION_ITEM_AVAILABLE" ]] \
        || fail "Cancellation smoke item was not created as AVAILABLE"
}

create_cancellation_reservation() {
    local response
    local remainder

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 10 \
        --request POST \
        --header 'Content-Type: application/json' \
        --header "Idempotency-Key: $CANCELLATION_CREATION_KEY" \
        --header "traceparent: 00-${RESERVATION_CREATION_TRACE_ID}-0123456789abcdef-01" \
        --data "$CANCELLATION_CREATION_REQUEST" \
        "${RESERVATION_BASE_URL}/api/v1/reservations")"
    [[ "$response" == *'"serialNumber":"SMOKE-CANCEL-001"'* && "$response" == *'"status":"HELD"'* ]] \
        || fail "Reservation cancellation smoke setup did not create a HELD reservation"
    remainder="${response#*\"id\":\"}"
    [[ "$remainder" != "$response" ]] || fail "Reservation creation response has no ID"
    CANCELLATION_RESERVATION_ID="${remainder%%\"*}"
    [[ "$CANCELLATION_RESERVATION_ID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] \
        || fail "Reservation creation response has an invalid ID"
}

cancel_reservation() {
    local status

    status="$(auth_curl \
        --silent \
        --output /dev/null \
        --write-out '%{http_code}' \
        --max-time 10 \
        --request POST \
        "${RESERVATION_BASE_URL}/api/v1/reservations/${CANCELLATION_RESERVATION_ID}/cancel")"
    [[ "$status" == "204" ]] || fail "Reservation cancellation endpoint returned HTTP $status"
}

assert_cancellation_outbox_count() {
    local postgres_user="${POSTGRES_USER:-rentflow_admin}"
    local postgres_db="${POSTGRES_DB:-rentflow}"
    local count

    count="$(compose exec --no-TTY rentflow-postgres \
        psql \
        --username "$postgres_user" \
        --dbname "$postgres_db" \
        --tuples-only \
        --no-align \
        --command "SELECT count(*) FROM reservation.reservation_cancellation_outbox WHERE record_key = '$CANCELLATION_SERIAL_NUMBER';")"
    [[ "$count" == "1" ]] || fail "Cancellation endpoint did not preserve exactly one logical outbox event"
}

assert_cancellation_reservation_readable() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${RESERVATION_BASE_URL}/api/v1/reservations/${CANCELLATION_RESERVATION_ID}")"
    [[ "$response" == *'"serialNumber":"SMOKE-CANCEL-001"'* && "$response" == *'"status":"CANCELLED"'* ]] \
        || fail "Cancelled reservation was not readable after restart"
}

wait_for_cancellation_item() {
    local expected="$1"
    local attempt=1
    local response

    while ((attempt <= 60)); do
        response="$(auth_curl \
            --silent \
            --show-error \
            --max-time 2 \
            "${INVENTORY_BASE_URL}/api/v1/inventory/${CANCELLATION_SERIAL_NUMBER}" 2>/dev/null || true)"
        if [[ "$response" == "$expected" ]]; then
            return
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    fail "Cancellation smoke item did not reach the expected state"
}

wait_for_cancellation_group() {
    local attempt=1

    while ((attempt <= 60)); do
        if compose exec --no-TTY rentflow-kafka sh -ec \
            "/opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:19092 --describe --group '$CANCELLATION_GROUP' 2>/dev/null | awk '\$1 == \"$CANCELLATION_GROUP\" && \$2 == \"$CANCELLATION_SOURCE_TOPIC\" { found=1; lag += \$6 } END { exit !(found && lag == 0) }'"; then
            return
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    fail "Inventory cancellation consumer did not catch up"
}

cancellation_history() {
    auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${INVENTORY_BASE_URL}/api/v1/inventory-history?page=0&size=100&serialNumber=${CANCELLATION_SERIAL_NUMBER}&sort=timestamp&direction=asc"
}

reserve_cancellation_item_again() {
    local status

    status="$(auth_curl \
        --silent \
        --output /dev/null \
        --write-out '%{http_code}' \
        --max-time 5 \
        --request PATCH \
        --header 'Idempotency-Key: 2c7afe55-d5aa-4d3c-ac6e-8a684a322001' \
        --header 'Content-Type: application/json' \
        --data '[{"serialNumber":"SMOKE-CANCEL-001","status":"RESERVED"}]' \
        "${INVENTORY_BASE_URL}/api/v1/inventory/status")"
    [[ "$status" == "204" ]] || fail "Cancellation smoke item could not be reserved again"
}

assert_cancellation_flow() {
    local history_after_release
    local history_before_duplicate
    local history_after_duplicate

    # Commit a traced outbox row with publication paused, then recreate the JVM.
    # Delivery after re-enabling the relay must retain the durable origin link.
    export RESERVATION_CANCELLATION_RELAY_ENABLED=false
    compose up --detach --no-deps reservation
    wait_for_service_health reservation 120
    create_cancellation_item
    create_cancellation_reservation
    wait_for_cancellation_item "$CANCELLATION_ITEM_RESERVED"
    cancel_reservation
    assert_cancellation_outbox_count
    local durable_context_count
    durable_context_count="$(compose exec --no-TTY rentflow-postgres \
        psql --username "${POSTGRES_USER:-rentflow_admin}" --dbname "${POSTGRES_DB:-rentflow}" \
        --tuples-only --no-align --command \
        "SELECT count(*) FROM reservation.reservation_cancellation_outbox WHERE record_key = '$CANCELLATION_SERIAL_NUMBER' AND published_at IS NULL AND length(traceparent) = 55;")"
    [[ "$durable_context_count" == "1" ]] || fail "Pending cancellation did not retain its origin context"
    export RESERVATION_CANCELLATION_RELAY_ENABLED=true
    compose up --detach --no-deps reservation
    wait_for_service_health reservation 120
    wait_for_cancellation_item "$CANCELLATION_ITEM_AVAILABLE"
    wait_for_cancellation_group
    assert_cancellation_outbox_count
    history_after_release="$(cancellation_history)"
    [[ "$history_after_release" == *'"serialNumber":"SMOKE-CANCEL-001","statusFrom":"RESERVED","statusTo":"AVAILABLE"'* ]] \
        || fail "Cancellation release history is not visible through the public API"

    reserve_cancellation_item_again
    history_before_duplicate="$(cancellation_history)"
    cancel_reservation
    wait_for_cancellation_group
    assert_cancellation_outbox_count
    wait_for_cancellation_item "$CANCELLATION_ITEM_RESERVED"
    history_after_duplicate="$(cancellation_history)"
    [[ "$history_after_duplicate" == "$history_before_duplicate" ]] \
        || fail "Duplicate cancellation created additional release history"
}

create_expiration_item() {
    local request="$1"

    auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        --request POST \
        --header 'Content-Type: application/json' \
        --data "$request" \
        "${INVENTORY_BASE_URL}/api/v1/inventory" >/dev/null
}

create_expiration_reservation() {
    local serial_number="$1"
    local idempotency_key="$2"
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 10 \
        --request POST \
        --header 'Content-Type: application/json' \
        --header "Idempotency-Key: $idempotency_key" \
        --data "{\"orderId\":\"SMOKE-EXPIRATION\",\"items\":[{\"serialNumber\":\"$serial_number\",\"startDate\":\"9999-12-30\",\"endDate\":\"9999-12-31\"}]}" \
        "${RESERVATION_BASE_URL}/api/v1/reservations")"
    printf '%s' "$response" | jq -er '.[0] | select(.status == "HELD" and (.holdExpiresAt | type == "string")) | .id'
}

confirm_expiration_reservation() {
    auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 10 \
        --request PUT \
        --header 'Content-Type: application/json' \
        --data "{\"serialNumber\":\"$EXPIRATION_CONFIRMED_SERIAL_NUMBER\",\"orderId\":\"SMOKE-EXPIRATION\",\"startDate\":\"9999-12-30\",\"endDate\":\"9999-12-31\",\"status\":\"CONFIRMED\"}" \
        "${RESERVATION_BASE_URL}/api/v1/reservations/${EXPIRATION_CONFIRMED_RESERVATION_ID}" >/dev/null
}

wait_for_reservation_status() {
    local reservation_id="$1"
    local expected_status="$2"
    local attempt=1
    local status

    while ((attempt <= 45)); do
        status="$(auth_curl \
            --fail \
            --silent \
            --show-error \
            --max-time 2 \
            "${RESERVATION_BASE_URL}/api/v1/reservations/${reservation_id}" 2>/dev/null \
            | jq -r '.status' || true)"
        if [[ "$status" == "$expected_status" ]]; then
            return
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    fail "Reservation $reservation_id did not reach status $expected_status"
}

wait_for_inventory_status() {
    local serial_number="$1"
    local expected_status="$2"
    local attempt=1
    local status

    while ((attempt <= 60)); do
        status="$(auth_curl \
            --fail \
            --silent \
            --show-error \
            --max-time 2 \
            "${INVENTORY_BASE_URL}/api/v1/inventory/${serial_number}" 2>/dev/null \
            | jq -r '.status' || true)"
        if [[ "$status" == "$expected_status" ]]; then
            return
        fi
        sleep 1
        attempt=$((attempt + 1))
    done

    fail "Inventory item $serial_number did not reach status $expected_status"
}

assert_expiration_outbox_counts() {
    local postgres_user="${POSTGRES_USER:-rentflow_admin}"
    local postgres_db="${POSTGRES_DB:-rentflow}"
    local counts

    counts="$(compose exec --no-TTY rentflow-postgres \
        psql \
        --username "$postgres_user" \
        --dbname "$postgres_db" \
        --tuples-only \
        --no-align \
        --command "SELECT record_key || ':' || count(*) FROM reservation.reservation_cancellation_outbox WHERE record_key IN ('$EXPIRATION_SERIAL_NUMBER', '$EXPIRATION_CONFIRMED_SERIAL_NUMBER') GROUP BY record_key ORDER BY record_key;")"
    [[ "$counts" == "$EXPIRATION_SERIAL_NUMBER:1" ]] \
        || fail "Timed expiration did not produce exactly one event while confirmed expiration produced none"
}

assert_expiration_flow() {
    local history

    create_expiration_item "$EXPIRATION_ITEM_AVAILABLE"
    create_expiration_item "$EXPIRATION_CONFIRMED_ITEM_AVAILABLE"
    EXPIRATION_RESERVATION_ID="$(create_expiration_reservation \
        "$EXPIRATION_SERIAL_NUMBER" \
        "31ee196f-503d-40c3-a717-7f552aca17d1")"
    EXPIRATION_CONFIRMED_RESERVATION_ID="$(create_expiration_reservation \
        "$EXPIRATION_CONFIRMED_SERIAL_NUMBER" \
        "a70ea070-5c8d-407a-9dc8-7dc73062d147")"
    wait_for_inventory_status "$EXPIRATION_SERIAL_NUMBER" "RESERVED"
    wait_for_inventory_status "$EXPIRATION_CONFIRMED_SERIAL_NUMBER" "RESERVED"
    confirm_expiration_reservation

    wait_for_reservation_status "$EXPIRATION_RESERVATION_ID" "CANCELLED"
    wait_for_inventory_status "$EXPIRATION_SERIAL_NUMBER" "AVAILABLE"
    wait_for_cancellation_group
    wait_for_reservation_status "$EXPIRATION_CONFIRMED_RESERVATION_ID" "CONFIRMED"
    wait_for_inventory_status "$EXPIRATION_CONFIRMED_SERIAL_NUMBER" "RESERVED"
    assert_expiration_outbox_counts

    history="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${INVENTORY_BASE_URL}/api/v1/inventory-history?page=0&size=100&serialNumber=${EXPIRATION_SERIAL_NUMBER}&sort=timestamp&direction=asc")"
    [[ "$history" == *'"serialNumber":"SMOKE-EXPIRE-001","statusFrom":"RESERVED","statusTo":"AVAILABLE"'* ]] \
        || fail "Timed expiration release history is not visible through the public API"
}

assert_kafka_smoke_event_readable() {
    local response

    response="$(compose exec --no-TTY rentflow-kafka \
        /opt/kafka/bin/kafka-console-consumer.sh \
        --bootstrap-server localhost:19092 \
        --topic "$KAFKA_SMOKE_TOPIC" \
        --from-beginning \
        --max-messages 1 \
        --timeout-ms 10000 2>/dev/null)"
    [[ "$response" == "$KAFKA_SMOKE_MESSAGE" ]] \
        || fail "Kafka did not return the persisted smoke-test event"
}

assert_inventory_runtime_image() {
    local container_id
    local configured_user
    local entrypoint
    local healthcheck

    container_id="$(compose ps --quiet inventory)"
    configured_user="$(docker inspect --format '{{.Config.User}}' "$container_id")"
    entrypoint="$(docker inspect --format '{{json .Config.Entrypoint}}' "$container_id")"
    healthcheck="$(docker inspect --format '{{json .Config.Healthcheck.Test}}' "$container_id")"

    [[ "$configured_user" == "10001:10001" ]] \
        || fail "Inventory is not configured to run as UID/GID 10001"
    [[ "$entrypoint" == '["java","-jar","/opt/inventory/inventory.jar"]' ]] \
        || fail "Inventory does not use the expected runtime artifact"
    [[ "$healthcheck" == *'"http://localhost:8080/readyz"'* ]] \
        || fail "Inventory health does not depend on readiness"
    [[ "$healthcheck" != *"livez"* ]] \
        || fail "Inventory container health must not use liveness"

    compose exec --no-TTY inventory sh -ec '
        test "$(id -u)" = "10001"
        test "$(id -g)" = "10001"
        test -r /opt/inventory/inventory.jar
        ! command -v javac >/dev/null 2>&1
        ! command -v mvn >/dev/null 2>&1
        ! test -d /workspace
        ! test -d /root/.m2
        ! test -d /home/inventory/.m2
    ' || fail "Inventory runtime image contains build tooling or runs with the wrong identity"
}

assert_pricing_runtime_image() {
    local container_id
    local configured_user
    local entrypoint
    local healthcheck

    container_id="$(compose ps --quiet pricing)"
    configured_user="$(docker inspect --format '{{.Config.User}}' "$container_id")"
    entrypoint="$(docker inspect --format '{{json .Config.Entrypoint}}' "$container_id")"
    healthcheck="$(docker inspect --format '{{json .Config.Healthcheck.Test}}' "$container_id")"

    [[ "$configured_user" == "10001:10001" ]] \
        || fail "Pricing is not configured to run as UID/GID 10001"
    [[ "$entrypoint" == '["java","-jar","/opt/pricing/pricing.jar"]' ]] \
        || fail "Pricing does not use the expected runtime artifact"
    [[ "$healthcheck" == *'"http://localhost:8080/readyz"'* ]] \
        || fail "Pricing health does not depend on readiness"
    [[ "$healthcheck" != *"livez"* ]] \
        || fail "Pricing container health must not use liveness"

    compose exec --no-TTY pricing sh -ec '
        test "$(id -u)" = "10001"
        test "$(id -g)" = "10001"
        test -r /opt/pricing/pricing.jar
        ! command -v javac >/dev/null 2>&1
        ! command -v mvn >/dev/null 2>&1
        ! test -d /workspace
        ! test -d /root/.m2
        ! test -d /home/pricing/.m2
    ' || fail "Pricing runtime image contains build tooling or runs with the wrong identity"
}

assert_reservation_runtime_image() {
    local container_id
    local configured_user
    local entrypoint
    local healthcheck

    container_id="$(compose ps --quiet reservation)"
    configured_user="$(docker inspect --format '{{.Config.User}}' "$container_id")"
    entrypoint="$(docker inspect --format '{{json .Config.Entrypoint}}' "$container_id")"
    healthcheck="$(docker inspect --format '{{json .Config.Healthcheck.Test}}' "$container_id")"

    [[ "$configured_user" == "10001:10001" ]] \
        || fail "Reservation is not configured to run as UID/GID 10001"
    [[ "$entrypoint" == '["java","-jar","/opt/reservation/reservation.jar"]' ]] \
        || fail "Reservation does not use the expected runtime artifact"
    [[ "$healthcheck" == *"/readyz"* ]] \
        || fail "Reservation health does not depend on readiness"
    [[ "$healthcheck" != *"livez"* ]] \
        || fail "Reservation container health must not use liveness"

    compose exec --no-TTY reservation sh -ec '
        test "$(id -u)" = "10001"
        test "$(id -g)" = "10001"
        test -r /opt/reservation/reservation.jar
        ! command -v javac >/dev/null 2>&1
        ! command -v mvn >/dev/null 2>&1
        ! test -d /workspace
        ! test -d /root/.m2
        ! test -d /home/reservation/.m2
    ' || fail "Reservation runtime image contains build tooling or runs with the wrong identity"
}

create_item() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        --request POST \
        --header 'Content-Type: application/json' \
        --data "$CREATE_ITEM_REQUEST" \
        "${INVENTORY_BASE_URL}/api/v1/inventory")"
    [[ "$response" == "$EXPECTED_ITEM" ]] \
        || fail "Create response did not match the inventory contract"
}

assert_item_readable() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${INVENTORY_BASE_URL}/api/v1/inventory/${SERIAL_NUMBER}")"
    [[ "$response" == "$EXPECTED_ITEM" ]] \
        || fail "Persisted inventory item could not be retrieved"
}

create_pricing() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        --request POST \
        --header 'Content-Type: application/json' \
        --header "traceparent: 00-${PRICING_CREATION_TRACE_ID}-0123456789abcdef-01" \
        --data "$CREATE_PRICING_REQUEST" \
        "${PRICING_BASE_URL}/api/v1/pricing")"
    [[ "$response" == "$EXPECTED_PRICING" ]] \
        || fail "Create response did not match the pricing contract"
}

assert_pricing_readable() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${PRICING_BASE_URL}/api/v1/pricing/${SERIAL_NUMBER}")"
    [[ "$response" == "$EXPECTED_PRICING" ]] \
        || fail "Persisted pricing could not be retrieved"
}

assert_pricing_cached() {
    local response

    response="$(auth_curl \
        --fail \
        --silent \
        --show-error \
        --max-time 5 \
        "${PRICING_BASE_URL}/api/v1/pricing/${SERIAL_NUMBER}/cached")"
    [[ "$response" == "$EXPECTED_PRICING" ]] \
        || fail "Cached pricing did not match the persisted pricing"
}

trap finish_cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap diagnose_failure ERR

command -v docker >/dev/null 2>&1 || fail "docker is required"
docker compose version >/dev/null 2>&1 || fail "Docker Compose is required"
command -v curl >/dev/null 2>&1 || fail "curl is required"
command -v python3 >/dev/null 2>&1 || fail "python3 is required"

cleanup

info "Validating Compose configuration"
compose config --quiet

info "Preparing isolated Redis identities and private ACL delivery"
./scripts/local-redis.sh init
./scripts/local-redis.sh prepare

info "Verifying isolated Keycloak provisioning, PKCE, machine grants and persistence"
./scripts/security-smoke-test.sh --combined
python3 scripts/security/combined.py start

info "Building the Inventory, Pricing, and Reservation runtime images"
compose build inventory pricing reservation

info "Starting PostgreSQL and validating all first-run bootstrap owners"
compose up --detach rentflow-postgres
wait_for_service_health rentflow-postgres 60
assert_bootstrap_state

info "Starting Kafka and verifying an explicit topic round trip"
compose up --detach rentflow-kafka
wait_for_service_health rentflow-kafka 90
create_kafka_smoke_event
assert_kafka_smoke_event_readable

info "Restarting Kafka and checking event persistence"
compose restart rentflow-kafka
wait_for_service_health rentflow-kafka 90
assert_kafka_smoke_event_readable

info "Starting Redis and verifying connectivity"
./scripts/local-redis.sh policy apply
./scripts/local-dev.sh start
wait_for_service_health rentflow-redis 30
assert_redis_ping
./scripts/local-redis.sh policy verify

info "Starting the shared observability collectors, stores, and exporters"
compose up --detach rentflow-prometheus rentflow-loki rentflow-tempo rentflow-alloy \
    rentflow-grafana rentflow-postgres-exporter rentflow-redis-exporter rentflow-kafka-exporter
python3 scripts/observability-smoke-test.py --ready-only

info "Starting Inventory, Pricing, and Reservation"
compose up --detach inventory pricing reservation
wait_for_service_health inventory 120
wait_for_service_health pricing 120
wait_for_service_health reservation 120
assert_inventory_runtime_image
assert_pricing_runtime_image
assert_reservation_runtime_image
assert_cancellation_topics

info "Verifying actual Reservation provider policy, ownership, replay and outbound authentication"
python3 scripts/security/reservation_smoke.py

info "Verifying asynchronous reservation cancellation and durable duplicate suppression"
assert_cancellation_flow

info "Verifying automatic HELD expiration and CONFIRMED exclusion"
assert_expiration_flow

info "Creating and retrieving an inventory item and its pricing"
create_item
assert_item_readable
create_pricing
assert_pricing_readable
assert_pricing_cached
assert_pricing_cache_entry

info "Verifying real single-item and batch Redis cache hits with restricted credentials"
assert_pricing_cache_hits

info "Verifying collected metrics, ECS logs, traces, exemplars, dashboards, and alerts"
python3 scripts/observability-smoke-test.py --cancellation-serial "$CANCELLATION_SERIAL_NUMBER" \
    --pricing-creation-trace "$PRICING_CREATION_TRACE_ID" \
    --reservation-creation-trace "$RESERVATION_CREATION_TRACE_ID"

info "Stopping telemetry and checking application readiness and business operations"
compose stop rentflow-alloy rentflow-prometheus rentflow-loki rentflow-tempo rentflow-grafana
assert_http_status 200 "${INVENTORY_BASE_URL}/readyz"
assert_http_status 200 "${PRICING_BASE_URL}/readyz"
assert_http_status 200 "${RESERVATION_BASE_URL}/readyz"
assert_item_readable
assert_pricing_readable
assert_cancellation_reservation_readable

info "Restarting all services and checking database-backed persistence"
compose restart inventory pricing reservation
wait_for_service_health inventory 120
wait_for_service_health pricing 120
wait_for_service_health reservation 120
wait_for_service_health rentflow-keycloak 120
assert_item_readable
assert_pricing_readable
assert_cancellation_reservation_readable

info "Stopping PostgreSQL and checking independent service liveness"
compose stop rentflow-postgres
assert_http_status 200 "${INVENTORY_BASE_URL}/livez"
assert_http_status 200 "${PRICING_BASE_URL}/livez"
assert_http_status 200 "${RESERVATION_BASE_URL}/livez"
assert_http_status 503 "${INVENTORY_BASE_URL}/readyz" 35
assert_http_status 503 "${PRICING_BASE_URL}/readyz" 35
assert_http_status 503 "${RESERVATION_BASE_URL}/readyz" 35

info "Restarting PostgreSQL and checking readiness recovery"
compose start rentflow-postgres
wait_for_service_health rentflow-postgres 60
wait_for_http_status 200 "${INVENTORY_BASE_URL}/readyz" 60
wait_for_http_status 200 "${PRICING_BASE_URL}/readyz" 60
wait_for_http_status 200 "${RESERVATION_BASE_URL}/readyz" 60
wait_for_service_health inventory 60
wait_for_service_health pricing 60
wait_for_service_health reservation 60
assert_item_readable
assert_pricing_readable
assert_cancellation_reservation_readable

info "Stopping Redis and checking Pricing's fail-open cached retrieval"
# Restore collectors so the fallback event is observed as it happens.
compose start rentflow-alloy rentflow-prometheus rentflow-loki rentflow-tempo rentflow-grafana
compose stop rentflow-redis
assert_http_status 200 "${PRICING_BASE_URL}/livez"
assert_http_status 200 "${PRICING_BASE_URL}/readyz"
assert_pricing_cached
python3 scripts/observability-smoke-test.py --redis-fallback-only

info "Restarting Redis and checking cache recovery"
compose start rentflow-redis
wait_for_service_health rentflow-redis 30
assert_pricing_cached
assert_pricing_cache_entry

info "Recreating the combined stack without deleting its volume"
compose down --remove-orphans
compose up --detach
wait_for_service_health rentflow-postgres 60
wait_for_service_health rentflow-redis 30
wait_for_service_health rentflow-kafka 90
wait_for_service_health inventory 120
wait_for_service_health pricing 120
wait_for_service_health reservation 120
wait_for_service_health rentflow-keycloak 120
assert_item_readable
assert_pricing_readable
assert_pricing_cached
assert_pricing_cache_entry
assert_cancellation_reservation_readable
assert_kafka_smoke_event_readable

info "Verifying observability after container recreation with retained storage"
python3 scripts/observability-smoke-test.py --cancellation-serial "$CANCELLATION_SERIAL_NUMBER" \
    --pricing-creation-trace "$PRICING_CREATION_TRACE_ID" \
    --reservation-creation-trace "$RESERVATION_CREATION_TRACE_ID"

info "Combined container smoke verification passed"
