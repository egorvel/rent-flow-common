"""Kafka checks for the disposable combined container smoke project."""

import os
import secrets
import sys

from delivery import kafka_properties
from kafka import Kafka
from state import SetupError, State, require, write

IDENTITY = "kafka-smoke"
TOPIC = "rentflow.smoke.events.v1"
GROUP = "rentflow.smoke.events.v1"
MESSAGE = b'{"eventId":"SMOKE-001","eventType":"smoke-test"}'
SOURCE = "rentflow.reservation.cancelled.v1"
INVENTORY_GROUP = "rentflow.inventory.reservation-cancellation.v1"


def main(operation):
    os.umask(0o077)
    state = State()
    try:
        broker = Kafka(state)
        require(broker.project == "rentflow-common-smoke" and
                state.path.parent.as_posix() == "/tmp" and
                state.path.name.startswith("rentflow-common-infrastructure."),
                "Kafka smoke checks require the disposable combined project and its private state")
        if operation == "topics":
            require(not broker.topic_drift(), "Kafka cancellation topics are missing")
            return
        if operation == "lag":
            output = broker.tool("consumer-groups", "--describe", "--group", INVENTORY_GROUP,
                                 identity="kafka-monitor").stdout.decode()
            rows = [row.split() for row in output.splitlines()]
            matching = [row[5] for row in rows if len(row) > 5 and row[:2] == [INVENTORY_GROUP, SOURCE] and row[5] != "-"]
            require(matching and all(lag == "0" for lag in matching),
                    "Inventory cancellation consumer has pending offsets")
            return
        broker.policy["acls"][IDENTITY] = {"topic:" + TOPIC: ["Read", "Write"], "group:" + GROUP: ["Read"]}
        if operation == "create":
            password = secrets.token_urlsafe(48)
            broker.bootstrap("configs", "--entity-type", "users", "--entity-name", IDENTITY, "--alter",
                             "--add-config-file", "/dev/stdin", data=f"SCRAM-SHA-512=password={password}\n".encode())
            broker.bootstrap("topics", "--create", "--if-not-exists", "--topic", TOPIC,
                             "--partitions", "1", "--replication-factor", "1")
            broker.ensure_acls(broker.bootstrap, (IDENTITY,))
            settings = kafka_properties(state, "kafka-monitor", broker.ca)
            settings["sasl.jaas.config"] = ('org.apache.kafka.common.security.scram.ScramLoginModule required '
                                           f'username="{IDENTITY}" password="{password}";\n')
            write(state.path / "cli" / (IDENTITY + ".properties"),
                  "".join(key + "=" + value for key, value in settings.items()))
            broker.tool("console-producer", "--topic", TOPIC, "--sync", identity=IDENTITY, data=MESSAGE + b"\n")
        else:
            record = broker.tool("console-consumer", "--topic", TOPIC, "--group", GROUP,
                                 "--from-beginning", "--max-messages", "1", "--timeout-ms", "10000",
                                 "--command-property", "enable.auto.commit=false", identity=IDENTITY).stdout.strip()
            require(record == MESSAGE, "Kafka did not return the persisted smoke-test event")
    finally:
        state.close()


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in ("create", "read", "topics", "lag"),
                "Select a Kafka smoke check")
        main(sys.argv[1])
    except (SetupError, OSError, ValueError, KeyError) as error:
        print("ERROR: " + (str(error) if isinstance(error, SetupError) else "Kafka smoke configuration failed"),
              file=sys.stderr)
        sys.exit(1)
