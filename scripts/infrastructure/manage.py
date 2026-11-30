#!/usr/bin/env python3
"""Private infrastructure setup and explicit Redis policy application; no sibling-repository writes."""

import os
import json
import sys

from certificates import Certificates
from delivery import APPLICATIONS, deliver, host_files, prepare_host_files, verify_containers
from state import IDENTITIES, SetupError, State, private_dir, private_file, require
import redis


def verify(state):
    state.check_target()
    credentials = [state.credential(identity) for identity in IDENTITIES]
    require(len(set(credentials)) == len(credentials), "Infrastructure identities must have independent credentials")
    certificates = Certificates(state)
    require(not (certificates.root / ".ca.pending").exists(), "Interrupted CA setup requires explicit recovery")
    certificates.validate_ca()
    certificates.current("kafka")
    expected = host_files(state)
    for directory_name in ["cli", "staged-tls/pricing", *("ide/" + name for name in APPLICATIONS)]:
        directory = state.path / directory_name
        private_dir(directory)
        require({p.name for p in directory.iterdir()} ==
                {filename.rsplit("/", 1)[1] for filename in expected if filename.rsplit("/", 1)[0] == directory_name},
                "Unexpected staged client file set")
    for filename, value in expected.items():
        private_file(state.path / filename)
        require((state.path / filename).read_text() == value, "Staged client files differ; run init to refresh them")
    private_file(state.path / "redis/users.acl")
    require((state.path / "redis/users.acl").read_text() == redis.acl(state), "Rendered Redis policy differs; run init")
    certificates.check_expiry()
    print("Private infrastructure state verified; Kafka and TLS activation remain deferred.")


def main(args):
    valid = (args == ["init"] or args in (["verify"], ["verify", "--containers"],
             ["policy", "plan"], ["policy", "apply"], ["recipients", "apply"]) or
             (len(args) == 3 and args[:2] in (["policy", "plan"], ["policy", "apply"])) or
             (len(args) >= 2 and args[0] == "redis") or
             (len(args) == 3 and args[:2] == ["recipients", "apply"]) or
             (len(args) == 3 and args[0] == "certificates" and args[1] in ("issue", "renew")) or
             (len(args) == 3 and args[0] == "rotate-credential" and args[2] == "--local-only"))
    require(valid, "Unknown infrastructure operation; use local-dev.sh help")
    os.umask(0o077)
    state = State()
    try:
        certificates = Certificates(state)
        if args == ["init"]:
            settings = state.path / "settings.json"
            if settings.exists() or settings.is_symlink():
                state.check_target()
            else:
                state.save_json("settings.json", state.target)
            certificates.init_ca()
            state.init_credentials()
            certificates.issue("kafka")
            prepare_host_files(state)
            redis.render(state)
            verify(state)
            print("Initialized private state; existing credentials and CA preserved. Run redis prepare before Compose startup.")
            return
        state.check_target()
        if args[0] == "policy":
            require(len(args) == 2 or args[2] == "redis", "Only Redis policy is available; Kafka is a later increment")
            verify(state)
            if args[1] == "apply":
                redis.apply(state)
            elif redis.plan(state):
                sys.exit(2)
        elif args[0] == "redis":
            if args == ["redis", "prepare"]:
                verify(state)
                redis.prepare(state)
            elif args == ["redis", "status"]:
                redis.require_prepared(state)
                require(not redis.plan(state), "Redis policy has pending changes; run policy apply redis")
                print("Redis files prepared; normal Compose startup requires authentication.")
            elif args == ["redis", "verify"]:
                redis.verify_loaded(state)
            else:
                require(len(args) >= 3 and args[1] in redis.USERS and args[2].upper() != "AUTH",
                        "Usage: local-dev.sh redis IDENTITY COMMAND [arguments]; credentials are read from files")
                with redis.connect(state, args[1]) as client:
                    result = client.command(*args[2:])
                print(json.dumps(result) if isinstance(result, list) else "" if result is None else result)
        elif args[0] == "rotate-credential":
            verify(state)
            state.rotate(args[1])
            prepare_host_files(state)
            redis.render(state)
            print("Rotated unprovisioned local source credential; rerun recipients apply to refresh its delivery.")
            print("This Phase 0 operation does not rotate any server identity or revoke authenticated connections.")
        elif args[0] == "certificates":
            certificates.issue(args[2], renew=args[1] == "renew")
            print("Kafka development certificate prepared; rerun recipients apply kafka to refresh delivery.")
        elif args[0] == "recipients":
            verify(state)
            deliver(state, args[2] if len(args) == 3 else None)
        else:
            verify(state)
            if args == ["verify", "--containers"]:
                verify_containers(state)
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
