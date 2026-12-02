"""Kafka policy for the selected local Compose project."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from certificates import Certificates
from delivery import deliver
from state import ROOT, SetupError, private_file, require

SECURITY = ROOT / "security/kafka"
BOOTSTRAP = "kafka-provisioner"
INTERNAL = "rentflow-kafka:19092"
READY = "/var/lib/kafka/data/.rentflow-policy-ready"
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
        if b"address already in use" in output or b"port is already allocated" in output:
            raise SetupError(action + " failed because the Kafka host port is in use; check KAFKA_PORT")
        for reason in (b"SaslAuthenticationException", b"SslAuthenticationException",
                       b"TopicAuthorizationException", b"GroupAuthorizationException",
                       b"ClusterAuthorizationException", b"TimeoutException"):
            if reason in output:
                raise SetupError(f"{action} failed ({reason.decode()})")
        raise SetupError(action + " failed; use local-kafka.sh logs for broker diagnostics")
    return result


class Kafka:
    def __init__(self, state):
        state.check_target()
        self.state = state
        self.project = state.target["project"]
        self.env = os.environ.copy()
        self.command = ["docker", "compose", "--project-directory", str(ROOT),
                        "--file", str(ROOT / "compose.yaml"), "--profile", "observability"]
        self.image = state.config["services"]["rentflow-kafka"]["image"]
        self.policy = json.loads((SECURITY / "policy.json").read_text())
        self.ca = state.path / "certificates/ca/cert.pem"

    def compose(self, *args):
        return execute(self.command + list(args), "Kafka Compose " + args[0], env=self.env).stdout

    def reserve(self):
        record = {"project": self.project, "credentials": {
            name: hashlib.sha256(self.state.credential(name).encode()).hexdigest() for name in self.policy["acls"]
        }}
        self.state.save_json("kafka/provisioned.json", record)

    def tool(self, tool, *args, identity=BOOTSTRAP, data=None, check=True,
             endpoint=INTERNAL, network=None, config=None, subcommand=()):
        require(identity in self.policy["acls"], "Unknown Kafka identity")
        config = config or self.state.path / "cli" / (identity + ".properties")
        private_file(config)
        private_file(self.ca)
        command = ["docker", "run", "--rm", "-i", "--network", network or self.project + "_messaging",
                   "--user", f"{os.getuid()}:{os.getgid()}",
                   "--mount", f"type=bind,src={config},dst=/run/kafka-client/client.properties,readonly",
                   "--mount", f"type=bind,src={self.ca},dst={self.ca},readonly",
                   "--entrypoint", "/opt/kafka/bin/kafka-" + tool + ".sh", self.image,
                   *subcommand, "--bootstrap-server", endpoint, "--command-config", "/run/kafka-client/client.properties", *args]
        return execute(command, "Kafka " + tool, data=data, check=check)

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
        if not self.ready():
            print("Kafka policy pending or broker stopped. Run local-kafka.sh policy apply for first setup.")
            return True
        missing_acls = self.acl_drift(self.tool, self.policy["acls"])
        missing_topics = self.topic_drift()
        credentials = self.tool("configs", "--describe", "--entity-type", "users").stdout.decode()
        missing_users = [name for name in self.policy["acls"] if not
                         re.search(rf"\b{re.escape(name)}\b.*SCRAM-SHA-512=", credentials)]
        print(f"Kafka policy: {len(missing_acls)} ACLs, {len(missing_topics)} topics, {len(missing_users)} identities pending.")
        return bool(missing_acls or missing_topics or missing_users)

    def ready(self):
        return execute(self.command + ["exec", "-T", "rentflow-kafka", "test", "-f", READY],
                       "Kafka readiness", env=self.env, check=False).returncode == 0

    def start(self, *, recreate=False):
        require((self.state.path / "kafka/provisioned.json").is_file(),
                "Kafka policy is pending; run local-kafka.sh init and local-kafka.sh policy apply")
        options = ["--force-recreate"] if recreate else []
        self.compose("up", "--detach", "--no-deps", *options, "rentflow-kafka")
        require(self.ready(), "Kafka policy is pending on this volume; run local-kafka.sh policy apply")
        self.wait_healthy()

    def renew_certificates(self):
        require(self.state.credential_binding(BOOTSTRAP),
                "Kafka policy is pending; run local-kafka.sh policy apply before live renewal")
        for identity in self.policy["acls"]:
            self.state.credential(identity)
        volume = self.state.config["volumes"]["rentflow-kafka-data"]["name"]
        require(execute(["docker", "volume", "inspect", "--format", "{{.Name}}", volume],
                        "Kafka volume inspection", check=False).returncode == 0,
                "Expected Kafka volume is unavailable; check the Docker connection and restore storage before renewal")
        Certificates(self.state).renew_leaves()
        deliver(self.state, "kafka", "kafka")
        print("Recreating Kafka on its existing volume to load the renewed certificates", flush=True)
        self.start(recreate=True)
        print("Kafka server, broker and controller certificates renewed under the existing development CA.")

    def wait_healthy(self):
        container = self.compose("ps", "--quiet", "rentflow-kafka").decode().strip()
        require(bool(container), "Kafka is not running; check local-kafka.sh logs")
        deadline = time.monotonic() + 90
        while True:
            health = execute(["docker", "inspect", "--format", "{{.State.Health.Status}}", container],
                             "Kafka container health").stdout.strip()
            if health == b"healthy":
                break
            require(time.monotonic() < deadline, "Kafka did not become healthy; check local-kafka.sh logs")
            time.sleep(1)
        print("Secured Kafka is ready.")

    def apply(self):
        self.reserve()
        changed = deliver(self.state, "kafka")
        print("Starting the secured Kafka broker", flush=True)
        recreate = ["--force-recreate"] if "kafka" in changed else []
        self.compose("up", "--detach", "--no-deps", *recreate, "rentflow-kafka")
        self.compose("exec", "-T", "rentflow-kafka", "rm", "-f", READY)
        deadline = time.monotonic() + 90
        while True:
            try:
                self.bootstrap("topics", "--list")
                break
            except SetupError:
                require(time.monotonic() < deadline, "Kafka internal TLS bootstrap did not become ready; check local-kafka.sh logs")
                time.sleep(1)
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
        self.compose("exec", "-T", "rentflow-kafka", "touch", READY)
        self.wait_healthy()
        print("Kafka policy applied. Source credentials and existing Kafka data preserved.")
