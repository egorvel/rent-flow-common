"""Focused Redis ACL acceptance with disposable credentials, servers and exporter."""

import json
import os
import re
import socket
import subprocess
import time
import unittest
from unittest.mock import patch
import urllib.request

from redis import reserve
from redis_client import RedisClient, RedisError
from state import ROOT, State, write
from test_setup import Fixture


class RedisStateTests(Fixture, unittest.TestCase):
    dependencies = ("redis",)

    def test_redis_setup_is_independent_of_kafka_state(self):
        self.assertFalse((self.state / "certificates").exists())
        self.assertEqual({p.stem for p in (self.state / "credentials").glob("*.password")},
                         {"pricing-cache", "redis-monitor", "redis-admin"})
        self.assertFalse((self.state / "ide/inventory").exists())
        # Invalid Kafka state must not prevent Redis initialization or verification.
        write(self.state / "certificates/ca/cert.pem", "invalid unrelated Kafka certificate\n")
        before = self.sources()
        self.command("init")
        self.command("verify")
        self.assertEqual(before, self.sources())

    def test_kafka_can_initialize_first_without_redis_and_preserves_its_state(self):
        path = self.state.parent / "kafka-first"
        env = {**self.env, "INFRASTRUCTURE_STATE_DIR": str(path)}
        self.command("init", dependency="kafka", env=env)
        self.assertFalse((path / "redis").exists())
        self.assertFalse((path / "ide/pricing").exists())
        self.assertFalse((path / "credentials/pricing-cache.password").exists())
        before = {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}
        self.command("init", env=env)
        self.command("verify", dependency="kafka", env=env)
        self.assertTrue(all((path / name).read_bytes() == value for name, value in before.items()))

    def test_reservation_blocks_rotation_and_missing_source_recreation(self):
        with patch.dict(os.environ, self.env):
            state = State()
            try:
                reserve(state)
            finally:
                state.close()
        before = self.sources()
        self.command("rotate-credential", "pricing-cache", "--local-only", code=1)
        self.assertEqual(before, self.sources())
        password = self.state / "credentials/pricing-cache.password"
        saved = password.read_bytes()
        password.unlink()
        self.command("init", code=1)
        self.assertFalse(password.exists())
        password.write_bytes(saved)
        password.chmod(0o600)
        self.command("init")
        self.command("init", dependency="kafka")
        self.command("rotate-credential", "kafka-monitor", "--local-only", dependency="kafka")

    def test_redis_files_contain_only_authentication_configuration(self):
        self.assertEqual({p.name for p in (self.state / "ide/pricing").iterdir()},
                         {"spring.data.redis.username", "spring.data.redis.password"})
        self.assertFalse((self.state / "staged-tls").exists())
        for identity in ("pricing-cache", "redis-monitor", "redis-admin"):
            self.assertFalse((self.state / "cli" / (identity + ".json")).exists())
        text = (self.state / "redis/users.acl").read_text()
        self.assertTrue(all(p.read_text().strip() not in text for p in (self.state / "credentials").glob("*.password")),
                        "ACL file contains a plaintext credential")

    def test_init_retires_obsolete_generated_files_and_preserves_unrelated_state(self):
        obsolete_cli = [self.state / "cli" / (identity + ".json")
                        for identity in ("pricing-cache", "redis-monitor", "redis-admin")]
        for path in obsolete_cli:
            write(path, json.dumps({"username": path.stem, "password": "obsolete private copy"}) + "\n")
        names = ("spring.ssl.bundle.pem.infrastructure.truststore.certificate", "spring.data.redis.ssl.bundle")
        for relative in ("ide/pricing", "staged-tls/pricing"):
            for name in names:
                write(self.state / relative / name, "obsolete generated TLS property\n")
        note = self.state / "staged-tls/pricing/operator-note"
        write(note, "preserve this file\n")
        before = self.sources()
        for _ in range(2):
            self.command("init")
            self.command("verify")
            self.assertEqual(before, self.sources())
            self.assertEqual(note.read_text(), "preserve this file\n")
            self.assertTrue(all(not path.exists() for path in obsolete_cli))
            for relative in ("ide/pricing", "staged-tls/pricing"):
                self.assertTrue(all(not (self.state / relative / name).exists() for name in names))
        note.unlink()
        self.command("init")
        self.assertFalse((self.state / "staged-tls").exists())


