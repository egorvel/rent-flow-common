# Rent Flow Common

Local PostgreSQL, Kafka, Redis, Keycloak and optional observability for RentFlow.
Requires Docker Engine, Docker Compose, Python 3.10+ and OpenSSL 3. Clone Inventory, Pricing
and Reservation alongside Common, and run commands from this directory.

Use [.env.security.example](.env.security.example) and
[.env.observability.example](.env.observability.example) for optional `.env` settings.
Shell variables override `.env`; configure IDE environments separately.

## Setup

Add to your hosts file:

```text
127.0.0.1 auth.rentflow.test
```

Run this once for a fresh local stack.

```bash
./scripts/local-keycloak.sh init
./scripts/local-keycloak.sh bootstrap
./scripts/local-redis.sh init
./scripts/local-redis.sh policy apply
./scripts/local-kafka.sh init
./scripts/local-kafka.sh policy apply
./scripts/local-postgres.sh start
```

For daily startup, run `./scripts/local-dev.sh start`.

For development users (`customer-a`, `customer-b`, `staff`):

```bash
./scripts/local-keycloak.sh fixtures apply
```

Private state lives in ignored `.secrets/security/` and `.secrets/infrastructure/`.
Set `INFRASTRUCTURE_STATE_DIR` in `.env` or the shell to use another infrastructure directory.
Each dependency script owns its setup. `local-dev.sh` only manages the shared stack.

| Dependency | Host address | Compose address |
| --- | --- | --- |
| PostgreSQL | `localhost:5432/rentflow` | `rentflow-postgres:5432/rentflow` |
| Kafka (SCRAM over TLS) | `localhost:9092` | `rentflow-kafka:19092` |
| Redis | `localhost:6379` | `rentflow-redis:6379` |
| Keycloak | `auth.rentflow.test:8180` | `auth.rentflow.test:8180` |

