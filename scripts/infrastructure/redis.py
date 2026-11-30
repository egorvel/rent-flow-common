"""Common-owned Redis policy, file provisioning and explicit server application."""

import hashlib
import json
from pathlib import Path

from redis_client import RedisClient
from state import IDENTITIES, ROOT, private_file, require, run, write

USERS = tuple(identity for identity, dependency in IDENTITIES.items() if dependency == "redis")


def policy():
    document = json.loads((ROOT / "security/redis/policy.json").read_text())
    require(set(document) == set(USERS), "Unexpected Redis policy identity set")
    return document


def acl(state):
    lines = ["user default reset off"]
    for identity, definition in policy().items():
        password_hash = hashlib.sha256(state.credential(identity).encode()).hexdigest()
        rules = ["user", identity, "reset", "on", "#" + password_hash]
        rules += ["~" + key for key in definition["keys"]]
        rules += ["+" + command for command in definition["commands"]]
        lines.append(" ".join(rules))
    return "\n".join(lines) + "\n"


def render(state):
    write(state.path / "redis/users.acl", acl(state))


def reserve(state):
    """Reserve before publishing runnable files, so an interrupted prepare cannot permit rotation."""
    path = state.path / "redis/provisioned.json"
    if path.exists():
        private_file(path)
        document = json.loads(path.read_text())
        for identity in USERS:
            state.credential(identity)  # Checks binding without changing or exposing the password.
    else:
        document = {"project": state.target["project"], "credentials": {
            identity: hashlib.sha256(state.credential(identity).encode()).hexdigest() for identity in USERS},
            "applied_policy": None}
        write(path, json.dumps(document, indent=2) + "\n")
    return document


def prepare(state):
    from delivery import deliver
    reserve(state)
    render(state)
    for recipient in ("redis", "redis-monitor", "pricing"):
        deliver(state, recipient)
    print("Redis ACL and recipient files prepared; source credentials preserved.")


def require_prepared(state):
    from delivery import recipient_files
    require(bool(state.redis_binding("redis-admin")), "Run local-dev.sh redis prepare before starting Redis")
    private_file(state.path / "redis/users.acl")
    require((state.path / "redis/users.acl").read_text() == acl(state),
            "Redis policy files differ; run redis prepare and explicitly apply policy")
    for recipient, required in (("redis", {"users.acl", "monitor.password"}),
                                ("redis-monitor", {"passwords.json"}),
                                ("pricing", {"spring.data.redis.username", "spring.data.redis.password"})):
        descriptor = state.path / "runtime" / recipient / "delivery.json"
        private_file(descriptor)
        delivery = json.loads(descriptor.read_text())
        require({Path(m["source"]).name for m in delivery["mounts"]} == required,
                "Incomplete Redis recipient files; run redis prepare")
        expected = {name: hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()
                    for name, value in recipient_files(state, recipient).items()}
        require(delivery["content_sha256"] == expected, "Redis recipient files are stale; prepare and explicitly apply policy")
        for mount in delivery["mounts"]:
            private_file(mount["source"], uid=delivery["uid"], mode=0o400)


def endpoint(state):
    return "127.0.0.1", int(state.config["services"]["rentflow-redis"]["ports"][0]["published"])


def connect(state, identity="redis-admin"):
    require(identity in USERS, "Unknown Redis identity")
    return RedisClient(*endpoint(state), identity, state.credential(identity))


def verify_loaded(state):
    require_prepared(state)
    with connect(state) as client:
        require(client.command("PING") == "PONG", "Redis administrative authentication failed")
        require(set(client.command("ACL", "USERS")) == {*USERS, "default"}, "Redis has unexpected users")
        default = client.command("ACL", "GETUSER", "default")
        default = dict(zip(default[::2], default[1::2]))
        require("off" in default["flags"] and "nopass" not in default["flags"], "Default Redis user is not disabled")
        for identity, definition in policy().items():
            fields = client.command("ACL", "GETUSER", identity)
            fields = dict(zip(fields[::2], fields[1::2]))
            require("on" in fields["flags"] and "nopass" not in fields["flags"] and
                    fields["passwords"] == [hashlib.sha256(state.credential(identity).encode()).hexdigest()] and
                    set(fields["commands"].split()) == {"-@all", *("+" + c for c in definition["commands"])} and
                    fields["keys"] == " ".join("~" + key for key in definition["keys"]) and
                    not fields["channels"] and not fields["selectors"], "Loaded Redis ACL differs from policy")
    print("Redis authentication and loaded ACL policy verified.")


def plan(state):
    binding = state.redis_binding("redis-admin")
    digest = hashlib.sha256(acl(state).encode()).hexdigest()
    changed = not binding or binding["applied_policy"] != digest
    print("Redis policy requires explicit apply." if changed else "Redis policy matches the last explicit application.")
    return changed


def apply(state):
    prepare(state)
    base = ["docker", "compose", "--project-directory", str(ROOT), "--file", str(ROOT / "compose.yaml")]
    # Recreate only Redis plus callers that were already running. Never start an entire app stack implicitly.
    active = run(base + ["--profile", "observability", "ps", "--status", "running", "--services"],
                 "Running Redis caller lookup").decode().split()
    run(base + ["up", "--detach", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "60", "rentflow-redis"],
        "Redis policy application")
    verify_loaded(state)
    for service in ("rentflow-redis-exporter", "pricing"):
        if service in active:
            run(base + ["--profile", "observability", "up", "--detach", "--no-deps", "--force-recreate",
                        "--wait", "--wait-timeout", "180", service], "Redis caller recreation")
    document = reserve(state)
    document["applied_policy"] = hashlib.sha256(acl(state).encode()).hexdigest()
    write(state.path / "redis/provisioned.json", json.dumps(document, indent=2) + "\n")
    print("Redis policy applied; default unauthenticated access is disabled. Kafka and TLS are unchanged.")
