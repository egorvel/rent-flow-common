"""Acceptance of the secured fixture on the pinned broker, using disposable state and storage."""

import os
from pathlib import Path
import secrets
import socket
import ssl
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from kafka import Fixture, execute, properties, TRUST
from state import ROOT, State, write

EVENTS = "rentflow.reservation.cancelled.v1"
DLT = "rentflow.inventory.reservation-cancellation.dlt.v1"
GROUP = "rentflow.inventory.reservation-cancellation.v1"
SCRIPT = ROOT / "scripts/local-kafka.sh"


@unittest.skipUnless(os.environ.get("INFRASTRUCTURE_CONTAINER_TESTS") == "1", "Enable Kafka fixture acceptance")
class KafkaAcceptanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="rentflow-kafka-phase3-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.project = "rentflow-kafka-fixture-" + secrets.token_hex(6)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.env = {**os.environ, "COMPOSE_PROJECT_NAME": self.project, "INFRASTRUCTURE_STATE_DIR": str(self.path),
                    "KAFKA_PORT": str(self.port), "KAFKA_FIXTURE_DIR": str(self.path / "kafka/fixture"),
                    "KAFKA_FIXTURE_METRICS_PORT": "0"}
        self.base = ["docker", "compose", "--file", str(ROOT / "compose.yaml")]
        self.compose = self.base + ["--file", str(ROOT / "security/kafka/fixture.compose.yaml"),
                                    "--profile", "observability"]
        self.addCleanup(execute, self.compose + ["down", "--volumes", "--remove-orphans"],
                        "Fixture cleanup", env=self.env)
        self.command("init")

    def command(self, *args, code=0):
        result = execute([str(SCRIPT), *args], "Kafka wrapper", env=self.env, check=False)
        self.assertEqual(result.returncode, code, result.stdout.decode() + result.stderr.decode())
        return result.stdout

    def sources(self):
        return {p.name: p.read_bytes() for p in (self.path / "credentials").glob("*.password")}

    def fixture(self):
        with patch.dict(os.environ, self.env):
            state = State()
            try:
                return Fixture(state)
            finally:
                state.close()

    def legacy(self, tool, *arguments, data=None, subcommand=()):
        return execute(self.base + ["exec", "-T", "rentflow-kafka", "/opt/kafka/bin/kafka-" + tool + ".sh",
                                    *subcommand, "--bootstrap-server", "rentflow-kafka:19092", *arguments],
                       "Legacy fixture " + tool, env=self.env, data=data).stdout

    def test_retained_cutover_preserves_cluster_topics_and_messages(self):
        execute(self.base + ["up", "-d", "--wait", "--wait-timeout", "90", "rentflow-kafka"],
                "Legacy fixture startup", env=self.env)
        cluster = self.legacy("cluster", subcommand=("cluster-id",))
        self.legacy("topics", "--create", "--topic", EVENTS, "--partitions", "3", "--replication-factor", "1",
                    "--config", "cleanup.policy=delete", "--config", "retention.ms=604800000")
        metadata = self.legacy("topics", "--describe", "--topic", EVENTS)
        self.legacy("console-producer", "--topic", EVENTS, "--sync", data=b"retained-event\n")
        before = self.sources()
        ca = (self.path / "certificates/ca/cert.pem").read_bytes()
        self.command("policy", "plan", code=2)
        self.command("policy", "apply")
        fixture = self.fixture()
        self.assertEqual(fixture.tool("cluster", subcommand=("cluster-id",)).stdout, cluster)
        after = fixture.tool("topics", "--describe", "--topic", EVENTS).stdout
        self.assertEqual(metadata.split(b"TopicId:")[1].split()[0], after.split(b"TopicId:")[1].split()[0])
        consumed = fixture.tool("console-consumer", "--topic", EVENTS, "--group", GROUP,
                                "--from-beginning", "--max-messages", "1", "--timeout-ms", "12000",
                                identity="inventory-events").stdout
        self.assertIn(b"retained-event", consumed)
        self.command("fixture", "down")
        self.command("policy", "apply")
        self.command("policy", "plan")
        self.assertEqual(fixture.tool("cluster", subcommand=("cluster-id",)).stdout, cluster)
        self.assertTrue(before == self.sources(), "Existing Kafka source credentials changed")
        self.assertTrue(ca == (self.path / "certificates/ca/cert.pem").read_bytes(), "Development CA changed")

    def test_fresh_policy_both_listeners_permissions_and_exporter(self):
        self.command("policy", "apply")
        self.command("policy", "plan")
        fixture = self.fixture()
        self.assertEqual(set(self.command("fixture", "topics").decode().split()), {EVENTS, DLT})
        self.command("rotate-credential", "inventory-events", "--local-only", code=1)
        fixture.tool("console-producer", "--topic", EVENTS, "--sync", "--command-property", "enable.idempotence=true",
                     identity="reservation-events", data=b"secured-event\n",
                     endpoint=f"localhost:{self.port}", network="host")
        read = fixture.tool("console-consumer", "--topic", EVENTS, "--group", GROUP,
                            "--from-beginning", "--max-messages", "1", "--timeout-ms", "12000",
                            identity="inventory-events").stdout
        self.assertIn(b"secured-event", read)
        fixture.tool("console-producer", "--topic", DLT, "--sync", "--command-property", "enable.idempotence=true",
                     identity="inventory-events", data=b"dead-letter\n")
        result = fixture.tool("get-offsets", "--topic", DLT, identity="kafka-monitor").stdout
        self.assertTrue(any(line.endswith(b":1") for line in result.splitlines()))
        for identity, topic in (("inventory-events", EVENTS), ("kafka-monitor", EVENTS), ("reservation-events", DLT)):
            # Exercise the topic ACL itself, including for the monitor which cannot initialize an idempotent producer.
            result = fixture.tool("console-producer", "--topic", topic, "--sync", "--max-block-ms", "5000",
                                  "--command-property", "enable.idempotence=false", identity=identity,
                                  check=False, data=b"denied\n")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"TopicAuthorizationException", result.stdout + result.stderr)
        result = fixture.tool("console-consumer", "--topic", EVENTS, "--group", "rentflow.unrelated", "--timeout-ms", "5000",
                              identity="inventory-events", check=False)
        self.assertIn(b"GroupAuthorizationException", result.stdout + result.stderr)
        result = fixture.tool("topics", "--create", "--topic", "rentflow.unrelated", "--partitions", "1",
                              "--replication-factor", "1", identity="reservation-events", check=False)
        self.assertIn(b"AuthorizationException", result.stdout + result.stderr)
        bad = self.path / "bad.properties"
        write(bad, properties({**TRUST, "security.protocol": "SASL_SSL", "sasl.mechanism": "SCRAM-SHA-512",
                               "sasl.jaas.config": 'org.apache.kafka.common.security.scram.ScramLoginModule required '
                                                   'username="reservation-events" password="wrong";',
                               "default.api.timeout.ms": "5000", "request.timeout.ms": "3000"}))
        result = fixture.tool("topics", "--list", config=bad, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"SaslAuthenticationException", result.stdout + result.stderr)
        write(bad, properties({**TRUST, "security.protocol": "SSL", "default.api.timeout.ms": "5000",
                               "request.timeout.ms": "3000"}))
        for endpoint in ("rentflow-kafka:19092", "rentflow-kafka:29093", "rentflow-kafka:29094"):
            result = fixture.tool("topics", "--list", endpoint=endpoint, config=bad, check=False)
            self.assertNotEqual(result.returncode, 0, "Kafka listener accepted a client without credentials")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            trust = ssl.create_default_context(cafile=self.path / "kafka/fixture/client/ca.pem")
            with self.assertRaises(ssl.SSLCertVerificationError):
                trust.wrap_socket(connection, server_hostname="wrong-name")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            with self.assertRaises(ssl.SSLCertVerificationError):
                ssl.create_default_context().wrap_socket(connection, server_hostname="localhost")
        address = fixture.compose("port", "rentflow-kafka-exporter", "9308").decode().strip()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with urlopen(f"http://{address}/metrics", timeout=5) as response:
                    body = response.read().decode()
                lag = any(line.startswith("kafka_consumergroup_lag{") and GROUP in line and EVENTS in line
                          for line in body.splitlines())
                if "kafka_brokers 1" in body and lag:
                    return
            except OSError:
                pass
            time.sleep(1)
        self.fail("Authenticated exporter did not emit broker, topic and consumer group metrics")
