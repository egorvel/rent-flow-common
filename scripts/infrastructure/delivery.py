"""Private recipient copies; server application/recreation is explicit and service repos are untouched."""

import json
import hashlib
from pathlib import Path
import subprocess

from certificates import Certificates
from state import IDENTITIES, private_dir, private_file, require, run, write

APPLICATIONS = {"pricing": "pricing-cache", "inventory": "inventory-events", "reservation": "reservation-events"}
RECIPIENTS = {
    **{name: "application" for name in APPLICATIONS},
    "redis": "rentflow-redis",
    "redis-monitor": "rentflow-redis-exporter", "kafka-monitor": "rentflow-kafka-exporter",
    "kafka": "rentflow-kafka",
}
DEPENDENCY_RECIPIENTS = {"redis": ("redis", "redis-monitor", "pricing"),
                        "kafka": ("inventory", "reservation", "kafka-monitor", "kafka")}


def jaas(state, identity):
    return ('org.apache.kafka.common.security.scram.ScramLoginModule required username="' + identity +
            '" password="' + state.credential(identity) + '";\n')


def kafka_properties(state, identity, ca_path):
    # A fragment, not a runnable client configuration: protocol/mechanism await increment 3.
    return {"sasl.jaas.config": jaas(state, identity), "ssl.truststore.type": "PEM\n",
            "ssl.truststore.location": str(ca_path) + "\n", "ssl.endpoint.identification.algorithm": "https\n"}


def application_files(state, application, ca_path):
    identity = APPLICATIONS[application]
    if application == "pricing":
        return {"spring.data.redis.username": identity + "\n",
                "spring.data.redis.password": state.credential(identity) + "\n"}
    return {"spring.kafka.properties." + key: value
            for key, value in kafka_properties(state, identity, ca_path).items()}


def host_files(state, dependency):
    ca_path = state.path / "certificates/ca/cert.pem"
    files = {}
    for application in APPLICATIONS:
        if IDENTITIES[APPLICATIONS[application]] != dependency:
            continue
        for filename, value in application_files(state, application, ca_path).items():
            files["ide/" + application + "/" + filename] = value
    for identity, owner in IDENTITIES.items():
        if dependency != "kafka" or owner != "kafka" or identity in ("kafka-broker", "kafka-controller"):
            continue
        properties = kafka_properties(state, identity, ca_path)
        content = "# Phase 0 fragment; security.protocol and sasl.mechanism are intentionally unset.\n"
        content += "".join(key + "=" + value for key, value in properties.items())
        files["cli/" + identity + ".properties.fragment"] = content
    return files


def prepare_host_files(state, dependency):
    if dependency == "kafka":
        for filename, content in host_files(state, dependency).items():
            write(state.path / filename, content)
        return
    # Redis maintenance uses the source credentials; its old JSON copies have no reader.
    cli = state.path / "cli"
    if cli.exists() or cli.is_symlink():
        private_dir(cli)
        for identity, owner in IDENTITIES.items():
            if owner == "redis":
                old = cli / (identity + ".json")
                if old.exists() or old.is_symlink():
                    private_file(old)
                    old.unlink()
    # Retire only generated Redis TLS properties from earlier setup versions.
    staged = state.path / "staged-tls"
    if staged.exists() or staged.is_symlink():
        private_dir(staged)
    for relative in ("ide/pricing", "staged-tls/pricing"):
        directory = state.path / relative
        if not directory.exists() and not directory.is_symlink():
            continue
        private_dir(directory)
        for name in ("spring.ssl.bundle.pem.infrastructure.truststore.certificate", "spring.data.redis.ssl.bundle"):
            old = directory / name
            if old.exists() or old.is_symlink():
                private_file(old)
                old.unlink()
        if relative == "staged-tls/pricing" and not any(directory.iterdir()):
            directory.rmdir()
    if staged.exists() and not any(staged.iterdir()):
        staged.rmdir()
    for filename, content in host_files(state, dependency).items():
        write(state.path / filename, content)


