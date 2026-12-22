#!/bin/bash

CPU_WORKER_INSTANCE_TYPE="${CPU_WORKER_INSTANCE_TYPE:-m6i.2xlarge}"
CPU_WORKER_DESIRED_INSTANCE_COUNT="${CPU_WORKER_DESIRED_INSTANCE_COUNT:-6}"
GPU_WORKER_INSTANCE_TYPE="${GPU_WORKER_INSTANCE_TYPE:-g6.xlarge}"
GPU_WORKER_DESIRED_INSTANCE_COUNT="${GPU_WORKER_DESIRED_INSTANCE_COUNT:-2}"

set -euo pipefail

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

cd "$(dirname "$(realpath "$0")")"

if [ -e .env ]; then
    source .env
fi

echo "Scaling MachineSets for ${CPU_WORKER_INSTANCE_TYPE} to at least ${CPU_WORKER_DESIRED_INSTANCE_COUNT}" >&2
cpu_timeout=600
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
echo "" >&2

infrastructure="$(oc get infrastructure cluster -ojson)"
aws_region="$(echo "$infrastructure" | jq -r .status.platformStatus.aws.region)"
raw_machinesets="$(oc get machinesets -n openshift-machine-api -ojson)"

if ! chart_installed openshift-machine-api aws-nvidia-gpu-machinesets; then
    infra_id="$(echo "$infrastructure" | jq -r .status.infrastructureName)"
    aws_ami="$(echo "$raw_machinesets" | jq -r .items[0].spec.template.spec.providerSpec.value.ami.id)"
    aws_azs="$(echo "$raw_machinesets" | jq '[.items[].spec.template.spec.providerSpec.value.placement.availabilityZone] | unique')"
    noisy helm upgrade --install aws-nvidia-gpu-machinesets \
        oci://ghcr.io/jharmison-redhat/helm-charts/aws-nvidia-gpu-machinesets -n openshift-machine-api \
        --force-conflicts \
        --set desiredReplicas=1 \
        --set instanceType="${GPU_WORKER_INSTANCE_TYPE}" \
        --set cluster.infraID="${infra_id}" \
        --set-json=aws='{
            "region": "'"$aws_region"'",
            "ami": "'"$aws_ami"'",
            "azs": '"$aws_azs"'
        }'
else
    echo "NVIDIA GPU MachineSets already installed" >&2
fi

if ! chart_installed install-operators install-gpu-enablement-operators; then
    noisy helm upgrade --install install-gpu-enablement-operators \
        oci://ghcr.io/jharmison-redhat/helm-charts/install-operators \
        --set-json operators='{
            "nfd": {
                "channel":"stable",
                "namespace":"openshift-nfd",
                "namespaceLabels":{"openshift.io/cluster-monitoring":"true","pod-security.kubernetes.io/audit":"privileged","pod-security.kubernetes.io/warn":"privileged"},
                "operatorGroup":{"enabled":true,"targetNamespaces":["openshift-nfd"]}
            },
            "gpu-operator-certified": {
                "channel":"v26.7",
                "namespace":"nvidia-gpu-operator",
                "catalog":"certified-operators",
                "namespaceLabels":{"openshift.io/cluster-monitoring":"true","pod-security.kubernetes.io/audit":"privileged","pod-security.kubernetes.io/warn":"privileged"},
                "operatorGroup":{"enabled":true,"targetNamespaces":["nvidia-gpu-operator"]}
            }
        }' -n install-operators --create-namespace
else
    echo "NVIDIA GPU Enablement operators already installed" >&2
fi

if ! chart_installed nvidia-gpu-operator nvidia-gpu-enablement; then
    noisy helm upgrade --install nvidia-gpu-enablement -n nvidia-gpu-operator \
        oci://ghcr.io/jharmison-redhat/helm-charts/nvidia-gpu-enablement
else
    echo "NVIDIA GPU Enablement already installed" >&2
fi


echo "Scaling MachineSets for ${GPU_WORKER_INSTANCE_TYPE} to exactly ${GPU_WORKER_DESIRED_INSTANCE_COUNT}" >&2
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
echo "" >&2

if ! chart_installed install-operators install-operators; then
    noisy helm upgrade --install install-operators oci://ghcr.io/jharmison-redhat/helm-charts/install-operators \
        --values examples/maas-umbrella/operator-values.yaml -n install-operators --create-namespace
else
    echo "MaaS Umbrella operators already installed" >&2
fi

noisy helm dependency update examples/maas-umbrella

if ! chart_installed platform maas-umbrella; then
    wildcard_domain="$(oc get ingresses.config.openshift.io  cluster -ojson | jq -r .spec.domain)"
    dns_config="$(oc get dns.config.openshift.io cluster -ojson)"
    cluster_fqdn="$(echo "$dns_config" | jq -r .spec.baseDomain)"
    cluster_hosted_zone_id="$(echo "$dns_config" | jq -r .spec.publicZone.id)"
    cluster_name="$(echo "$cluster_fqdn" | cut -d. -f1)"
    base_domain="$(echo "$cluster_fqdn" | cut -d. -f2-)"
    KEYCLOAK_CLIENT_SECRET="${KEYCLOAK_CLIENT_SECRET:-$(openssl rand -hex 32)}"
    KEYCLOAK_ADMIN_PASSWORD="${KEYCLOAK_ADMIN_PASSWORD:-$(openssl rand -hex 16)}"
    KEYCLOAK_USER_PASSWORD="${KEYCLOAK_USER_PASSWORD:-$(openssl rand -hex 16)}"
    KEYCLOAK_USER_COUNT="${KEYCLOAK_USER_COUNT:-5}"
    REMOVE_KUBEADMIN="${REMOVE_KUBEADMIN:-false}"

    noisy helm upgrade --install maas-umbrella examples/maas-umbrella --timeout 10m --set-json '{
        "global": {
            "wildcardDomain": "'"$wildcard_domain"'",
            "cluster": {
                "name": "'"$cluster_name"'",
                "baseDomain": "'"$base_domain"'"
            },
            "oidc": {
                "secret": "'"$KEYCLOAK_CLIENT_SECRET"'"
            }
        },
        "keycloak": {
            "realms": {
                "sso": {
                    "users": {
                        "admin": {
                            "password": "'"$KEYCLOAK_ADMIN_PASSWORD"'"
                        }
                    },
                    "generated": {
                        "count": '"$KEYCLOAK_USER_COUNT"',
                        "password": "'"$KEYCLOAK_USER_PASSWORD"'"
                    }
                }
            }
        },
        "keycloak-auth": {
            "removeKubeAdmin": '"$REMOVE_KUBEADMIN"'
        },
        "cert-manager": {
            "acme": {
                "letsencrypt": {
                    "email": "'"$LETSENCRYPT_EMAIL"'",
                    "solvers": [
                        {
                            "type": "dns",
                            "dnsConfig": {
                                "route53": {
                                    "accessKeyID": "'"$AWS_ACCESS_KEY_ID"'",
                                    "hostedZoneID": "'"$cluster_hosted_zone_id"'",
                                    "region": "'"$aws_region"'",
                                    "secretAccessKeySecretRef": {
                                        "key": "secret-access-key",
                                        "name": "acme-letsencrypt-route53-creds"
                                    }
                                }
                            },
                            "dnsZones": [
                                "'"$base_domain"'"
                            ]
                        }
                    ],
                    "secrets": [
                        {
                            "name": "route53-creds",
                            "stringData": {
                                "secret-access-key": "'"$AWS_SECRET_ACCESS_KEY"'"
                            }
                        }
                    ]
                }
            }
        }
    }' -n platform --create-namespace
fi
