#!/bin/bash

cd "$(dirname "$(realpath "$0")")"
source common.sh

set -euo pipefail

if [ -e ../.env ]; then
    source ../.env
fi

echo "Scaling MachineSets for ${GPU_WORKER_INSTANCE_TYPE} to exactly ${GPU_WORKER_DESIRED_INSTANCE_COUNT}" >&2
# 30 minute timeout
gpu_timeout=$(( 30 * 60 ))
gpu_elapsed=0
while ! reconcile_machinesets "$GPU_WORKER_DESIRED_INSTANCE_COUNT" "$GPU_WORKER_INSTANCE_TYPE" false; do
    if (( gpu_elapsed >= gpu_timeout )); then
        echo "Timed out waiting for $GPU_WORKER_DESIRED_INSTANCE_COUNT copies of $GPU_WORKER_INSTANCE_TYPE" >&2
        exit 1
    fi
    sleep 5
    (( gpu_elapsed += 5 ))
done
echo "Done" >&2
