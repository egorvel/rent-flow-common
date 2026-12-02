"""Secured Compose Kafka acceptance with disposable state and storage."""

import os
from pathlib import Path
import secrets
import socket
import ssl
import tempfile
import time
import unittest
from unittest.mock import patch

from kafka import Kafka, execute, properties
from state import ROOT, SetupError, State, write

EVENTS = "rentflow.reservation.cancelled.v1"
DLT = "rentflow.inventory.reservation-cancellation.dlt.v1"
GROUP = "rentflow.inventory.reservation-cancellation.v1"
SCRIPT = ROOT / "scripts/local-kafka.sh"


@unittest.skipUnless(os.environ.get("INFRASTRUCTURE_CONTAINER_TESTS") == "1", "Enable secured Kafka acceptance")
class KafkaAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="rentflow-kafka-phase3-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.project = "rentflow-kafka-test-" + secrets.token_hex(6)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.env = {**os.environ, "COMPOSE_PROJECT_NAME": self.project, "INFRASTRUCTURE_STATE_DIR": str(self.path),
                    "KAFKA_PORT": str(self.port)}
        self.compose = ["docker", "compose", "--file", str(ROOT / "compose.yaml"), "--profile", "observability"]
        self.addCleanup(execute, self.compose + ["down", "--volumes", "--remove-orphans"],
                        "Disposable Kafka project cleanup", env=self.env)
        self.command("init")

    def command(self, *args, code=0):
        result = execute([str(SCRIPT), *args], "Kafka wrapper", env=self.env, check=False)
        self.assertEqual(result.returncode, code, result.stdout.decode() + result.stderr.decode())
        return result.stdout

    def sources(self):
        return {p.name: p.read_bytes() for p in (self.path / "credentials").glob("*.password")}

    def broker(self):
        with patch.dict(os.environ, self.env):
            state = State()
            try:
                return Kafka(state)
            finally:
                state.close()

    def legacy(self, tool, *arguments, data=None, subcommand=()):
        return execute(["docker", "exec", "-i", self.project + "-legacy", "/opt/kafka/bin/kafka-" + tool + ".sh",
                        *subcommand, "--bootstrap-server", "localhost:19092", *arguments],
                       "Pre-cutover Kafka " + tool, data=data).stdout

    def seed_retained_volume(self):
        broker = self.broker()
        volume = self.project + "_rentflow-kafka-data"
        execute(["docker", "volume", "create", "--label", "com.docker.compose.project=" + self.project,
                 "--label", "com.docker.compose.volume=rentflow-kafka-data", volume], "Migration test volume")
        # Seed storage with the pre-cutover listener configuration on the same Kafka version.
        settings = {"KAFKA_NODE_ID": "1", "KAFKA_PROCESS_ROLES": "broker,controller",
                    "KAFKA_CONTROLLER_QUORUM_VOTERS": "1@rentflow-kafka:29093",
                    "KAFKA_LISTENERS": "CONTROLLER://:29093,INTERNAL://:19092,HOST://:9092",
                    "KAFKA_ADVERTISED_LISTENERS": "INTERNAL://rentflow-kafka:19092,HOST://localhost:9092",
                    "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP": "CONTROLLER:PLAINTEXT,INTERNAL:PLAINTEXT,HOST:PLAINTEXT",
                    "KAFKA_INTER_BROKER_LISTENER_NAME": "INTERNAL", "KAFKA_CONTROLLER_LISTENER_NAMES": "CONTROLLER",
                    "KAFKA_LOG_DIRS": "/var/lib/kafka/data", "KAFKA_AUTO_CREATE_TOPICS_ENABLE": "false",
                    "KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR": "1", "KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS": "0",
                    "CLUSTER_ID": broker.state.config["services"]["rentflow-kafka"]["environment"]["CLUSTER_ID"]}
        flags = [flag for key, value in settings.items() for flag in ("--env", key + "=" + value)]
        name = self.project + "-legacy"
        execute(["docker", "run", "--detach", "--name", name, "--hostname", "rentflow-kafka",
                 "--mount", f"type=volume,src={volume},dst=/var/lib/kafka/data", *flags, broker.image],
                "Pre-cutover Kafka startup")
        try:
            deadline = time.monotonic() + 60
            while True:
                try:
                    cluster = self.legacy("cluster", subcommand=("cluster-id",))
                    break
                except SetupError:
                    self.assertLess(time.monotonic(), deadline, "Pre-cutover Kafka did not become ready")
                    time.sleep(1)
            self.legacy("topics", "--create", "--topic", EVENTS, "--partitions", "3", "--replication-factor", "1",
                        "--config", "cleanup.policy=delete", "--config", "retention.ms=604800000")
            metadata = self.legacy("topics", "--describe", "--topic", EVENTS)
            self.legacy("console-producer", "--topic", EVENTS, "--sync", data=b"retained-event\n")
            self.legacy("console-consumer", "--topic", EVENTS, "--group", GROUP, "--from-beginning", "--max-messages", "1",
                        "--timeout-ms", "12000", "--command-property", "enable.auto.commit=true",
                        "--command-property", "auto.commit.interval.ms=100")
            offsets = self.offsets(self.legacy("consumer-groups", "--describe", "--group", GROUP))
            self.assertTrue(any(offset == b"1" for _, offset in offsets), "Pre-cutover consumer offset was not committed")
            return cluster, metadata, offsets
        finally:
            execute(["docker", "stop", "--time", "20", name], "Pre-cutover Kafka shutdown")
            execute(["docker", "rm", name], "Pre-cutover Kafka container cleanup")

    def offsets(self, output):
        return {(row[2], row[3]) for line in output.splitlines() if (row := line.split())[:2] ==
                [GROUP.encode(), EVENTS.encode()] and len(row) > 3}

    def test_retained_cutover_preserves_cluster_topics_and_messages(self):
        cluster, metadata, offsets = self.seed_retained_volume()
        before = self.sources()
        ca = (self.path / "certificates/ca/cert.pem").read_bytes()
        self.command("policy", "plan", code=2)
        self.command("policy", "apply")
        broker = self.broker()
        self.assertEqual(broker.tool("cluster", subcommand=("cluster-id",)).stdout, cluster)
        after = broker.tool("topics", "--describe", "--topic", EVENTS).stdout
        self.assertEqual(metadata.split(b"TopicId:")[1].split()[0], after.split(b"TopicId:")[1].split()[0])
        self.assertEqual(self.offsets(broker.tool("consumer-groups", "--describe", "--group", GROUP,
                                                 identity="kafka-monitor").stdout), offsets)
        consumed = broker.bootstrap("console-consumer", "--topic", EVENTS, "--group", "rentflow.migration.read",
                                    "--from-beginning", "--max-messages", "1", "--timeout-ms", "12000").stdout
        self.assertIn(b"retained-event", consumed)
        broker.compose("down")
        self.command("start")
        self.command("policy", "apply")
        self.command("policy", "plan")
        self.assertEqual(broker.tool("cluster", subcommand=("cluster-id",)).stdout, cluster)
        self.assertTrue(before == self.sources(), "Existing Kafka source credentials changed")
        self.assertTrue(ca == (self.path / "certificates/ca/cert.pem").read_bytes(), "Development CA changed")

    def test_fresh_policy_both_listeners_permissions_and_exporter(self):
        self.command("policy", "apply")
        self.command("policy", "plan")
        broker = self.broker()
        self.assertEqual(set(self.command("topics").decode().split()), {EVENTS, DLT})
        self.command("rotate-credential", "inventory-events", "--local-only", code=1)
        broker.tool("console-producer", "--topic", EVENTS, "--sync", "--command-property", "enable.idempotence=true",
                     identity="reservation-events", data=b"secured-event\n",
                     endpoint=f"localhost:{self.port}", network="host")
        read = broker.tool("console-consumer", "--topic", EVENTS, "--group", GROUP,
                            "--from-beginning", "--max-messages", "1", "--timeout-ms", "12000",
                            identity="inventory-events").stdout
        self.assertIn(b"secured-event", read)
        broker.tool("console-producer", "--topic", DLT, "--sync", "--command-property", "enable.idempotence=true",
                     identity="inventory-events", data=b"dead-letter\n")
        result = broker.tool("get-offsets", "--topic", DLT, identity="kafka-monitor").stdout
        self.assertTrue(any(line.endswith(b":1") for line in result.splitlines()))
        for identity, topic in (("inventory-events", EVENTS), ("kafka-monitor", EVENTS), ("reservation-events", DLT)):
            # Exercise the topic ACL itself, including for the monitor which cannot initialize an idempotent producer.
            result = broker.tool("console-producer", "--topic", topic, "--sync", "--max-block-ms", "5000",
                                  "--command-property", "enable.idempotence=false", identity=identity,
                                  check=False, data=b"denied\n")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"TopicAuthorizationException", result.stdout + result.stderr)
        result = broker.tool("console-consumer", "--topic", EVENTS, "--group", "rentflow.unrelated", "--timeout-ms", "5000",
                              identity="inventory-events", check=False)
        self.assertIn(b"GroupAuthorizationException", result.stdout + result.stderr)
        result = broker.tool("topics", "--create", "--topic", "rentflow.unrelated", "--partitions", "1",
                              "--replication-factor", "1", identity="reservation-events", check=False)
        self.assertIn(b"AuthorizationException", result.stdout + result.stderr)
        bad = self.path / "bad.properties"
        trust_settings = {"ssl.truststore.type": "PEM", "ssl.truststore.location": str(broker.ca),
                          "ssl.endpoint.identification.algorithm": "https"}
        write(bad, properties({**trust_settings, "security.protocol": "SASL_SSL", "sasl.mechanism": "SCRAM-SHA-512",
                               "sasl.jaas.config": 'org.apache.kafka.common.security.scram.ScramLoginModule required '
                                                   'username="reservation-events" password="wrong";',
                               "default.api.timeout.ms": "5000", "request.timeout.ms": "3000"}))
        result = broker.tool("topics", "--list", config=bad, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"SaslAuthenticationException", result.stdout + result.stderr)
        write(bad, properties({**trust_settings, "security.protocol": "SSL", "default.api.timeout.ms": "5000",
                               "request.timeout.ms": "3000"}))
        for endpoint in ("rentflow-kafka:19092", "rentflow-kafka:29093", "rentflow-kafka:29094"):
            result = broker.tool("topics", "--list", endpoint=endpoint, config=bad, check=False)
            self.assertNotEqual(result.returncode, 0, "Kafka listener accepted a client without credentials")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            trust = ssl.create_default_context(cafile=broker.ca)
            with self.assertRaises(ssl.SSLCertVerificationError):
                trust.wrap_socket(connection, server_hostname="wrong-name")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            with self.assertRaises(ssl.SSLCertVerificationError):
                ssl.create_default_context().wrap_socket(connection, server_hostname="localhost")
        broker.compose("up", "--detach", "rentflow-kafka-exporter")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            metrics = execute(["docker", "run", "--rm", "--network", self.project + "_messaging",
                               "--entrypoint", "wget", broker.state.config["services"]["rentflow-redis"]["image"],
                               "-qO-", "-T", "3", "http://rentflow-kafka-exporter:9308/metrics"],
                              "Kafka exporter scrape", check=False).stdout.decode()
            lag = any(line.startswith("kafka_consumergroup_lag{") and GROUP in line and EVENTS in line
                      for line in metrics.splitlines())
            if "kafka_brokers 1" in metrics and lag:
                return
            time.sleep(1)
        self.fail("Authenticated exporter did not emit broker, topic and consumer group metrics")
