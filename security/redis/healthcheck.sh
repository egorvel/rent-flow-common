#!/bin/sh
set -eu
# Credentials travel on stdin to redis-cli, never in its arguments or environment.
password=$(cat /run/secrets/redis_monitor_password)
response=$(printf 'AUTH redis-monitor %s\nPING\n' "$password" | redis-cli --raw -e 2>/dev/null)
test "$response" = "$(printf 'OK\nPONG')"
