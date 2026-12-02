"""Private, locked local state. Diagnostics never include external command output."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
IDENTITIES = {
    "pricing-cache": "redis", "redis-monitor": "redis", "redis-admin": "redis",
    "inventory-events": "kafka", "reservation-events": "kafka",
    "kafka-monitor": "kafka", "kafka-provisioner": "kafka",
    "kafka-broker": "kafka", "kafka-controller": "kafka",
}


class SetupError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise SetupError(message)


def run(args, label, *, input=None):
    result = subprocess.run(args, input=input, capture_output=True)
    require(result.returncode == 0, label + " failed; external output suppressed")
    return result.stdout


def private_dir(path):
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        if not path.parent.exists():
            private_dir(path.parent)
        path.mkdir(mode=0o700)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and not path.is_symlink(), "Private directory must not be a symlink")
    require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
            "Private directory must be owned by this user with mode 0700")


def private_file(path, *, uid=None, mode=0o600):
    info = Path(path).lstat()
    require(stat.S_ISREG(info.st_mode), "Private file must be a regular file, not a symlink")
    require(info.st_uid == (os.getuid() if uid is None else uid) and stat.S_IMODE(info.st_mode) == mode,
            "Private file has unexpected ownership or permissions")


def write(path, value):
    """Atomically replace a private file, never following an existing symlink."""
    path = Path(path)
    private_dir(path.parent)
    if path.exists() or path.is_symlink():
        require(stat.S_ISREG(path.lstat().st_mode), "Refusing to replace a non-regular private file")
    data = value.encode() if isinstance(value, str) else value
    descriptor, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class State:
    def __init__(self):
        # Compose rendering needs no daemon. Capture it: other stack configuration may contain secrets.
        self.config = json.loads(run(["docker", "compose", "--project-directory", str(ROOT),
            "--file", str(ROOT / "compose.yaml"), "--profile", "observability", "config", "--format", "json"],
            "Compose configuration"))
        self.path = Path(self.config["secrets"]["redis_users_acl"]["file"]).parents[2]
        if not self.path.is_absolute():
            self.path = ROOT / self.path
        # Resolve ancestors only after rejecting aliases through symlinks.
        require(not any(p.is_symlink() for p in [self.path, *self.path.parents]),
                "Infrastructure state path must not contain symlinks")
        self.path = self.path.resolve()
        require(not any(character in str(self.path) for character in "\n\r,\\"),
                "Infrastructure state path cannot contain newlines, commas or backslashes")
        require(not self.path.is_relative_to(ROOT) or self.path.is_relative_to(ROOT / ".secrets"),
                "State inside Common must be under ignored .secrets/")
        identity = Path(self.config["secrets"]["keycloak_db_password"]["file"]).parent.resolve()
        require(not self.path.is_relative_to(identity) and not identity.is_relative_to(self.path),
                "Infrastructure and Keycloak state directories must be separate")
        self.target = {"version": 1, "project": self.config["name"], "enforcement": False}
        private_dir(self.path)
        lock_path = self.path / ".operation.lock"
        if lock_path.exists() or lock_path.is_symlink():
            private_file(lock_path)
        self.lock = open(lock_path, "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise SetupError("Another infrastructure operation is running") from None

    def close(self):
        self.lock.close()

    def save_json(self, name, value):
        write(self.path / name, json.dumps(value, indent=2) + "\n")

    def check_target(self):
        path = self.path / "settings.json"
        require(path.exists(), "Run local-redis.sh init or local-kafka.sh init first")
        private_file(path)
        require(json.loads(path.read_text()) == self.target,
                "State target differs; use a separate infrastructure state directory/project")

    def credential(self, identity):
        require(identity in IDENTITIES, "Unknown infrastructure identity")
        path = self.path / "credentials" / (identity + ".password")
        private_dir(path.parent)
        private_file(path)
        value = path.read_text().strip()
        require(bool(re.fullmatch(r"[A-Za-z0-9_-]{64}", value)), "Invalid stored credential; restore it explicitly")
        binding = self.credential_binding(identity)
        if binding:
            require(hashlib.sha256(value.encode()).hexdigest() == binding["credentials"][identity],
                    "Reserved credential changed; restore the original source file")
        return value

    def credential_binding(self, identity):
        if identity in ("inventory-events", "reservation-events", "kafka-monitor", "kafka-provisioner"):
            path = self.path / "kafka/provisioned.json"
            if not path.exists() and not path.is_symlink():
                require(not (self.path / "kafka/fixture/broker/bootstrap.properties").exists(),
                        "Kafka provisioning record is missing; restore it explicitly")
                return None
            private_file(path)
            binding = json.loads(path.read_text())
            require(binding["project"] == self.target["project"], "Kafka credential binding belongs to another project")
            return binding
        return self.redis_binding(identity)

    def redis_binding(self, identity):
        if IDENTITIES.get(identity) != "redis":
            return None
        path = self.path / "redis/provisioned.json"
        if not path.exists() and not path.is_symlink():
            require(not (self.path / "runtime/redis/users.acl").exists(),
                    "Redis provisioning record is missing; restore it before changing credentials")
            return None
        private_file(path)
        value = json.loads(path.read_text())
        require(value["project"] == self.target["project"], "Redis credential binding belongs to another project")
        return value

    def init_credentials(self, dependency):
        private_dir(self.path / "credentials")
        for identity, owner in IDENTITIES.items():
            if owner != dependency:
                continue
            path = self.path / "credentials" / (identity + ".password")
            if not path.exists() and not path.is_symlink():
                require(not self.credential_binding(identity), "Reserved credential is missing; restore it explicitly")
                write(path, secrets.token_urlsafe(48) + "\n")
            self.credential(identity)

    def rotate(self, identity):
        self.credential(identity)
        require(not self.credential_binding(identity),
                "Local-only rotation is blocked for provisioned users; coordinated rotation is a later increment")
        write(self.path / "credentials" / (identity + ".password"), secrets.token_urlsafe(48) + "\n")
