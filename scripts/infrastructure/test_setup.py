"""Isolated Phase 0 acceptance. No developer state, service, volume or policy is modified."""

import hashlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest

from state import IDENTITIES, ROOT

WRAPPERS = {name: ROOT / ("scripts/local-" + name + ".sh") for name in ("redis", "kafka")}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Fixture:
    dependencies = ("redis", "kafka")

    @classmethod
    def setUpClass(cls):
        cls.baseline = tempfile.TemporaryDirectory(prefix="rentflow-infra-baseline-")
        cls.project = "rentflow-infra-test-" + secrets.token_hex(6)
        cls.base_path = Path(cls.baseline.name) / "state"
        for dependency in cls.dependencies:
            result = subprocess.run([str(WRAPPERS[dependency]), "init"], capture_output=True, text=True,
                env={**os.environ, "INFRASTRUCTURE_STATE_DIR": str(cls.base_path), "COMPOSE_PROJECT_NAME": cls.project})
            if result.returncode:
                cls.baseline.cleanup()
                raise RuntimeError("Isolated baseline initialization failed: " + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.baseline.cleanup()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="rentflow-infra-test-")
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name) / "state"
        shutil.copytree(self.base_path, self.state)
        self.env = {**os.environ, "INFRASTRUCTURE_STATE_DIR": str(self.state), "COMPOSE_PROJECT_NAME": self.project}
        # Host file paths are deliberately absolute; rerender after relocating a fixture.
        for dependency in self.dependencies:
            self.command("init", dependency=dependency)

    def command(self, *args, dependency="redis", code=0, env=None):
        result = subprocess.run([str(WRAPPERS[dependency]), *args], env=env or self.env, capture_output=True, text=True)
        output = result.stdout + result.stderr
        passwords = [p.read_text().strip() for p in (self.state / "credentials").glob("*.password")
                     if not p.is_symlink()]
        self.assertTrue(all(value not in output for value in passwords if value) and "BEGIN PRIVATE KEY" not in output,
                        "Private material leaked into diagnostics")
        self.assertEqual(result.returncode, code, output)
        return output

    def sources(self):
        return {str(p.relative_to(self.state)): digest(p)
                for branch in ("credentials", "certificates") for p in (self.state / branch).rglob("*") if p.is_file()}


