# Kafka and Redis security implementation plan

Status: Common increments 0 and 1 implemented. Increment 2 Common preparation and early Redis
enforcement are implemented; Pricing-owned validation, standalone configuration and service tests
remain outstanding. Increment 3 is implemented across Common, Inventory and Reservation. Normal
Compose and IDE runs use secured Kafka, and acceptance runs use that configuration in disposable
projects. Increment 4 remains proposed.

Implement service identities and permissions for Redis/Kafka, and encrypted Kafka connections during local development,
then carry the same security model into production with different credentials, certificates
and deployment networking. Preserve IDE runs, existing data and the normal startup workflow.
This is a focused subset of [Phase 7 in the security plan](../SECURITY_PLAN.md#phase-7--infrastructure-hardening-before-production-exposure).
Production ingress, Keycloak operations, PostgreSQL hardening and deployment availability remain
separate workstreams.

**Transport decision:** Redis uses authenticated plaintext TCP with the existing network restrictions
and ACLs. Redis TLS, certificates and client trust configuration are excluded from this plan.
Kafka TLS remains in scope.

## Project responsibilities and order

| Project | Responsibility |
| --- | --- |
| [Common](.) | Networks, Redis/Kafka servers, credentials/certificates, user and ACL provisioning, local tools, exporters, combined verification |
| [Pricing](../rent-flow-pricing/) | Redis authentication configuration, cache permission requirements, IDE/standalone setup and service tests |
| [Inventory](../rent-flow-inventory/) | Kafka consumer and DLT producer configuration, group/producer permissions, IDE/standalone setup and service tests |
| [Reservation](../rent-flow-reservation/) | Kafka outbox producer configuration, producer permissions, IDE/standalone setup and service tests |

| Increment | Implementation order | Completion gate |
| --- | --- | --- |
| 0. Shared setup | Common | Repeatable private credential/certificate generation and delivery |
| 1. Network restrictions | Common | Required connections work; unrelated containers cannot reach Redis/Kafka |
| 2. Redis users and ACLs | Common preparation + requested early enforcement → Pricing follow-up | Cache works with restricted credentials; unauthorized operations fail |
| 3. Kafka identities, ACLs and TLS | Common preparation → Inventory → Reservation → coordinated Common enforcement and cleanup | Normal stack uses secured Kafka for publication, consumption, DLT and recovery |
| 4. Lifecycle and integrated verification | Common tooling → affected services → integrated checks | Credential rotation/recovery, Kafka certificate renewal and complete stack acceptance |

Common preparation creates configuration, tooling and isolated fixtures. Enable a dependency's
new security requirements in the normal stack only after its callers and operational tools are
ready. Keep each intermediate default stack usable and run the applicable completion gate.
Prepared service changes must remain compatible with the existing stack until the coordinated
configuration cutover; the completed secured setup must have no automatic unauthenticated fallback.
For increment 2, the user explicitly requested immediate Redis authentication. Common now supplies
the existing Pricing image's supported credential properties, authenticated health checks and
exporter configuration together; Pricing-owned setup validation and standalone support follow.

## 0. Prepare credentials, certificates and local tooling

**Owner: Common. Do this before enabling authentication or TLS.**

The following design decisions are agreed for implementation. This phase prepares generation,
delivery and lifecycle tooling; authentication, ACL and TLS enforcement remain in the later
dependency-specific increments.

| Decision | Agreed approach |
| --- | --- |
| Command interface | Keep `scripts/local-dev.sh` limited to whole-stack start/stop/status/logs. Redis setup/policy/delivery/inspection belongs to `scripts/local-redis.sh`; Kafka setup/certificates and future policy/provisioning belong to `scripts/local-kafka.sh`. Keycloak remains in `scripts/local-keycloak.sh`. Shared Python modules are internal implementation. |
| Private state | Use ignored `.secrets/infrastructure/`, separate from Keycloak's `.secrets/security/`, with an explicit state-directory override for isolated tests and alternate local installations. |
| Development CA | Use one development CA per local infrastructure state for Kafka server certificates and private keys. Redis uses no certificates. |
| Certificate names | Cover Kafka's `rentflow-kafka` and `localhost`; include an IP SAN for `127.0.0.1` when IP-based connections are supported. |
| IDE delivery | Generate per-application files or links compatible with each service's `.secrets/ide/` config-tree import; preserve existing OIDC delivery. |

- Separate initialization, explicit policy application, recipient delivery and rotation operations.
  Initialization creates missing private state; delivery refreshes selected recipient files without
  rotating source credentials. Ordinary startup must not rotate credentials or implicitly apply
  policy changes. Each dependency script selects its own scope; policy commands take no
  additional Redis/Kafka target argument. Live Redis and Kafka policy enforcement belongs to
  increments 2 and 3 respectively.
- Generate missing credentials once in ignored private files. Repeated initialization preserves
  existing values and the CA identity; rotation is explicit. Keep Kafka/Redis credentials separate
  from HTTP/OIDC client secrets and from each other. Incomplete or inconsistent existing CA/key
  material must produce a clear recovery error rather than silently replacing the CA.
- Define separate runtime, monitoring and administration identities. Applications receive only
  their own runtime credentials; provisioning tools receive administrative credentials. Prepare
  for the proposed Redis identities `pricing-cache`, `redis-monitor`, `redis-admin` and Kafka
  identities `reservation-events`, `inventory-events`, `kafka-monitor`, `kafka-provisioner`.
  Broker/controller identity material remains separate from Kafka application identities;
  exact permissions and control-plane authentication are finalized in their later increments.
- Prepare a local development CA and Kafka server certificate generation. Include the actual host
  and container connection names in certificate SANs and prepare client trust configuration.
  Keep hostname verification enabled and use application/tool-specific trust configuration
  without modifying global workstation or JVM trust stores. Production uses separately managed certificate
  material and must not reuse the development CA or credentials.
- Deliver credentials and trust configuration through private files/config-tree properties and
  read-only container mounts. Reuse the existing UID-aware recipient delivery approach: private
  host-owned source files (directories `0700`, secrets `0600`) and separate recipient copies
  readable only by their intended runtime user. Application recipient copies use UID `10001`
  and mode `0400`; verify actual runtime UIDs for Redis, Kafka and exporters before delivery.
  Never place passwords or private keys in tracked files, command arguments or diagnostic output.
- Provide application-specific IDE files and CLI configuration so developers do not have to
  copy credentials into run configurations or type passwords on each startup. CLI wrappers read
  private configuration files; command arguments may contain file paths, never credential values.
  Each application/exporter receives only its own identity and, for Kafka, required trust material;
  Kafka receives its own certificate/key. Public CA certificates may be shared with Kafka clients; the CA
  private key stays with provisioning tooling. Service-side configuration support is delivered
  through the later service-scoped requests.

**Implemented interface:** both `local-redis.sh` and `local-kafka.sh` expose `init`,
`recipients apply [name]`, `verify [--containers]` and
`rotate-credential <identity> --local-only` for their own unprovisioned source credentials.
`local-redis.sh` also exposes `prepare`, `policy plan|apply|verify` and `cli <identity> <command>`.
`local-kafka.sh certificates issue|renew` manages the Kafka leaf certificate; Kafka policy
enforcement remains for increment 3. Redis initialization creates only Redis credentials/files;
Kafka initialization owns its credentials, CA/certificate and staged client files. They reuse
existing shared state without requiring the other dependency's setup. Private state uses
`INFRASTRUCTURE_STATE_DIR` from the shell or `.env`. The development CA lasts 3650 days;
Kafka server certificates last 90 days, with expiry warnings within 30 days. See the
[implementation contract and acceptance](SECURITY_SPEC.md#18-infrastructure-phase-0--2026-11-26)
for staged property files, delivery, rotation limits and recovery.

**Still to finalize:** complete coordinated server credential and certificate
rotation and reload verification during increment 4; initialization never performs implicit rotation.

**Verify:** fresh initialization, repeat initialization, interrupted setup recovery, appropriate
file permissions and intended runtime-user container readability. Reinitialization preserves
credentials and the CA; recovery never silently replaces inconsistent security material. No existing
volume or credential is silently reset or reformatted. Test helpers must use separate disposable
projects, state directories, credentials and certificates, with cleanup on success and failure.

## 1. Restrict network reachability

**Owner: Common. No Java source change should be needed for this increment.**

The following decisions are implemented in Common. The intended connection contract is documented
and implemented with simple Compose separation so the same requirements can later be implemented
and verified in Kubernetes. See the
[implementation contract and acceptance evidence](SECURITY_SPEC.md#19-infrastructure-phase-1--2026-11-27).

| Decision | Agreed approach |
| --- | --- |
| Shared application network | Retain `default` for existing HTTP, application PostgreSQL, Keycloak and telemetry communication. Applications also join their required dependency network. |
| Dependency networks | Add project-scoped `cache` and `messaging` bridge networks with automatic addressing; use no fixed global network names, static subnets or static container IPs. |
| External isolation | Use ordinary bridge networks for the two new networks; do not add `internal: true` or custom firewall machinery in this increment. Preserve the existing internal identity-database network. |
| Monitoring | Attach each dependency exporter to `default` and its dependency network. Prometheus reaches exporters through `default` without joining the dependency networks. |
| Host access | Retain loopback-only Redis/Kafka publications and bind application API publications to `127.0.0.1`, preserving configurable host ports. |
| Maintenance/test tools | Attach tools explicitly to the dependency network they need; do not grant permanent broad membership. |
| Kafka controller | Keep controller port `29093` unpublished and retain its current listener binding and quorum configuration. Separate controller-listener network restrictions are excluded from Phase 1. |
| Verification scope | Use the existing application, Kafka, cache and observability smoke checks; do not maintain a dedicated Docker network inspection/probe framework. |

Replace the shared network access to Redis and Kafka with explicit memberships:

| Dependency network | Members |
| --- | --- |
| `cache` | Redis, Pricing, Redis exporter; explicitly attached maintenance/test tools when needed |
| `messaging` | Kafka, Inventory, Reservation, Kafka exporter; explicitly attached maintenance/test tools when needed |

Document this intended connection contract independently of the deployment mechanism:

| Source | Destination | Required access |
| --- | --- | --- |
| Pricing, Redis exporter | Redis | Allow TCP `6379` |
| Inventory, Reservation, Kafka exporter | Kafka client listener | Allow TCP `19092` |
| Prometheus | Redis/Kafka exporters | Allow metrics access on TCP `9121` / `9308` respectively |
| Host IDE applications and local tools | Published Redis/Kafka listeners | Allow loopback host access on configurable ports, defaulting to `6379` / `9092` |
| Inventory, Reservation | Redis | Deny direct dependency access |
| Pricing | Kafka | Deny direct dependency access |
| Unrelated containers on `default` or another unrelated network | Redis/Kafka dependency addresses | Deny direct dependency access |

- Attach Redis and Kafka only to their required dependency networks. Leaving them on the shared
  application network would preserve access from unrelated services.
- Keep application HTTP communication, Keycloak, PostgreSQL and telemetry connections working
  through their existing networks. Preserve exporter scrape addresses by retaining their `default`
  membership alongside the dependency membership; Redis and Kafka themselves leave `default`.
- Retain loopback-only host publications for Redis `6379` and Kafka's host listener `9092`,
  with configurable ports, so IDE applications and local tools continue to connect.
- Keep Kafka's container client listener `19092` and controller `29093` unpublished. Sharing
  `messaging` still grants access to Kafka's listening ports, including the controller; this
  increment does not isolate the controller from messaging-network members. Preserve the current
  combined broker/controller topology. Control-plane authentication/TLS remains in increment 3.
- Preserve the separate identity-database network. Bind application host ports to `127.0.0.1`
  for the default workstation setup as well. Access from other LAN devices requires an explicit
  alternative deployment configuration.

**Kubernetes handoff:** the connection matrix and allowed/denied scenarios are the lasting contract.
Compose network declarations are the local implementation; Kubernetes will need its own
configuration and verification. For in-cluster dependencies, express the corresponding
restrictions through Kubernetes NetworkPolicies with a networking implementation that enforces
them. Decide production Kafka topology, controller connectivity and any managed-service networking
during that deployment work. Do not build Kubernetes manifests or reproduce a production cluster
topology as part of this increment.

**Verify in Common:** use the existing combined smoke suite to check real Kafka event flows,
cache population/recovery, identity access, exporter scrapes, HTTP/database/telemetry flows,
startup/restart and retained-volume recreation. Preserve Kafka's cluster ID, topics and messages
through unchanged storage configuration. Dedicated network-isolation probes, exact topology
inspection and storage-ID snapshots are excluded by the agreed verification scope. The connection
matrix states the intended policy rather than claiming automated denial coverage.
Use disposable projects/resources and verify cleanup; do not experiment on the developer's stack.
Require **`Combined container smoke verification passed`** whenever `compose.yaml` changes.
Do not claim network separation prevents access by the Docker host/admin. Redis authentication/ACLs
and Kafka authentication/ACLs/TLS belong to their dependency increments.

References: [Compose networks](https://docs.docker.com/reference/compose-file/networks/),
[Kubernetes NetworkPolicies](https://kubernetes.io/docs/concepts/services-networking/network-policies/).

## 2. Introduce Redis users and ACLs

**Order: Common preparation and requested early enforcement → Pricing follow-up.**

Common preparation and normal-stack Redis authentication are implemented. The user explicitly
requested enforcement before the separate Pricing task. Common mounts username/password through
Pricing's existing Spring config-tree import, so its current image works with restricted credentials.
Pricing-owned required-file validation, standalone configuration and service tests remain pending;
the full increment is not complete. See the
[implementation and handoff contract](SECURITY_SPEC.md#20-infrastructure-phase-2-common-preparation-and-early-redis-enforcement--2026-11-30).

| Decision | Agreed approach |
| --- | --- |
| Identities and credentials | Use `pricing-cache`, `redis-monitor` and `redis-admin`, reusing their independent Phase 0 passwords without regeneration. Disable default unauthenticated access at enforcement. |
| Pricing key scope | Use `rentflow:pricing:*`, covering current and future Pricing cache versions without granting another service's namespace. |
| Command permissions | Use explicit allowlists derived from the real Pricing client and configured exporter. Do not grant broad command categories or unused cache-wide operations for convenience. |
| ACL source and local application | Render a private ACL file containing Redis-compatible SHA-256 password hashes from the protected source credentials. Explicitly recreate Redis to load the selected mounted file; do not assume file replacement or ordinary restart reloads a replaced bind-mounted file. |
| Monitoring and health | Preserve current metrics with only their required permissions. Use `redis-monitor` for exporter access and authenticated health checks, including `PING`; keep administrative credentials with explicit provisioning/maintenance tools. |
| Credential delivery | Deliver authentication properties in Phase 2. Use the exporter's supported password-file format. |
| Missing configuration and cache failures | When secured configuration is enabled, missing required private credential files produce a setup/configuration error. Runtime Redis outages, authentication failures and ACL errors retain PostgreSQL fallback and bounded diagnostics. |
| Verification scope | Extend existing Redis integration fixtures and the combined smoke suite with focused authentication/permission and real cache-use checks; add no general infrastructure probe framework. |

### Common preparation

- Define users `pricing-cache`, `redis-monitor` and `redis-admin` using the existing Phase 0
  source credentials. Prepare default-user disablement for the coordinated enforcement step.
- Prepare a rendered private ACL file with password hashes and the configuration/read-only
  mounts needed to load it. Source client passwords remain in their protected private files;
  hashes do not replace the passwords clients need for authentication. Keep policy application
  explicit and separate from initialization, credential generation and ordinary startup.
- Restrict Pricing to its `rentflow:pricing:*` key namespace and required commands. Derive the
  allowlist from actual single/batch reads, writes, expiry, invalidation and client initialization.
  Current cache flows use `GET`, `SET` with expiration, `DEL` and batch `MGET`; finalize the
  literal allowlist with the pinned Spring/Lettuce client. Application flows do not use cache-wide
  clear, `KEYS` or `SCAN`. Key patterns alone do not constrain database-wide commands such as
  `FLUSHALL`; do not grant flushing, ACL administration or server reconfiguration to Pricing.
- Give the exporter only the permissions needed for its current metrics, without enabling
  optional key-value collection, scanning or scripting merely to follow a broad example ACL.
  Render its supported private password-file configuration. Use `redis-monitor` for health
  checks and keep `redis-admin` outside application/exporter containers. Maintenance and smoke
  inspection needing broader commands must use the admin identity rather than widen runtime ACLs.
- Deliver only Pricing's authentication properties; generate no Redis TLS or trust configuration.
  Initialization removes known obsolete generated Pricing TLS properties from earlier setup versions.
  Prepare provisioning-state tracking and the guard against local-only rotation of active Redis
  identities before enforcement, preserving existing credentials and unrelated infrastructure state.
- Prepare an isolated authenticated Redis fixture before changing the normal server default.
  Implemented in `scripts/infrastructure/test_redis.py`, using real Redis/exporter containers.

### Pricing changes

- Configure Redis username/password through supported Spring configuration, using private
  files for credentials. Update IDE instructions and standalone Compose delivery as well. Enable
  required credential-file validation for secured runs. Common already enables authentication;
  standalone and IDE instructions must now follow that contract. Missing files must produce a
  configuration error without making Redis availability a startup/readiness requirement.
- Test the actual `RedisCacheManager` and batch `RedisTemplate` paths with the restricted user.
  Include cache hits, misses, TTL, mutation invalidation and connection initialization. Retain the
  existing cache architecture; do not replace it with a custom Redis authentication/client layer.
- Preserve current optional-cache behavior, HTTP authorization and PostgreSQL fallback.
  Authentication or ACL errors must remain visible in bounded operational diagnostics, even
  when requests successfully fall back to PostgreSQL. Reuse existing error counters/rate-limited
  logging and verify that authentication failures cannot expose passwords in exception output.

### Common enforcement and acceptance

- Enable the ACL configuration and deliver Pricing's runtime credential. Update Redis health
  checks, the exporter, host tools and smoke scripts to use appropriate identities. Recreate Redis
  and affected clients in the coordinated cutover so the selected mounts/configuration take effect.
  Keep subsequent local policy updates explicit: render the ACL file and recreate Redis. Cache
  contents remain disposable and repopulate from PostgreSQL; do not reset business-data volumes.
- Verify missing/wrong credentials fail; Pricing cannot access an unrelated key, change ACLs,
  reconfigure Redis or flush the database. Verify the monitor cannot write cache values. These
  are Redis authentication/permission assertions; an HTTP fallback response may still succeed.
- Assert positive cache population/hits directly: a successful fallback response must not hide
  a broken credential or incomplete allowlist. Cover both single-item and batch operations.
- Recheck Redis outage/recovery, application restart, HTTP permissions and the combined suite.

**Implemented policy and interface:** [security/redis/policy.json](security/redis/policy.json) defines
the explicit runtime, monitor and maintenance allowlists, validated with the current Pricing image
and pinned exporter. `local-redis.sh policy plan|apply|verify`, `prepare`, `verify [--containers]`
and `cli <identity> <command> [arguments]` use protected source files; passwords never appear in
command arguments. Active Pricing delivery contains only `spring.data.redis.username/password`.
Policy application recreates Redis and already-running affected callers;
ordinary startup never applies pending changes.

**Common acceptance:** 18 infrastructure regression tests and three focused Redis tests passed.
The combined suite reported **`Combined container smoke verification passed`**, including real
single/batch cache hits, Redis outage recovery, authenticated exporter scrapes and retained-volume
recreation. Pricing must still complete its owned acceptance above.

References: [Redis ACLs](https://redis.io/docs/latest/operate/oss_and_stack/management/security/acl/),
[Redis security](https://redis.io/docs/latest/operate/oss_and_stack/management/security/),
[Spring Data Redis cache behavior](https://docs.spring.io/spring-data/redis/reference/redis/redis-cache.html).

## 3. Introduce Kafka identities, ACLs and TLS

**Order: Common preparation → Inventory → Reservation → Common enforcement.**

Common preparation provided an isolated secured Kafka fixture. Inventory and Reservation validated
their clients against it. Enforcement enables secured Kafka in the normal Compose stack and
removes the temporary fixture setup in the same cutover.

| Decision | Agreed approach |
| --- | --- |
| Local value and scope | Implement a bounded secured local setup to validate production-facing application configuration, permissions and recovery. Keep one combined broker/controller; do not build a local production cluster or Kubernetes deployment in this phase. |
| Application authentication and transport | Use SCRAM-SHA-512 over TLS (`SASL_SSL`) for both host and container client listeners, retaining server trust and hostname verification. |
| Internal Kafka identity | Use mutual TLS on the internal broker and controller listeners, with separate certificate principals and keys. The isolated fixture verifies this configuration and bootstrap on the pinned Kafka release. |
| Administration | Use a dedicated provisioning identity held outside application/exporter containers. Establish the exact initial bootstrap and ongoing administration privileges explicitly; runtime identities receive no provisioning rights. |
| Daily local behavior | Require secured Kafka for normal IDE and Compose runs. Use the regular secured Compose configuration in disposable projects for acceptance tests. |
| Topic ownership | Provision topics explicitly through Common using service-owned topic contracts; remove local application-startup topic creation. Preserve current local partition, replication and retention settings. |
| Production direction | Leave managed Kafka versus Kubernetes-operated Kafka open. Reuse application configuration, permission/topic contracts and test scenarios; expect deployment, secret delivery and broker provisioning to change. |

**Command ownership:** extend `scripts/local-kafka.sh` with Kafka policy plan/apply, identity/ACL
and topic provisioning, secured inspection and later coordinated rotation. It already owns Kafka
management and Phase 0 preparation/certificate operations. Do not add setup/policy commands or an
optional `kafka` target to `local-dev.sh`; that script remains whole-stack lifecycle orchestration.
Policy commands take no dependency target. At enforcement they manage Kafka for the selected
Compose project, including the default local project and disposable test projects.

### Common preparation

- Configure both application client listeners, host `9092` and container `19092`, for
  `SASL_SSL` with SCRAM-SHA-512.
  Certificates must cover the advertised connection names for both IDE and container clients.
- Protect internal listeners with mutual TLS and separate certificate identities. Issue role
  certificates with client and server purposes from the existing development CA. Preserve the
  combined single-node topology and existing network placement.
- Provision identities `reservation-events`, `inventory-events`, `kafka-monitor` and
  `kafka-provisioner`, separate from broker/controller identities and HTTP/OIDC credentials.
  Reuse their existing Phase 0 source credentials without implicit regeneration or rotation.
- Enable Kafka's KRaft authorizer with deny-by-default permissions and a separate administration
  identity. Prove the initial administrative authentication path before enabling enforcement;
  define literal runtime ACLs and document the provisioning identity's required privileges.
- Move secured local topic provisioning to Common tooling using the provisioning identity.
  Service repositories remain owners of topic names, partition counts and retention contracts;
  Common must preserve those settings when provisioning them.
- Design and rehearse both fresh-volume and retained-volume credential provisioning. Preserve
  cluster ID, topics and messages; never reformat an existing metadata/data volume implicitly.
  Reserve provisioned Kafka credentials and block local-only source rotation before they can
  diverge from server state. Coordinated credential rotation/reload remains in increment 4.
- Prepare an isolated secured broker fixture for the two services' implementation work.

### Local topic provisioning contract

| Topic | Owning service | Partitions | Replication factor | Retention |
| --- | --- | --- | --- | --- |
| `rentflow.reservation.cancelled.v1` | Reservation | 3 | 1 | 7 days |
| `rentflow.inventory.reservation-cancellation.dlt.v1` | Inventory | 3 | 1 | 30 days |

These are the current local requirements. Production availability, replication and sizing remain
deployment decisions; do not assume the local single-replica settings are production defaults.

### Runtime permission contract

| Identity | Required scope |
| --- | --- |
| Reservation | Publish to `rentflow.reservation.cancelled.v1`; required metadata and idempotent producer operations |
| Inventory | Consume that topic with `rentflow.inventory.reservation-cancellation.v1`; publish to `rentflow.inventory.reservation-cancellation.dlt.v1`; required metadata and producer operations |
| Monitor | Only metadata/group/offset operations required by the configured exporter |
| Provisioner/operator | Explicit topic/configuration and security maintenance; held outside application containers |

Confirm the exact ACL set with the real clients. Both applications currently enable producer
idempotence. Runtime users must not gain general topic creation, deletion, ACL administration or
permission to consume arbitrary groups. DLT inspection/replay uses an explicit operator identity.

### Inventory changes first

- Supply Kafka authentication and trust configuration to the consumer, DLT producer and any
  remaining KafkaAdmin usage. Use supported Spring Kafka configuration and private files for
  credentials/trust; retain hostname verification and the existing consumer/producer architecture.
- Replace the current local DLT `NewTopic` provisioning path with the external provisioning
  contract. Retain normal local startup without granting its runtime identity admin privileges.
- Update standalone Compose, IDE setup and service tests. Verify real secured consumption,
  idempotent DLT publication, retries, duplicate handling, restart and broker recovery.

### Reservation changes second

- Supply equivalent authentication/trust configuration to the outbox producer and any remaining
  KafkaAdmin usage. Remove the local cancellation-topic `NewTopic` provisioning path once Common
  tooling is ready to supply it. Retain the existing Spring Kafka producer and outbox architecture.
- Update standalone Compose, IDE setup and tests. Preserve transactional outbox behavior,
  idempotent production, cancellation/expiry processing and recovery after broker failure.

### Common enforcement and acceptance

Deliver the broker switch, service configuration changes, tooling updates and fixture cleanup as
one coordinated cutover across Common, Inventory and Reservation.

- Move the proven broker and exporter settings into Common's normal `compose.yaml`. Require
  SCRAM-SHA-512 over TLS with hostname verification on both client listeners, mutual TLS on the
  broker/controller listeners, and deny-by-default ACLs. Keep the existing addresses, network
  placement and volume. Disable broker topic auto-creation and use authenticated health and
  inspection commands.
- Keep setup explicit through `local-kafka.sh init` and `local-kafka.sh policy apply`. Reuse the
  existing development CA and source credentials. For the existing local stack, stop the Kafka
  clients, recreate the broker against its retained volume, bootstrap the provisioner using the
  broker's internal TLS identity, then provision and verify the runtime users, ACLs and topics
  before restarting the clients. Preserve the cluster ID, topic IDs, messages and consumer offsets.
  Use `policy plan` to inspect missing declarations and drift. Make `policy apply` safe to rerun
  and report incompatible topic settings or unexpected ACLs for review. Keep `local-dev.sh start`
  as the daily lifecycle command. Check policy readiness before starting the applications and
  give operators an actionable error if Kafka policy has yet to be applied.
- Move Kafka authentication, trust and validation out of the temporary `kafka-secured` profile
  into the regular Inventory and Reservation local configuration. Deliver each service's own
  credential and CA files for Common Compose, IDE and supported standalone runs. Remove both
  applications' local `NewTopic` declarations. Use the [Kafka policy](security/kafka/policy.json)
  proven by the Spring clients for normal topic provisioning and runtime permissions. Preserve
  the transactional outbox, producer idempotence and Inventory's retry and DLT behavior.
- Remove Common's `security/kafka/fixture.compose.yaml`, the service repositories'
  `compose.kafka-secured.yaml` overlays, and the fixture-specific commands, environment variables
  and delivery paths. Migrate the secured tests to disposable projects using the regular Compose
  configuration. Update the Common and service READMEs and security and service specs for first
  setup, retained-volume cutover, daily startup, IDE and standalone runs, inspection and testing.
- Update the combined and targeted smoke commands to authenticate with the appropriate identity.
  Keep the synthetic persistence topic and its narrowly scoped test credentials and ACLs confined
  to the disposable smoke project. The normal provisioner, application and exporter scopes
  follow the declared policy.
- Verify wrong/missing credentials, untrusted certificates and hostname mismatches fail.
  Verify valid identities cannot publish to an unrelated topic, join an unrelated consumer group,
  or perform unauthorized administration. Test that Inventory cannot impersonate the Reservation
  publisher on the cancellation topic.
- Exercise fresh setup, migration of a disposable volume seeded with the pre-cutover broker,
  cancellation → outbox → Kafka → Inventory release, expiry, duplicate suppression, DLT delivery,
  broker restart/outage recovery and exporter metrics. Preserve existing HTTP/OIDC authorization
  during verification. Run the required service Maven verification and require
  `Combined container smoke verification passed` from Common's container smoke test.

References: [Kafka SASL/SCRAM](https://kafka.apache.org/43/security/authentication-using-sasl/),
[Kafka ACLs](https://kafka.apache.org/43/security/authorization-and-acls/),
[Kafka TLS](https://kafka.apache.org/43/security/encryption-and-authentication-using-ssl/),
[Kafka listeners](https://kafka.apache.org/43/security/listener-configuration/).

## 4. Verify credential lifecycle and the operational workflow

**Order: Common tooling → affected service repositories → Common integrated verification.**

- **Common, then affected service repositories:** finish explicit per-identity credential and
  reload procedures for Redis and Kafka, including necessary connection-pool or process restarts.
  Verify old credentials are rejected on new connections and other identities still work. Document
  how existing authenticated connections are handled; file replacement does not imply hot reload.
- **Common and Kafka clients:** complete Kafka certificate renewal/reload and trust/hostname
  verification, preserving the CA unless an explicit CA migration is requested. Redis remains on
  authenticated plaintext TCP; no Redis certificate generation, trust delivery or TLS tests are needed.
- **Pricing:** verify cache reconnection after credential changes and Redis recreation for both
  single-item and batch operations, retaining visible degradation and PostgreSQL fallback.
- Rehearse first-time setup, ordinary stop/start, IDE runs, command-line inspection, interrupted
  provisioning recovery and retained-volume recreation. No daily password copying, repeated
  certificate generation, global trust-store modification or data reset should be needed.
- Keep local and production secrets/CAs separate. Production can reuse the permission contracts
  and tests while supplying credentials/certificates through its own deployment secret manager.

## Verification and delivery rules

- Each modified Java repository runs its required full Maven verification lifecycle and applicable
  container tests. Verify authentication, permissions and Kafka TLS against real Redis and Kafka
  instances in disposable projects.
- Whenever Common's `compose.yaml` changes, run `./scripts/container-smoke-test.sh` from Common's
  root and require **`Combined container smoke verification passed`** before declaring completion.
- Keep the existing HTTP/OIDC, cache, cancellation/expiry, persistence and observability checks.
  Update test helpers, maintenance scripts and exporters in the same increment as their dependency.
- Use isolated test resources and verify cleanup on success and failure. Never apply fault
  injection, volume resets or security-policy experiments to the developer's running stack.
- Update short setup/operation instructions in each affected README; put detailed policy and
  acceptance evidence in the relevant security specifications. Review service-specific policy
  details in the owning repository before changing its implementation.

The finished local workflow should still be: initialize private infrastructure state once,
start dependencies through Common, and run applications in Compose or the IDE with their own
credential/trust files. Future startup-command additions and exact property names are finalized
by the implementation work rather than assumed to exist from this plan.
