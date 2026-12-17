nvidia-gpu-enablement
=====================

A chart to deploy the NodeFeatureDiscovery and NVIDIA GPU Operator custom resources: the `NodeFeatureDiscovery` instance
(with the PCI whitelist that surfaces GPUs in NFD labels), the GPU Operator's `ClusterPolicy`, the device-plugin
time-slicing ConfigMap (when time slices are enabled), and the DCGM Exporter dashboard for the OpenShift console.

The NFD and NVIDIA GPU Operator operators are NOT installed by this chart. They must already be installed before this
chart is deployed — it renders the `NodeFeatureDiscovery` and `ClusterPolicy` custom resources directly, and a plain
`helm install` fails on the missing CRDs otherwise.

Operator prerequisites
----------------------

The chart carries the exact `install-operators` values for its operator prerequisites as `install-operators-values.yaml`
alongside the chart. The file is listed in the chart's `.helmignore` (not packaged — Helm cannot reference a file inside
one chart as values for another chart's install), so the `--values` form below serves git-checkout users and the
`--set-json` form serves OCI-only users. One install-operators release per cluster, never a second: OperatorGroups are
release manifests, so a second release's install fails on helm ownership rejection of the same-named objects.

Fresh install, from a git checkout (run from the repository root):

```
helm upgrade --install install-operators \
    oci://ghcr.io/jharmison-redhat/helm-charts/install-operators \
    --values charts/nvidia-gpu-enablement/install-operators-values.yaml \
    -n install-operators --create-namespace
```

Or, to install without needing any files present:

```
helm upgrade --install install-operators \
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

```

Existing release (for example from the maas-umbrella flow): upgrade that SAME release with the staged values merged in.
`--reuse-values` carries the release's other operator entries forward — resetting values instead would drop their
OperatorGroups on upgrade:

```
helm upgrade install-operators \
    oci://ghcr.io/jharmison-redhat/helm-charts/install-operators \
    --reuse-values \
    --values charts/nvidia-gpu-enablement/install-operators-values.yaml \
    -n install-operators
```

Wait for both operators' ClusterServiceVersions to report `Succeeded` before installing this chart:

```
oc get csv -n openshift-nfd
oc get csv -n nvidia-gpu-operator
```

Operator install values
-----------------------

For reference, the staged `install-operators-values.yaml` contains exactly these entries under the `operators` key. The
`namespaceLabels` carry the privileged pod-security labels (the GPU operator's privileged workloads require them) and
enable cluster monitoring in the operator namespaces:

```yaml
operators:
  nfd:
    channel: stable
    namespace: openshift-nfd
    namespaceLabels:
      openshift.io/cluster-monitoring: "true"
      pod-security.kubernetes.io/audit: privileged
      pod-security.kubernetes.io/warn: privileged
    operatorGroup:
      enabled: true
      targetNamespaces:
        - openshift-nfd

  gpu-operator-certified:
    channel: v26.3
    namespace: nvidia-gpu-operator
    catalog: certified-operators
    namespaceLabels:
      openshift.io/cluster-monitoring: "true"
      pod-security.kubernetes.io/audit: privileged
      pod-security.kubernetes.io/warn: privileged
    operatorGroup:
      enabled: true
      targetNamespaces:
        - nvidia-gpu-operator
```

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `nfd.namespace` — namespace for the `NodeFeatureDiscovery` custom resource; must match the namespace the `nfd`
  Subscription was installed into (default: `openshift-nfd`)
- `nfd.operand` — NFD operand passthrough (service port, image, pull policy)
- `nfd.prunerOnDelete` / `nfd.topologyUpdater` — `NodeFeatureDiscovery` feature flags
- `nfd.configData` — NFD worker config, including the PCI device whitelist that surfaces GPUs in NFD labels
- `gpuOperator.timeSlices` — number of GPU time slices (default: `1`, no time slicing). A value greater than 1 renders
  the device-plugin ConfigMap in the `nvidia-gpu-operator` namespace and makes the ClusterPolicy's
  `devicePlugin.config.name` point at it
- `gpuOperator.policy` — free-form `ClusterPolicy` spec passthrough; string values are template-rendered, so nested keys
  can reference chart values (for example `devicePlugin.config.name` referencing `gpuOperator.timeSlices`). Includes the
  `nvidia.com/gpu` NoSchedule toleration for the operator's daemonsets by default
