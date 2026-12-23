#!/bin/bash

cd "$(dirname "$(realpath "$0")")"
source common.sh

set -euo pipefail

if [ -e ../.env ]; then
    source ../.env
fi

echo "Scaling MachineSets for ${CPU_WORKER_INSTANCE_TYPE} to at least ${CPU_WORKER_DESIRED_INSTANCE_COUNT}" >&2
# 5 minute timeout
cpu_timeout=$(( 5 * 60 ))
cpu_elapsed=0
while ! reconcile_machinesets "$CPU_WORKER_DESIRED_INSTANCE_COUNT" "$CPU_WORKER_INSTANCE_TYPE" true; do
    if (( cpu_elapsed >= cpu_timeout )); then
        echo "Timed out waiting for $CPU_WORKER_DESIRED_INSTANCE_COUNT copies of $CPU_WORKER_INSTANCE_TYPE" >&2
        exit 1
    fi
    sleep 5
    (( cpu_elapsed += 5 ))
done
echo "Done" >&2
