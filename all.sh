#!/bin/bash

cd "$(dirname "$(realpath "$0")")"
source scripts/common.sh

set -euo pipefail

if [ -e .env ]; then
    source .env
fi

scripts/scale-cpus.sh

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

scripts/scale-gpus.sh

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
else
    echo "MaaS Umbrella already installed" >&2
fi