def recipient_files(state, name):
    require(name in RECIPIENTS, "Unknown recipient")
    certificates = Certificates(state)
    if name == "redis":
        from redis import acl
        return {"users.acl": acl(state), "monitor.password": state.credential("redis-monitor") + "\n"}
    if name == "redis-monitor":
        return {"passwords.json": json.dumps({"redis://redis-monitor@rentflow-redis:6379":
                                              state.credential("redis-monitor")}) + "\n"}
    if name == "pricing":
        return application_files(state, name, "/run/infrastructure/ca.crt")
    files = {"ca.crt": (certificates.ca / "cert.pem").read_bytes()}
    if name in APPLICATIONS:
        files.update(application_files(state, name, "/run/infrastructure/ca.crt"))
    elif name == "kafka":
        current = certificates.current("kafka")
        files.update({"server.crt": (current / "cert.pem").read_bytes(),
                      "server.key": (current / "key.pem").read_bytes()})
        for role in ("broker", "controller"):
            files[role + "-username"] = "kafka-" + role + "\n"
            files[role + "-password"] = state.credential("kafka-" + role) + "\n"
    else:
        files.update({"username": name + "\n", "password": state.credential(name) + "\n"})
    return files


def image(state, service):
    return state.config["services"][service]["image"]


def reader_image(state):
    return image(state, "rentflow-redis")


def runtime_user(state, name):
    service = RECIPIENTS[name]
    if service == "application":
        return 10001, 10001
    service_image = image(state, service)
    if name == "redis":
        output = run(["docker", "run", "--rm", "--network", "none", "--read-only", "--entrypoint", "sh",
                      service_image, "-ec", "id -u redis; id -g redis"], "Redis server user probe")
        values = output.decode().split()
        require(len(values) == 2 and all(value.isdigit() for value in values), "Could not resolve Redis runtime user")
        return tuple(map(int, values))
    configured = run(["docker", "image", "inspect", "--format", "{{json .Config.User}}", service_image],
                     "Runtime image inspection")
    configured = json.loads(configured)
    if configured and all(part.isdigit() for part in configured.split(":")):
        parts = configured.split(":")
        # Numeric user without a group can have a primary group resolved from /etc/passwd.
        if len(parts) == 2:
            return tuple(map(int, parts))
    output = run(["docker", "run", "--rm", "--network", "none", "--read-only", "--entrypoint", "sh",
                  service_image, "-ec", "id -u; id -g"], "Runtime user probe")
    values = output.decode().split()
    require(len(values) == 2 and all(value.isdigit() for value in values), "Could not resolve runtime user")
    return tuple(map(int, values))


def deliver(state, dependency, selected=None):
    names = [selected] if selected else DEPENDENCY_RECIPIENTS[dependency]
    require(all(name in DEPENDENCY_RECIPIENTS[dependency] for name in names),
            "Recipient does not belong to " + dependency)
    if set(names) & {"pricing", "redis", "redis-monitor"}:
        from redis import reserve, render
        reserve(state)
        render(state)
    # Resolve every identity before changing recipient files. No dependency is started.
    users = {name: runtime_user(state, name) for name in names}
    for name in names:
        uid, gid = users[name]
        files = recipient_files(state, name)
        directory = state.path / "runtime" / name
        private_dir(directory)
        # Retire the old generated Pricing TLS and generic monitor files, without touching unrelated files.
        retired = {"pricing": {"ca.crt", "spring.ssl.bundle.pem.infrastructure.truststore.certificate",
                               "spring.data.redis.ssl.bundle"}, "redis-monitor": {"ca.crt", "username", "password"}}
        for filename in retired.get(name, set()):
            old = directory / filename
            if old.exists() or old.is_symlink():
                private_file(old, uid=uid, mode=0o400)
                old.unlink()
        require(set(p.name for p in directory.iterdir()) <= set(files) | {"delivery.json"},
                "Unexpected recipient file; inspect the private runtime directory")
        mounts = []
        for filename, value in files.items():
            source = directory / filename
            write(source, value)
            # Mount only the selected copy; original secrets and CA private key remain outside.
            run(["docker", "run", "--rm", "--network", "none", "--read-only", "--user", "0:0",
                 "--mount", "type=bind,src=" + str(source) + ",dst=/recipient",
                 "--entrypoint", "sh", reader_image(state), "-ec",
                 f"chown {uid}:{gid} /recipient; chmod 0400 /recipient"], "Recipient ownership setup")
            private_file(source, uid=uid, mode=0o400)
            if name == "redis":
                target = "/run/secrets/" + ("redis_users_acl" if filename == "users.acl" else "redis_monitor_password")
            elif name == "redis-monitor":
                target = "/run/secrets/redis_monitor_password_file"
            elif filename in ("ca.crt", "server.crt", "server.key", "broker-username", "broker-password",
                              "controller-username", "controller-password", "username", "password"):
                target = "/run/infrastructure/" + filename
            else:
                target = "/run/secrets/" + filename
            mounts.append({"type": "bind", "source": str(source), "target": target, "read_only": True})
        # Passive inventory; never automatically combined with compose.yaml.
        write(directory / "delivery.json", json.dumps({"recipient": name, "uid": uid, "gid": gid,
              "image": reader_image(state) if name in APPLICATIONS else image(state, RECIPIENTS[name]),
              "mounts": mounts, "enforcement": False, "content_sha256": {
                  filename: hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()
                  for filename, value in files.items()}}, indent=2) + "\n")
        print("Prepared recipient: " + name)


