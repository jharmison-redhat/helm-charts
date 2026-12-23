CPU_WORKER_INSTANCE_TYPE="${CPU_WORKER_INSTANCE_TYPE:-m6i.2xlarge}"
CPU_WORKER_DESIRED_INSTANCE_COUNT="${CPU_WORKER_DESIRED_INSTANCE_COUNT:-6}"

GPU_WORKER_INSTANCE_TYPE="${GPU_WORKER_INSTANCE_TYPE:-g6.xlarge}"
GPU_WORKER_DESIRED_INSTANCE_COUNT="${GPU_WORKER_DESIRED_INSTANCE_COUNT:-2}"

function noisy {
    set -x
    "${@}"
    { set +x ; } 2>/dev/null
}

function chart_installed {
    local namespace="$1"
    local release="$2"
    test "$(helm get metadata -n "$namespace" "$release" -ojson 2>/dev/null | jq -r '.status // empty' 2>/dev/null)" = deployed
}

function scale_down_machineset {
    local name="$1"
    local replicas
    replicas="$(oc get machineset -n openshift-machine-api "$name" -ojson | jq -r .spec.replicas)"
    if (( replicas > 0 )); then
        noisy oc scale -n openshift-machine-api "machineset/$name" --current-replicas="$replicas" --replicas="$(( replicas - 1 ))"
        return 0
    fi
    return 1
}

function scale_up_machineset {
    local name="$1"
    local replicas
    replicas="$(oc get machineset -n openshift-machine-api "$name" -ojson | jq -r .spec.replicas)"
    noisy oc scale -n openshift-machine-api "machineset/$name" --current-replicas="$replicas" --replicas="$(( replicas + 1 ))"
}

function reconcile_machinesets {
    local desired_count="$1"
    local instance_type="$2"
    local more_ok="${3:-false}"

    # every machineset of the instance type
    local machinesets
    machinesets="$(oc get machinesets -n openshift-machine-api -ojson | jq -r '[.items[] | select(.spec.template.spec.providerSpec.value.instanceType == "'"$instance_type"'")]')"
    local -a machineset_names
    mapfile -t machineset_names < <(echo "$machinesets" | jq -r '.[] | .metadata.name')
    # every machine of that type that belongs to any machineset
    local machines
    machines="$(oc get machines -n openshift-machine-api -ojson | jq '[.items[] | select(.spec.providerSpec.value.instanceType == "'"$instance_type"'" and .metadata.labels["machine.openshift.io/cluster-api-machineset"]?)]')"
    # the total count of machines that are definitely provisioned, even if not phoned home yet
    local machines_provisioned_count
    machines_provisioned_count="$(echo "$machines" | jq -r '[.[] | select(.status.providerStatus.instanceState == "running") | select(.status.phase != "Deleting")] | length')"
    # the list of machinesets that have machines that are not provisioned
    local -a machineset_names_with_unprovisioned_machines
    mapfile -t machineset_names_with_unprovisioned_machines < <(echo "$machines" | jq -r '[.[] | select(.status.providerStatus.instanceState != "running") | .metadata.labels["machine.openshift.io/cluster-api-machineset"]] | unique | .[]')

    if (( machines_provisioned_count > desired_count )); then
        if (( ${#machineset_names_with_unprovisioned_machines[@]} > 0 )); then
            echo "Scaling down machinesets with unprovisioned machines: ${machineset_names_with_unprovisioned_machines[*]}" >&2
            for machineset_name in "${machineset_names_with_unprovisioned_machines[@]}"; do
                if ! scale_down_machineset "$machineset_name"; then
                    echo "Funky MachineSet state: $machineset_name has too few replicas (unexpected)" >&2
                fi
            done
        else
            if $more_ok; then
                return 0
            fi
            echo "Scaling down up to $(( machines_provisioned_count - desired_count )) instances from machinesets: ${machineset_names[*]}" >&2
            for machineset_name in "${machineset_names[@]}"; do
                if (( machines_provisioned_count > desired_count )); then
                    if scale_down_machineset "$machineset_name"; then
                        machines_provisioned_count=$(( machines_provisioned_count -= 1 ))
                    fi
                fi
            done
        fi
        return 1
    elif (( machines_provisioned_count < desired_count )); then
        for machineset_name in "${machineset_names[@]}"; do
            case " ${machineset_names_with_unprovisioned_machines[*]} " in
                *" ${machineset_name} "*) continue ;;
            esac
            scale_up_machineset "$machineset_name"
        done
        return 1
    elif (( machines_provisioned_count == desired_count )); then
        if (( ${#machineset_names_with_unprovisioned_machines[@]} != 0 )); then
            echo "Provisioned $desired_count machines successfully, scaling down any instances that remain from machinesets: ${machineset_names_with_unprovisioned_machines[*]}" >&2
        fi
        for machineset_name in "${machineset_names_with_unprovisioned_machines[@]}"; do
            if ! scale_down_machineset "$machineset_name"; then
                echo "Funky MachineSet state: $machineset_name has too few replicas (unexpected)" >&2
            fi
        done
        return 0
    fi
}