Keycloak issuer: `http://auth.rentflow.test:8180/realms/rentflow-local`.
[Admin console](http://auth.rentflow.test:8180/admin/rentflow-local/console/):
`rentflow-operator`, password in `.secrets/security/rentflow-operator-password`.

Before upgrading an existing Reservation database, read its
[migration instructions](../rent-flow-reservation/.specs/security/design.md#52-consolidated-migration-and-scoped-maintenance):
V6 clears development reservations, replay records and outbox rows.

For an existing Kafka setup, stop the Kafka clients and follow the
[retained-volume upgrade](SECURITY_SPEC.md#upgrade-an-existing-local-broker).

## Run applications

### Compose

After setup:

```bash
docker compose up --build --detach --wait inventory pricing reservation
```

Swagger: `/swagger-ui.html` on each application's port. Use **Authorize** to sign in.

### IDE

Use the `local` profile and `SPRING_DATASOURCE_URL=jdbc:postgresql://localhost:5432/rentflow`.

| Service / instructions | Port | Database username / password |
| --- | --- | --- |
| [Inventory](../rent-flow-inventory/README.md#run-locally) | `8080` | `inventory` / `inventory-local` |
| [Pricing](../rent-flow-pricing/README.md#run-locally) | `8081` | `pricing` / `pricing-local` |
| [Reservation](../rent-flow-reservation/README.md#run-java-locally) | `8082` | `reservation` / `reservation-local` |

For Pricing and Reservation, set `INVENTORY_BASE_URL=http://localhost:8080` and create
`.secrets/ide/` in each service repository with mode `0700`. Symlink the property
`spring.security.oauth2.client.registration.inventory.client-secret` to Common's respective
`.secrets/security/pricing-service-client-secret` or `reservation-service-client-secret`.

For Pricing, also copy or symlink `spring.data.redis.username` and `spring.data.redis.password`
from Common's `.secrets/infrastructure/ide/pricing/`. Keep credential files private.

Set `INVENTORY_KAFKA_CONFIG_DIR` and `RESERVATION_KAFKA_CONFIG_DIR` in their respective IDE
configs to the absolute paths of `ide/inventory` and `ide/reservation` under Common's
infrastructure state directory. Set `KAFKA_BOOTSTRAP_SERVERS` if you changed `KAFKA_PORT`.

## Manage infrastructure

| Command | Purpose |
| --- | --- |
| `./scripts/local-dev.sh start\|stop\|status\|logs` | Manage dependencies; stop preserves data |
| `./scripts/local-postgres.sh help` | PostgreSQL commands |
| `./scripts/local-kafka.sh policy plan\|apply` | Inspect or apply Kafka users, ACLs and topics |
| `./scripts/local-kafka.sh topics` | List Kafka topics using the monitor identity |
| `./scripts/local-kafka.sh verify` | Check private Kafka state and certificate expiry |
| `./scripts/local-kafka.sh certificates renew --apply` | Renew Kafka certificates and recreate the broker on the existing volume |
| `./scripts/local-keycloak.sh help` | Identity management and browser verification |
| `./scripts/local-redis.sh help` | Redis setup, ACLs, credentials and inspection |

See the [Kafka certificate recovery procedure](SECURITY_SPEC.md#kafka-certificate-maintenance).

PostgreSQL/Kafka `reset` deletes their volumes. `docker compose --profile observability down`
preserves volumes; adding `--volumes` deletes data, including identity and telemetry storage.

After a Keycloak policy update:

```bash
./scripts/local-keycloak.sh policy plan
./scripts/local-keycloak.sh policy apply
./scripts/local-keycloak.sh recipients apply
```

Recreate Pricing and Reservation after refreshing their mounted credentials.

Redis requires authentication and uses plaintext TCP. Inspect or apply its policy with:

```bash
./scripts/local-redis.sh policy plan
./scripts/local-redis.sh policy apply
./scripts/local-redis.sh policy verify
./scripts/local-redis.sh cli redis-monitor PING
```

`policy plan` exits with `2` when changes are pending. Apply policy explicitly before startup.
Redis policy application recreates Redis and already-running Pricing/Redis exporter containers.
For other Redis commands, use `./scripts/local-redis.sh cli <identity> <command> [arguments]`;
credentials are read from private files. Restore missing reserved credentials from backup.
See the [security walkthrough](SECURITY_WALKTHROUGH.md) for credential management and recovery,
and the [infrastructure security contract](SECURITY_SPEC.md#20-infrastructure-phase-2-common-preparation-and-early-redis-enforcement--2026-11-30)
for Redis policy and delivery details.

## Observability

After setup, start applications and collectors:

```bash
COMPOSE_PROFILES=observability TRACING_EXPORT_ENABLED=true docker compose up --detach --build
```

[Grafana](http://localhost:3000): `admin` / `rentflow-local`, **RentFlow** dashboard folder.
Override host ports with `GRAFANA_PORT` (default `3000`) and `OTLP_HTTP_PORT` (default `4318`).

For an existing application PostgreSQL volume, initialize the monitoring login once:

```bash
docker compose exec --no-TTY rentflow-postgres bash /docker-entrypoint-initdb.d/40-init-monitoring.sh
```

For IDE traces, set `TRACING_EXPORT_ENABLED=true` and
`TRACING_OTLP_ENDPOINT=http://localhost:4318/v1/traces`. Disable export when collectors are stopped.
IDE logs and host-process metrics require separate collection configuration.

## Verification

Smoke tests require Linux host networking, Docker Compose, Python 3, `curl` and `jq`.

| Command | Scope |
| --- | --- |
| `./scripts/container-smoke-test.sh` | Combined application, security, cache, event and observability checks |
| `./scripts/security-smoke-test.sh` | Keycloak policy, browser login and machine tokens |
| `./scripts/security-smoke-test.sh --inventory` | Identity and Inventory checks |
| `./scripts/security-smoke-test.sh --pricing` | Identity, Inventory and Pricing checks |
| `INFRASTRUCTURE_CONTAINER_TESTS=1 python3 scripts/infrastructure/test_setup.py -v` | Private state, certificates and container credential delivery |
| `INFRASTRUCTURE_CONTAINER_TESTS=1 python3 scripts/infrastructure/test_redis.py -v` | Redis authentication, ACLs and exporter |
| `INFRASTRUCTURE_CONTAINER_TESTS=1 python3 scripts/infrastructure/test_kafka.py -v` | Kafka TLS, ACLs, exporter and retained-volume migration |
| `python3 scripts/observability-smoke-test.py --ready-only` | Running observability stack readiness |

Smoke suites use disposable projects and clean up their resources. Keep their default ports free:
combined APIs `8080`–`8082`, scoped APIs `28080`/`28081`, Keycloak/callback `18180`/`18765`.
Override combined API ports with `INVENTORY_PORT`, `PRICING_PORT`, `RESERVATION_PORT`;
identity ports use `KEYCLOAK_SMOKE_PORT` and `KEYCLOAK_SMOKE_PKCE_PORT`.
See [acceptance checks](SECURITY_WALKTHROUGH.md#acceptance-checks) for details.