@unittest.skipUnless(os.environ.get("INFRASTRUCTURE_CONTAINER_TESTS") == "1", "Enable real Redis acceptance")
class RedisAcceptanceTests(Fixture, unittest.TestCase):
    dependencies = ("redis",)

    def test_real_users_permissions_exporter_and_reapplication(self):
        def unused_port():
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                return listener.getsockname()[1]

        self.env["REDIS_PORT"] = str(unused_port())
        metrics_port = unused_port()
        override = self.state / "redis-test.compose.json"
        override.write_text(json.dumps({"services": {"rentflow-redis-exporter": {
            "ports": [f"127.0.0.1:{metrics_port}:9121"]}}}))
        override.chmod(0o600)
        base = ["docker", "compose", "--project-directory", str(ROOT), "--file", str(ROOT / "compose.yaml"),
                "--file", str(override), "--profile", "observability"]

        def compose(*arguments, check=True):
            result = subprocess.run(base + list(arguments), env=self.env, capture_output=True, text=True)
            if check:
                self.assertEqual(result.returncode, 0, "Isolated Redis Compose operation failed: " + arguments[0])
            return result

        self.addCleanup(lambda: compose("down", "--volumes", "--remove-orphans", check=False))
        before = self.sources()
        self.command("policy", "apply")
        self.command("policy", "plan")
        self.command("policy", "verify")
        compose("up", "--detach", "--no-deps", "rentflow-redis-exporter")
        host, port = "127.0.0.1", int(self.env["REDIS_PORT"])
        passwords = {name: (self.state / "credentials" / (name + ".password")).read_text().strip()
                     for name in ("pricing-cache", "redis-monitor", "redis-admin")}

        def denied(client, *arguments, code="NOPERM"):
            with self.assertRaises(RedisError) as failure:
                client.command(*arguments)
            self.assertEqual(failure.exception.code, code)

        with RedisClient(host, port) as anonymous:
            denied(anonymous, "PING", code="NOAUTH")
        for identity in ("pricing-cache", "default"):
            with self.assertRaises(RedisError) as failure:
                RedisClient(host, port, identity, "deliberately-invalid")
            self.assertEqual(failure.exception.code, "WRONGPASS")
        with RedisClient(host, port, "redis-admin", passwords["redis-admin"]) as admin:
            admin.command("SET", "unrelated:test", "private-other-value")
            with RedisClient(host, port, "pricing-cache", passwords["pricing-cache"]) as pricing:
                self.assertEqual(pricing.command("PING"), "PONG")
                pricing.command("HELLO", "2")
                pricing.command("CLIENT", "SETINFO", "LIB-NAME", "acl-acceptance")
                pricing.command("SELECT", "0")
                self.assertEqual(pricing.command("SET", "rentflow:pricing:test:a", "one", "PX", "10000"), "OK")
                self.assertEqual(pricing.command("GET", "rentflow:pricing:test:a"), "one")
                self.assertEqual(pricing.command("MGET", "rentflow:pricing:test:a", "rentflow:pricing:test:missing"),
                                 ["one", None])
                self.assertGreater(admin.command("PTTL", "rentflow:pricing:test:a"), 0)
                for arguments in (("GET", "unrelated:test"), ("SET", "unrelated:test", "forbidden"),
                                  ("DEL", "unrelated:test"), ("MGET", "rentflow:pricing:test:a", "unrelated:test"),
                                  ("FLUSHALL",), ("FLUSHDB",), ("CONFIG", "SET", "maxmemory", "0"),
                                  ("ACL", "SETUSER", "intruder", "on", "nopass"), ("KEYS", "*"),
                                  ("SCAN", "0"), ("EVAL", "return 1", "0")):
                    denied(pricing, *arguments)
                self.assertEqual(pricing.command("DEL", "rentflow:pricing:test:a"), 1)
            with RedisClient(host, port, "redis-monitor", passwords["redis-monitor"]) as monitor:
                self.assertEqual(monitor.command("PING"), "PONG")
                for arguments in (("SET", "rentflow:pricing:test:a", "forbidden"), ("GET", "unrelated:test"),
                                  ("CONFIG", "SET", "maxmemory", "0"), ("FLUSHALL",)):
                    denied(monitor, *arguments)
            admin.command("ACL", "LOG", "RESET")
            deadline = time.monotonic() + 30
            body = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{metrics_port}/metrics", timeout=5) as response:
                        body = response.read().decode()
                    if re.search(r"^redis_up 1$", body, re.MULTILINE):
                        break
                except OSError:
                    pass
                time.sleep(1)
            self.assertTrue(bool(re.search(r"^redis_up 1$", body, re.MULTILINE)), "Exporter did not authenticate")
            self.assertTrue(bool(re.search(r"^redis_exporter_last_scrape_error(?:\{[^}]*\})? 0$", body, re.MULTILINE)),
                            "Exporter scrape reported an error")
            self.assertEqual(len(admin.command("ACL", "LOG")), 0, "Exporter attempted commands outside its policy")
        self.command("rotate-credential", "redis-monitor", "--local-only", code=1)
        compose("stop", "rentflow-redis-exporter")
        self.command("policy", "apply")
        self.command("policy", "verify")
        self.assertEqual(before, self.sources())
        with RedisClient(host, port) as anonymous:
            denied(anonymous, "PING", code="NOAUTH")


if __name__ == "__main__":
    unittest.main()
