postgres-cluster
================

A chart to deploy and manage a PostgreSQL cluster with the CloudNativePG operator: a `Cluster` custom resource with
initdb/recovery bootstrap, optional per-database `Database` custom resources and basic-auth credentials Secrets,
`ScheduledBackup` resources, and a cert-manager `Certificate` covering the cluster's services.

The chart is self-contained (no chart dependencies) and renders standalone, with values namespaced under the
`postgres-cluster` key when consumed as a subchart.

The CloudNativePG operator is NOT installed by this chart. It must already be installed before this chart is deployed —
it renders the `Cluster` custom resource directly, and a plain `helm install` fails on the missing CRD otherwise. Use
the `install-operators` chart for the operator install.

The `postgres-cluster` chart requires CloudNativePG 1.25.0 or later: the `Database` custom resources rendered for each
entry of `databases` need the Database CRD introduced in 1.25.0, and disabling default services via `services` needs
`managed.services.disabledDefaultServices` from 1.24.0.

The release namespace is free (the `namespace` value defaults to the release namespace); co-locate the cluster with the
workload that consumes it — the umbrella example provisions the MaaS database into a dedicated
`redhat-ai-gateway-database` namespace, and the keycloak chart pins its backing cluster into `keycloak`.

Usage
-----

The chart performs the following:

- Renders a CloudNativePG `Cluster` with `instances` replicas and the configured storage/resources. With `recovery` set,
  the cluster bootstraps from that recovery target; otherwise it bootstraps via initdb from the first `databases` entry,
  or via the operator's default bootstrap (creating the `app` database owned by `app` with the credentials in a
  `<name>-app` Secret) when no databases are specified
- Renders one `Database` custom resource per entry in the `databases` map, plus a basic-auth Secret named
  `<name>-<user>-<database>` when the entry provides a `password` (wired to a managed role)
- Renders one `ScheduledBackup` per entry in the `backups` map, and wires the Cluster's volume-snapshot backup
  configuration from the first entry
- Renders a cert-manager `Certificate` (and the TLS Secret placeholder) covering `<name>-<service>` DNS names for every
  service in `services`, when `certificate.enabled` is true

The rendered service names follow the CloudNativePG convention (`<name>-rw`, `<name>-app`); see the
`keycloak.pg.fullname` helper in the keycloak chart for the cross-chart naming contract built on these names.

An example `values.yaml` you could use to actuate some of these features would look like this:

```yaml
nameOverride: keycloak-postgres

instances: 1

storage:
  size: 2Gi

backups:
  daily:
    schedule: "0 30 1 * * 6"
    method: volumeSnapshot
    ownerReference: self
    volumeSnapshot:
      className: csi-aws-vsc

databases:
  keycloak:
    user: keycloak
    password: <password>
```

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `nameOverride` / `fullnameOverride` — override the rendered resource names (empty by default, deriving from the
  release name and the chart name)
- `namespace` — namespace for the resources (empty by default, meaning the release namespace)
- `createNamespace` — render the target `namespace` as a release-managed Namespace object, so deployment flows need no
  separate `oc create namespace` / `oc new-project` step (default: `false`; requires an explicit `namespace` — the
  shared release namespace is never targeted — and `helm uninstall` deletes the namespace along with the rest of the
  release)
- `image` — PostgreSQL server image (empty by default, using the operator default)
- `instances` — number of PostgreSQL instances in the cluster (default: `2`)
- `storage` / `walStorage` — storage configuration passed through to the Cluster CR (default: 10Gi; an empty
  `storageClass` uses the cluster default StorageClass)
- `resources` — resource requests/limits for the cluster instances
- `services` — operator-created default services (default: `rw`, `ro`, `r`); entries can be removed to disable those
  default services, but `rw` must remain — CloudNativePG requires the read-write service, and the chart fails the render
  otherwise
- `certificate` — the server `Certificate` (enabled by default; `issuerRef` defaults to a `ca-issuer` ClusterIssuer from
  cert-manager.io, and `clusterDomain` adds a suffix below the `.svc` DNS level). The `issuerRef` must resolve to a
  CA-capable issuer (CA, SelfSigned, or Vault): the referenced Secret doubles as `serverCASecret` and needs a `ca.crt`,
  which cert-manager only populates for CA-capable issuers — with an ACME issuer the Cluster breaks.
- `backups` — map of backup schedules (commented example; one `ScheduledBackup` per entry, `schedule` required per
  entry, only the `volumeSnapshot` method is implemented)
- `databases` — map of application databases (commented example; one `Database` CR per entry plus a basic-auth Secret
  when `password` is provided; with the map empty, the default bootstrap creates the `app` database)
- `recovery` — bootstrap recovery target; when set, it replaces the initdb bootstrap

Passwords are never defaulted: the `databases` entries' `password` field must be provided through values when a
basic-auth Secret is wanted.

Uninstall and data persistence
------------------------------

`helm uninstall` deletes every object the chart rendered, including the CloudNativePG `Cluster` custom resource. When a
Cluster is deleted, the CNPG operator deletes the per-instance PVCs — the PostgreSQL data and WAL volumes are destroyed
— unless the backing storage class uses `reclaimPolicy: Retain`, in which case the underlying volumes survive in
`Released` state but cannot be reattached to a new cluster by this chart. The chart provides no knob to prevent this,
and upstream CloudNativePG provides no spec field for it either (open feature request
[cloudnative-pg/cloudnative-pg#8442](https://github.com/cloudnative-pg/cloudnative-pg/issues/8442)).

To keep your data, take a backup before uninstalling: configure a `backups:` entry (volume-snapshot method) and keep the
resulting VolumeSnapshots; a future install can restore from them through the chart's `recovery:` value (CNPG's
`bootstrap.recovery`). A StorageClass with `reclaimPolicy: Retain` is a prudent safety net, but it is not a supported
restore path for this chart.

The server-cert Secret (`<fullname>-certificate`, e.g. `keycloak-postgres-certificate`) persists past `helm uninstall`:
cert-manager adds no owner reference to it (the `--enable-certificate-owner-ref=false` override the `cert-manager` chart
sets applies to every certificate it issues, this one included), so removing the Certificate does not cascade the Secret
and it outlives the release. On a same-namespace reinstall, where the certificate surface is enabled, the chart renders
the placeholder Secret of the same name again and Helm's ownership preflight rejects the install — the persisted Secret
exists outside the release. Delete the orphan Secret before reinstalling; cert-manager reissues it from the new
Certificate.

Caveat: upstream does not document the PVC deletion behavior in its manual — it is verified from the operator's issue
tracker ([#8442](https://github.com/cloudnative-pg/cloudnative-pg/issues/8442),
[discussion #5253](https://github.com/cloudnative-pg/cloudnative-pg/discussions/5253)) and source
(`finalizers_delete.go`), and this repository's live validation covers it before publish.