class SetupTests(Fixture, unittest.TestCase):
    def test_fresh_and_repeat_preserve_sources_and_permissions(self):
        passwords = [p.read_text().strip() for p in (self.state / "credentials").iterdir()]
        self.assertEqual(len(passwords), len(IDENTITIES))
        self.assertEqual(len(set(passwords)), len(IDENTITIES))
        before = self.sources()
        for dependency in self.dependencies:
            self.command("init", dependency=dependency)
            self.command("verify", dependency=dependency)
        self.assertEqual(before, self.sources())
        for path in self.state.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_interrupted_initialization_resumes_without_changing_existing_identity(self):
        missing = self.state / "credentials/kafka-monitor.password"
        missing.unlink()
        shutil.rmtree(self.state / "ide")
        before = self.sources()
        self.command("init")
        self.command("init", dependency="kafka")
        after = self.sources()
        self.assertTrue(missing.exists())
        self.assertTrue(all(after[key] == value for key, value in before.items()))
        self.command("verify")

    def test_incomplete_ca_is_rejected_without_replacement(self):
        key = self.state / "certificates/ca/key.pem"
        key.unlink()
        before = self.sources()
        self.command("init", dependency="kafka", code=1)
        self.assertEqual(before, self.sources())
        self.assertFalse(key.exists())

    def test_deleted_ca_and_identity_record_never_trigger_replacement(self):
        ca = self.state / "certificates/ca"
        shutil.rmtree(ca)
        before = self.sources()
        self.assertIn("CA is missing", self.command("init", dependency="kafka", code=1))
        self.command("verify", dependency="kafka", code=1)
        self.assertFalse(ca.exists())
        self.assertEqual(before, self.sources())
        (self.state / "certificates/ca.sha256").unlink()
        before = self.sources()
        self.assertIn("CA is missing", self.command("init", dependency="kafka", code=1))
        self.assertFalse(ca.exists())
        self.assertEqual(before, self.sources())

    def test_valid_but_replaced_ca_identity_is_rejected(self):
        another = Path(self.temporary.name) / "another"
        self.command("init", dependency="kafka", env={**self.env, "INFRASTRUCTURE_STATE_DIR": str(another)})
        for name in ("cert.pem", "key.pem"):
            shutil.copyfile(another / "certificates/ca" / name, self.state / "certificates/ca" / name)
        before = self.sources()
        self.assertIn("CA identity differs", self.command("init", dependency="kafka", code=1))
        self.command("verify", dependency="kafka", code=1)
        self.assertEqual(before, self.sources())

    def test_mismatched_ca_is_rejected_without_replacement(self):
        cert = self.state / "certificates/ca/cert.pem"
        server = self.state / "certificates/kafka"
        current = server / (server / "current").read_text().strip()
        cert.write_bytes((current / "cert.pem").read_bytes())
        before = self.sources()
        output = self.command("init", dependency="kafka", code=1)
        self.assertIn("mismatch", output)
        self.assertEqual(before, self.sources())

    def test_pending_ca_requires_explicit_recovery(self):
        pending = self.state / "certificates/.ca.pending"
        pending.mkdir(mode=0o700)
        before = self.sources()
        self.assertIn("Interrupted CA", self.command("init", dependency="kafka", code=1))
        self.assertEqual(before, self.sources())

    def test_insecure_permissions_empty_secret_and_symlinks_fail(self):
        password = self.state / "credentials/pricing-cache.password"
        password.chmod(0o644)
        self.command("init", code=1)
        password.chmod(0o600)
        original = password.read_bytes()
        password.write_text("")
        self.command("init", code=1)
        self.assertEqual(password.stat().st_size, 0)
        password.unlink()
        outside = Path(self.temporary.name) / "outside"
        outside.write_bytes(original)
        password.symlink_to(outside)
        before = digest(outside)
        self.command("init", code=1)
        self.assertEqual(before, digest(outside))
        self.assertTrue(password.is_symlink())

    def test_project_mismatch_refuses_to_retarget(self):
        before = self.sources()
        self.command("init", code=1, env={**self.env, "COMPOSE_PROJECT_NAME": self.project + "-other"})
        self.assertEqual(before, self.sources())

    def test_concurrent_setup_is_rejected(self):
        before = self.sources()
        with open(self.state / ".operation.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("Another infrastructure operation", self.command("init", code=1))
        self.assertEqual(before, self.sources())

    def test_state_alias_and_keycloak_overlap_are_rejected(self):
        alias = Path(self.temporary.name) / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        self.command("init", code=1, env={**self.env, "INFRASTRUCTURE_STATE_DIR": str(alias)})
        separate = Path(self.temporary.name) / "identity"
        self.command("init", code=1, env={**self.env, "INFRASTRUCTURE_STATE_DIR": str(separate),
                                         "SECURITY_STATE_DIR": str(separate)})
        self.assertFalse(separate.exists())

    def test_expiry_warns_then_fails_without_implicit_renewal(self):
        server = self.state / "certificates/kafka"
        current = server / (server / "current").read_text().strip()
        cert = current / "cert.pem"
        ca = self.state / "certificates/ca"
        request = current / "short-lived.csr"
        result = subprocess.run(["openssl", "req", "-new", "-key", str(current / "key.pem"),
            "-subj", "/CN=rentflow-kafka", "-out", str(request)], capture_output=True)
        self.assertEqual(result.returncode, 0, "Short-lived test CSR creation failed")
        extensions = current / "short-lived.cnf"
        extensions.write_text("basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
                              "subjectAltName=DNS:rentflow-kafka,DNS:localhost,IP:127.0.0.1\n")
        for days, code, diagnostic in (("1", 0, "expires within 30 days"), ("0", 1, "expired or invalid")):
            replacement = current / "short-lived.pem"
            result = subprocess.run(["openssl", "x509", "-req", "-in", str(request), "-CA", str(ca / "cert.pem"),
                "-CAkey", str(ca / "key.pem"), "-set_serial", "12345", "-days", days,
                "-extfile", str(extensions), "-out", str(replacement)], capture_output=True)
            self.assertEqual(result.returncode, 0, "Short-lived test certificate issuance failed")
            replacement.chmod(0o600)
            replacement.replace(cert)
            before = self.sources()
            self.assertIn(diagnostic, self.command("init", dependency="kafka", code=code))
            self.assertEqual(before, self.sources())

    def test_setup_commands_are_scoped_to_their_dependency(self):
        before = self.sources()
        self.command("policy", "plan", code=2)
        self.assertIn("Kafka policy is pending", self.command("start", dependency="kafka", code=1))
        self.command("policy", "apply", "kafka", dependency="kafka", code=1)
        self.command("policy", "apply", "redis", code=1)
        self.command("certificates", "issue", code=1)
        self.command("certificates", "issue", "redis", dependency="kafka", code=1)
        self.command("rotate-credential", "kafka-monitor", "--local-only", code=1)
        self.command("rotate-credential", "pricing-cache", "--local-only", dependency="kafka", code=1)
        self.command("recipients", "apply", "inventory", code=1)
        self.command("recipients", "apply", "pricing", dependency="kafka", code=1)
        self.assertEqual(before, self.sources())
        self.assertFalse((self.state / "certificates/redis").exists())

    def test_explicit_source_rotation_is_scoped_and_requires_local_only(self):
        before = self.sources()
        self.command("rotate-credential", "pricing-cache", code=1)
        self.assertEqual(before, self.sources())
        self.command("rotate-credential", "pricing-cache", "--local-only")
        after = self.sources()
        self.assertEqual([key for key in before if before[key] != after[key]], ["credentials/pricing-cache.password"])
        self.command("verify")

    def test_issue_preserves_and_renew_explicitly_replaces_only_leaf(self):
        before = self.sources()
        self.command("certificates", "issue", dependency="kafka")
        self.assertEqual(before, self.sources())
        self.command("certificates", "renew", dependency="kafka")
        after = self.sources()
        self.assertNotEqual(before["certificates/kafka/current"], after["certificates/kafka/current"])
        self.assertTrue(all(value == after[key] for key, value in before.items() if key != "certificates/kafka/current"))
        self.command("verify", dependency="kafka")

    def test_client_files_are_scoped_and_trust_checks_enabled(self):
        credentials = {identity: (self.state / "credentials" / (identity + ".password")).read_text().strip()
                       for identity in IDENTITIES}
        mapping = {"pricing": "pricing-cache", "inventory": "inventory-events", "reservation": "reservation-events"}
        for application, identity in mapping.items():
            directory = self.state / "ide" / application
            content = "".join(p.read_text() for p in directory.iterdir())
            self.assertTrue(credentials[identity] in content, "Application credential missing")
            self.assertTrue(all(value not in content for key, value in credentials.items() if key != identity),
                            "Another identity leaked into application configuration")
            self.assertNotIn("BEGIN PRIVATE KEY", content)
            self.assertFalse(any("oauth2" in p.name for p in directory.iterdir()))
            if application != "pricing":
                self.assertEqual((directory / "spring.kafka.properties.ssl.endpoint.identification.algorithm").read_text().strip(), "https")
                self.assertEqual((directory / "spring.kafka.properties.sasl.mechanism").read_text().strip(), "SCRAM-SHA-512")
                self.assertEqual((directory / "spring.kafka.properties.security.protocol").read_text().strip(), "SASL_SSL")

    def test_real_tls_trust_and_hostname_verification(self):
        server_path = self.state / "certificates/kafka"
        server_path = server_path / (server_path / "current").read_text().strip()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(server_path / "cert.pem", server_path / "key.pem")
        trusted = ssl.create_default_context(cafile=self.state / "certificates/ca/cert.pem")
        untrusted = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        failures = []

        def server():
            try:
                for _ in range(5):
                    connection, _ = listener.accept()
                    try:
                        with context.wrap_socket(connection, server_side=True) as secure:
                            secure.sendall(b"ok")
                    except ssl.SSLError:
                        connection.close()  # Expected negative trust/hostname handshakes.
            except Exception as error:
                failures.append(type(error).__name__)
            finally:
                listener.close()

        port = listener.getsockname()[1]
        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        for hostname in ("localhost", "rentflow-kafka", "127.0.0.1"):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
                with trusted.wrap_socket(connection, server_hostname=hostname) as secure:
                    self.assertEqual(secure.recv(2), b"ok")
        for client, hostname in ((trusted, "wrong.rentflow.test"), (untrusted, "localhost")):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    client.wrap_socket(connection, server_hostname=hostname)
        thread.join(timeout=6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])