def verify_containers(state, dependency):
    for name in DEPENDENCY_RECIPIENTS[dependency]:
        directory = state.path / "runtime" / name
        descriptor = directory / "delivery.json"
        require(descriptor.exists(), "Run recipients apply before container verification")
        private_file(descriptor)
        delivery = json.loads(descriptor.read_text())
        uid, gid = runtime_user(state, name)
        require(delivery["uid"] == uid and delivery["gid"] == gid and delivery["enforcement"] is False,
                "Recipient runtime identity changed; rerun recipients apply")
        files = recipient_files(state, name)
        require({Path(m["source"]).name for m in delivery["mounts"]} == set(files), "Recipient mount set differs")
        args = ["docker", "run", "--rm", "--interactive", "--network", "none", "--read-only", "--user", f"{uid}:{gid}"]
        paths = []
        for mount in delivery["mounts"]:
            path = Path(mount["source"])
            require(path == directory / path.name and mount["read_only"] is True, "Unexpected recipient mount")
            private_file(path, uid=uid, mode=0o400)
            args += ["--mount", "type=bind,src=" + str(path) + ",dst=" + mount["target"] + ",readonly"]
            paths.append(mount["target"])
        # The owner could chmod a writable mount despite mode 0400. Both chmod and writes
        # must fail, proving mount protection independently of the source file's mode.
        script = ('for f do cat "$f" >/dev/null; '
                  'if chmod u+w "$f" 2>/dev/null; then exit 1; fi; '
                  'if (echo forbidden >>"$f") 2>/dev/null; then exit 1; fi; done')
        run(args + ["--entrypoint", "sh", reader_image(state), "-ec", script, "reader", *paths],
            "Recipient read-only container check")
        # Verify bytes against the source without requiring the host to read UID-owned copies.
        for mount in delivery["mounts"]:
            expected = files[Path(mount["source"]).name]
            expected = expected.encode() if isinstance(expected, str) else expected
            check = args + ["--entrypoint", "sh", reader_image(state), "-ec", 'cmp -s - "$1"',
                            "compare", mount["target"]]
            run(check, "Recipient content check", input=expected)
        if name in APPLICATIONS:
            denied = ["docker", "run", "--rm", "--network", "none", "--read-only", "--user", "10002:10002",
                      "--mount", "type=bind,src=" + delivery["mounts"][0]["source"] + ",dst=/denied,readonly",
                      "--entrypoint", "sh", reader_image(state), "-ec", "cat /denied >/dev/null"]
            result = subprocess.run(denied, capture_output=True)
            require(result.returncode == 1, "Unrelated container UID must not read the recipient file")
        print("Verified recipient container: " + name)
