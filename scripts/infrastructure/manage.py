#!/usr/bin/env python3
"""Private infrastructure setup and explicit Redis policy application; no sibling-repository writes."""

import os
import json
import sys

from certificates import Certificates
from delivery import DEPENDENCY_RECIPIENTS, deliver, host_files, prepare_host_files, verify_containers
from state import IDENTITIES, SetupError, State, private_dir, private_file, require
import redis
import kafka


def verify(state, dependency):
    state.check_target()
    credentials = [state.credential(identity) for identity, owner in IDENTITIES.items() if owner == dependency]
    require(len(set(credentials)) == len(credentials), "Infrastructure identities must have independent credentials")
    if dependency == "kafka":
        certificates = Certificates(state)
        require(not (certificates.root / ".ca.pending").exists(), "Interrupted CA setup requires explicit recovery")
        certificates.validate_ca()
        certificates.current("kafka")
    expected = host_files(state, dependency)
    directories = {filename.rsplit("/", 1)[0] for filename in expected}
    for directory_name in directories:
        directory = state.path / directory_name
        private_dir(directory)
        require({p.name for p in directory.iterdir()} ==
                {filename.rsplit("/", 1)[1] for filename in expected if filename.rsplit("/", 1)[0] == directory_name},
                "Unexpected staged client file set")
    for filename, value in expected.items():
        private_file(state.path / filename)
        require((state.path / filename).read_text() == value, "Staged client files differ; run local-" + dependency + ".sh init")
    if dependency == "redis":
        private_file(state.path / "redis/users.acl")
        require((state.path / "redis/users.acl").read_text() == redis.acl(state),
                "Rendered Redis policy differs; run local-redis.sh init")
    else:
        certificates.check_expiry()
    print("Private " + dependency + " state verified.")


def main(args):
    require(bool(args) and args[0] in ("redis", "kafka"), "Select a dependency through local-redis.sh or local-kafka.sh")
    dependency, args = args[0], args[1:]
    valid = (args in (["init"], ["verify"], ["verify", "--containers"], ["recipients", "apply"]) or
             (len(args) == 3 and args[:2] == ["recipients", "apply"]) or
             (len(args) == 3 and args[0] == "rotate-credential" and args[2] == "--local-only") or
             (dependency == "kafka" and args in (["certificates", "issue"], ["certificates", "renew"],
                                                ["policy", "plan"], ["policy", "apply"],
                                                ["fixture", "down"], ["fixture", "logs"],
                                                ["fixture", "topics"])) or
             (dependency == "redis" and (args in (["prepare"], ["check"], ["policy", "plan"],
                                                   ["policy", "apply"], ["policy", "verify"]) or
                                         (len(args) >= 3 and args[0] == "cli"))))
    require(valid, "Unknown " + dependency + " operation; use local-" + dependency + ".sh help")
    # Reject another dependency's identity/recipient before touching private state.
    if args[0] == "rotate-credential":
        require(IDENTITIES.get(args[1]) == dependency, "Credential does not belong to " + dependency)
    if args[:2] == ["recipients", "apply"] and len(args) == 3:
        require(args[2] in DEPENDENCY_RECIPIENTS[dependency], "Recipient does not belong to " + dependency)
    os.umask(0o077)
    state = State()
    try:
        if args == ["init"]:
            settings = state.path / "settings.json"
            if settings.exists() or settings.is_symlink():
                state.check_target()
            else:
                state.save_json("settings.json", state.target)
            if dependency == "kafka":
                certificates = Certificates(state)
                certificates.init_ca()
            state.init_credentials(dependency)
            if dependency == "kafka":
                certificates.issue("kafka")
            prepare_host_files(state, dependency)
            if dependency == "redis":
                redis.render(state)
            verify(state, dependency)
            print("Initialized " + dependency + " private state; existing credentials preserved.")
            return
        state.check_target()
        if dependency == "kafka" and args[0] in ("policy", "fixture"):
            fixture = kafka.Fixture(state)
            if args == ["policy", "apply"]:
                verify(state, dependency)
                fixture.apply()
            elif args == ["policy", "plan"]:
                if fixture.plan():
                    sys.exit(2)
            elif args == ["fixture", "down"]:
                fixture.compose("down", "--remove-orphans")
            elif args == ["fixture", "logs"]:
                sys.stdout.buffer.write(fixture.compose("logs", "--tail", "100", "rentflow-kafka", "rentflow-kafka-exporter"))
            else:
                sys.stdout.buffer.write(fixture.tool("topics", "--list").stdout)
        elif args[0] == "policy":
            if args[1] == "verify":
                redis.verify_loaded(state)
            else:
                verify(state, dependency)
                if args[1] == "apply":
                    redis.apply(state)
                elif redis.plan(state):
                    sys.exit(2)
        elif args == ["prepare"]:
            verify(state, dependency)
            redis.prepare(state)
        elif args == ["check"]:
            redis.require_prepared(state)
            require(not redis.plan(state), "Redis policy has pending changes; run local-redis.sh policy apply")
        elif args[0] == "cli":
            require(args[1] in redis.USERS and args[2].upper() != "AUTH",
                    "Usage: local-redis.sh cli IDENTITY COMMAND [arguments]; credentials are read from files")
            with redis.connect(state, args[1]) as client:
                result = client.command(*args[2:])
            print(json.dumps(result) if isinstance(result, list) else "" if result is None else result)
        elif args[0] == "rotate-credential":
            verify(state, dependency)
            state.rotate(args[1])
            prepare_host_files(state, dependency)
            if dependency == "redis":
                redis.render(state)
            print("Rotated unprovisioned local source credential; refresh its recipient delivery explicitly.")
            print("This operation does not rotate any server identity or revoke authenticated connections.")
        elif args[0] == "certificates":
            Certificates(state).issue("kafka", renew=args[1] == "renew")
            print("Kafka development certificate prepared; run local-kafka.sh recipients apply kafka to refresh delivery.")
        elif args[0] == "recipients":
            verify(state, dependency)
            deliver(state, dependency, args[2] if len(args) == 3 else None)
        else:
            verify(state, dependency)
            if args == ["verify", "--containers"]:
                verify_containers(state, dependency)
    finally:
        state.close()


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (SetupError, OSError, ValueError, KeyError, TypeError) as error:
        print("ERROR: " + (str(error) if isinstance(error, SetupError) else
                           "Infrastructure operation failed (" + type(error).__name__ + "); private details suppressed"),
              file=sys.stderr)
        sys.exit(1)