@unittest.skipUnless(os.environ.get("INFRASTRUCTURE_CONTAINER_TESTS") == "1", "Enable isolated Docker delivery checks")
class ContainerTests(Fixture, unittest.TestCase):
    def test_container_delivery(self):
        before = self.sources()
        for dependency in self.dependencies:
            self.command("recipients", "apply", dependency=dependency)
            self.command("verify", "--containers", dependency=dependency)
        self.command("recipients", "apply", "inventory", dependency="kafka")
        self.command("verify", "--containers", dependency="kafka")
        self.assertEqual(before, self.sources())
        inventories = [json.loads(p.read_text()) for p in (self.state / "runtime").glob("*/delivery.json")]
        self.assertEqual(len(inventories), 7)
        self.assertTrue(all(mount["read_only"] for inventory in inventories for mount in inventory["mounts"]))
        self.assertTrue(all("/ca/key.pem" not in mount["source"] for inventory in inventories for mount in inventory["mounts"]))
        self.assertEqual(next(i for i in inventories if i["recipient"] == "kafka")["uid"], 1000)
        # Check the Redis service user that reads its ACL and health-check credential.
        result = subprocess.run(["docker", "run", "--rm", "--network", "none", "--read-only", "--entrypoint", "sh",
            "redis:8.10.2-alpine", "-ec", "id -u redis; id -g redis"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.split(), ["999", "1000"])


if __name__ == "__main__":
    unittest.main()
