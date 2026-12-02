"""Kafka policy and cutover rehearsal for isolated Compose projects."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from certificates import Certificates
from delivery import application_files, jaas, recipient_copy, runtime_user
from state import ROOT, SetupError, private_file, require, write

SECURITY = ROOT / "security/kafka"
BOOTSTRAP = "kafka-provisioner"
INTERNAL = "rentflow-kafka:19092"
CA_PATH = "/run/kafka-client/ca.pem"
TRUST = {"ssl.truststore.type": "PEM", "ssl.truststore.location": CA_PATH,
         "ssl.endpoint.identification.algorithm": "https"}
RESOURCE = re.compile(r"ResourcePattern\(resourceType=(\w+), name=([^,]+), patternType=(\w+)\)")
ENTRY = re.compile(r"principal=([^,]+), host=([^,]+), operation=(\w+), permissionType=(\w+)")


def properties(values):
    return "".join(f"{key}={value}\n" for key, value in values.items())


def execute(args, action, *, env=None, data=None, check=True):
    try:
        result = subprocess.run(args, env=env, input=data, capture_output=True, timeout=160)
    except subprocess.TimeoutExpired:
        raise SetupError(action + " timed out") from None
    if check and result.returncode:
        # External diagnostics may contain passwords or record payloads.
        output = result.stdout + result.stderr
        for reason in (b"SaslAuthenticationException", b"SslAuthenticationException",
                       b"TopicAuthorizationException", b"GroupAuthorizationException",
                       b"ClusterAuthorizationException", b"TimeoutException"):
            if reason in output:
                raise SetupError(f"{action} failed ({reason.decode()})")
        raise SetupError(action + " failed; use local-kafka.sh fixture logs for broker diagnostics")
    return result


class Fixture:
    def __init__(self, state):
        state.check_target()
        self.state = state
        self.project = state.target["project"]
        explicit_path = Path(os.environ.get("INFRASTRUCTURE_STATE_DIR", "."))
        require(os.environ.get("COMPOSE_PROJECT_NAME") == self.project and
                bool(re.fullmatch(r"rentflow-kafka-fixture-[a-z0-9][a-z0-9-]*", self.project)) and
                explicit_path.is_absolute() and explicit_path == state.path,
                "Set COMPOSE_PROJECT_NAME=rentflow-kafka-fixture-<name> and an explicit absolute INFRASTRUCTURE_STATE_DIR")
        self.directory = state.path / "kafka/fixture"
        self.env = {**os.environ, "KAFKA_FIXTURE_DIR": str(self.directory)}
        self.base = ["docker", "compose", "--project-directory", str(ROOT),
                     "--file", str(ROOT / "compose.yaml")]
        self.command = self.base + ["--file", str(SECURITY / "fixture.compose.yaml"), "--profile", "observability"]
        self.image = state.config["services"]["rentflow-kafka"]["image"]
        self.policy = json.loads((SECURITY / "policy.json").read_text())

    def compose(self, *args):
        return execute(self.command + list(args), "Kafka fixture Compose " + args[0], env=self.env).stdout

    def reserve(self):
        record = {"project": self.project, "credentials": {
            name: hashlib.sha256(self.state.credential(name).encode()).hexdigest() for name in self.policy["acls"]
        }}
        self.state.save_json("kafka/provisioned.json", record)

    def prepare(self):
        self.reserve()
        certificates = Certificates(self.state)
        ca = (certificates.ca / "cert.pem").read_bytes()
        broker = self.directory / "broker"
        uid, gid = runtime_user(self.state, "kafka")
        for source, target in (("kafka", "server"), ("kafka-broker", "broker"), ("kafka-controller", "controller")):
            pair = certificates.issue(source)
            recipient_copy(self.state, broker / (target + ".pem"),
                           (pair / "cert.pem").read_bytes() + (pair / "key.pem").read_bytes(), uid, gid)
            self.env["KAFKA_FIXTURE_" + target.upper() + "_REVISION"] = hashlib.sha256(
                (pair / "cert.pem").read_bytes()).hexdigest()
        recipient_copy(self.state, broker / "ca.pem", ca, uid, gid)
        recipient_copy(self.state, broker / "bootstrap.properties", properties({
            **TRUST, "security.protocol": "SSL", "ssl.truststore.location": "/run/kafka-security/ca.pem",
            "ssl.keystore.type": "PEM", "ssl.keystore.location": "/run/kafka-security/broker.pem",
            "default.api.timeout.ms": "10000", "request.timeout.ms": "5000"}), uid, gid)
        uid, gid = runtime_user(self.state, "kafka-monitor")
        monitor = self.directory / "monitor"
        recipient_copy(self.state, monitor / "ca.pem", ca, uid, gid)
        recipient_copy(self.state, monitor / "password", self.state.credential("kafka-monitor") + "\n", uid, gid)
        client = self.directory / "client"
        write(client / "ca.pem", ca)
        for name in self.policy["acls"]:
            write(client / (name + ".properties"), properties({
                **TRUST, "security.protocol": "SASL_SSL", "sasl.mechanism": "SCRAM-SHA-512",
                "sasl.jaas.config": jaas(self.state, name).strip(), "default.api.timeout.ms": "10000",
                "request.timeout.ms": "5000"}))
        settings = {"spring.kafka.properties.security.protocol": "SASL_SSL\n",
                    "spring.kafka.properties.sasl.mechanism": "SCRAM-SHA-512\n"}
        for application in ("inventory", "reservation"):
            for filename, value in (application_files(self.state, application, client / "ca.pem") | settings).items():
                write(self.directory / "ide" / application / filename, value)
            for filename, value in application_files(self.state, application, "/run/kafka-client/ca.pem").items():
                recipient_copy(self.state, self.directory / application / filename, value, 10001, 10001)
            for filename, value in settings.items():
                recipient_copy(self.state, self.directory / application / filename, value, 10001, 10001)
            recipient_copy(self.state, self.directory / application / "ca.pem", ca, 10001, 10001)

    def tool(self, tool, *args, identity=BOOTSTRAP, data=None, check=True,
             endpoint=INTERNAL, network=None, config=None, subcommand=()):
        require(identity in self.policy["acls"], "Unknown Kafka fixture identity")
        config = config or self.directory / "client" / (identity + ".properties")
        ca = self.directory / "client/ca.pem"
        private_file(config)
        private_file(ca)
        command = ["docker", "run", "--rm", "-i", "--network", network or self.project + "_messaging",
                   "--user", f"{os.getuid()}:{os.getgid()}",
                   "--mount", f"type=bind,src={config},dst=/run/kafka-client/client.properties,readonly",
                   "--mount", f"type=bind,src={ca},dst={CA_PATH},readonly",
                   "--entrypoint", "/opt/kafka/bin/kafka-" + tool + ".sh", self.image,
                   *subcommand, "--bootstrap-server", endpoint, "--command-config", "/run/kafka-client/client.properties", *args]
        return execute(command, "Kafka fixture " + tool, data=data, check=check)

    def bootstrap(self, tool, *args, data=None):
        command = self.command + ["exec", "-T", "rentflow-kafka", "/opt/kafka/bin/kafka-" + tool + ".sh",
                                  "--bootstrap-server", "rentflow-kafka:29094", "--command-config",
                                  "/run/kafka-security/bootstrap.properties", *args]
        return execute(command, "Kafka internal bootstrap " + tool, env=self.env, data=data)

    def ensure_scram(self, identity, invoke):
        entity = ("--entity-type", "users", "--entity-name", identity)
        output = invoke("configs", "--describe", *entity).stdout.decode()
        if "SCRAM-SHA-512=" not in output:
            password_file = ("SCRAM-SHA-512=password=" + self.state.credential(identity) + "\n").encode()
            invoke("configs", "--alter", *entity, "--add-config-file", "/dev/stdin", data=password_file)

    def acl_drift(self, invoke, identities):
        actual = set()
        current = None
        for line in invoke("acls", "--list").stdout.decode().splitlines():
            if match := RESOURCE.search(line):
                kind, name, pattern = match.groups()
                current = (kind.lower() if kind == "CLUSTER" else f"{kind.lower()}:{name}", pattern)
            if match := ENTRY.search(line):
                principal, host, operation, permission = match.groups()
                require(principal != "User:*" or permission != "ALLOW", "Unexpected wildcard Kafka grant")
                if principal.removeprefix("User:") in identities and principal.startswith("User:"):
                    actual.add((principal[5:], *current, host, operation.replace("_", "").lower(), permission))
        expected = {(identity, resource, "LITERAL", "*", operation.lower(), "ALLOW")
                    for identity in identities for resource, operations in self.policy["acls"][identity].items()
                    for operation in operations}
        require(not actual - expected, "Unexpected ACL for a managed Kafka identity; review before applying policy")
        return expected - actual

    def ensure_acls(self, invoke, identities):
        missing = self.acl_drift(invoke, identities)
        for identity in identities:
            for resource, operations in self.policy["acls"][identity].items():
                needed = [op for op in operations if (identity, resource, "LITERAL", "*", op.lower(), "ALLOW") in missing]
                if not needed:
                    continue
                target = ["--cluster"] if resource == "cluster" else ["--" + resource.split(":", 1)[0], resource.split(":", 1)[1]]
                flags = [flag for op in needed for flag in ("--operation", op)]
                invoke("acls", "--add", "--allow-principal", "User:" + identity, *target, *flags)
        require(not self.acl_drift(invoke, identities), "Kafka ACL readback differs from policy")

    def topic_drift(self):
        missing = []
        listed = self.tool("topics", "--list").stdout.decode().splitlines()
        for topic, spec in self.policy["topics"].items():
            if topic not in listed:
                missing.append(topic)
                continue
            description = self.tool("topics", "--describe", "--topic", re.escape(topic)).stdout.decode()
            require(re.search(rf"PartitionCount:\s*{spec['partitions']}\b", description) and
                    re.search(rf"ReplicationFactor:\s*{spec['replicas']}\b", description) and
                    re.search(rf"\bretention.ms={spec['retention_ms']}\b", description) and
                    re.search(r"\bcleanup.policy=delete(?:,|\s|$)", description),
                    "Kafka topic settings differ for " + topic + "; review without replacing the topic")
        return missing

    def plan(self):
        if not (self.directory / "client" / (BOOTSTRAP + ".properties")).exists() or not self.compose(
                "ps", "-q", "--status", "running", "rentflow-kafka").strip():
            print("Kafka fixture policy pending. Run local-kafka.sh policy apply.")
            return True
        missing_acls = self.acl_drift(self.tool, self.policy["acls"])
        missing_topics = self.topic_drift()
        credentials = self.tool("configs", "--describe", "--entity-type", "users").stdout.decode()
        missing_users = [name for name in self.policy["acls"] if not
                         re.search(rf"\b{re.escape(name)}\b.*SCRAM-SHA-512=", credentials)]
        print(f"Kafka policy: {len(missing_acls)} ACLs, {len(missing_topics)} topics, {len(missing_users)} identities pending.")
        return bool(missing_acls or missing_topics or missing_users)

    def apply(self):
        self.prepare()
        print("Starting the secured fixture broker", flush=True)
        self.compose("up", "--detach", "--wait", "--wait-timeout", "90", "--no-deps", "rentflow-kafka")
        print("Checking Kafka credentials, ACLs and topics", flush=True)
        self.ensure_scram(BOOTSTRAP, self.bootstrap)
        self.ensure_acls(self.bootstrap, (BOOTSTRAP,))
        for identity in self.policy["acls"]:
            if identity != BOOTSTRAP:
                self.ensure_scram(identity, self.tool)
        self.ensure_acls(self.tool, self.policy["acls"])
        for topic in self.topic_drift():
            spec = self.policy["topics"][topic]
            self.tool("topics", "--create", "--if-not-exists", "--topic", topic, "--partitions",
                      str(spec["partitions"]), "--replication-factor", str(spec["replicas"]),
                      "--config", "cleanup.policy=delete", "--config", f"retention.ms={spec['retention_ms']}")
        require(not self.topic_drift(), "Kafka topic provisioning incomplete")
        for identity in self.policy["acls"]:
            if identity != BOOTSTRAP:
                self.tool("topics", "--list", identity=identity)
        self.compose("up", "--detach", "--no-deps", "rentflow-kafka-exporter")
        print("Secured Kafka fixture ready. Source credentials and existing topics preserved.")
