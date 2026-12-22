cert-manager
============

A chart to configure cert-manager on OpenShift and manage its issuer surface: a self-provisioned CA chain (self-signed
issuer → CA Certificate → `cert-manager-ca` Secret → `ca-issuer` ClusterIssuer), optional ACME ClusterIssuers (Let's
Encrypt, ZeroSSL, or any ACME provider), and optional management of platform certificates (API server, default
IngressController, NLB router).

Prerequisites
-------------

The cert-manager Operator for Red Hat OpenShift is NOT installed by this chart. It must already be installed before this
chart is deployed — the chart renders custom resources directly (ClusterIssuers, Certificates), and a plain
`helm install` fails on the missing CRDs otherwise. Use the `install-operators` chart for the operator install:

```yaml
# install-operators values
operators:
  openshift-cert-manager-operator:
    channel: stable-v1
    namespace: cert-manager-operator
    operatorGroup:
      enabled: true # AllNamespaces scope — no targetNamespaces
```

Wait for the operator deployments (and therefore the CRDs) to be ready before the first install of this chart.

The `cert-manager` namespace must also exist before this chart is deployed (the operator install creates it) — these
objects target it:

- the `cert-manager-ca` Secret (bring-your-own CA path)
- the `selfsigned-ca` Certificate, which creates the `cert-manager-ca` Secret on the self-provisioned path
- the ACME credential Secrets from `secrets` entries under each `acme` provider (ClusterIssuer account keys and ACME
  credentials resolve in this cluster-resource namespace)
- the `trust-ca` ServiceAccount, Role/RoleBinding, ClusterRole/ClusterRoleBinding `cert-manager-trust-ca`,
  `trust-ca-config` ConfigMap, and the `trust-ca-set`/`trust-ca-remove` hook Jobs (when `ca.trust.enabled`)
- the `serving-certs` ServiceAccount, its `serving-certs-config` ConfigMap, and the certificate hook Jobs (when a
  platform certificate is managed)
- the `converge-cert-manager` ServiceAccount, ClusterRole/ClusterRoleBinding, `converge-cert-manager-config` ConfigMap,
  and the `converge-cert-manager` hook Job (always — see "Operator configuration")

The release namespace is free — every namespaced object this chart renders pins its namespace outright: objects that
belong with the operator pin `namespace: cert-manager`, while the platform serving Certificates pin `openshift-config`
and `openshift-ingress` and their Role/RoleBinding pair pins `openshift-ingress-operator`, where the platform expects
them (the ClusterIssuers and the ClusterRoles/ClusterRoleBindings are cluster-scoped and carry no namespace). Any
release namespace works. `cert-manager` itself is a natural choice and pre-exists through the operator install. The hook
Jobs run as non-root — the platform's restricted SCCs assign the namespace's range UID to the UID-less hook pods, which
carry a restricted-compatible securityContext — so hardened namespaces work. The chart cannot be installed into the
`default` namespace: that namespace's configuration assigns no SCC, so the UID-less non-root proof falls through to the
stock image's root user and the hook pods are rejected.

Operator configuration
----------------------

The cert-manager Operator for Red Hat OpenShift auto-creates the `CertManager` cluster-scoped configuration singleton
(`operator.openshift.io/v1alpha1`, name `cluster`) at CSV install — before any chart release exists — so the chart never
renders it as a release manifest: on any cluster where the operator ran first, plain `helm install` would fail the
ownership preflight on a rendered copy, and adopt-then-delete paths would delete the operator's own object at uninstall.
Instead, a `converge-cert-manager` hook Job (post-install,post-upgrade) waits bounded
(`operatorConfig.waitTimeoutSeconds`, default 120 — the Job's active deadline covers this plus headroom) for the
operator-created object, then converges the one spec field this chart configures, by value:

- `spec.controllerConfig.overrideArgs` is set to exactly:
  - `--dns01-recursive-nameservers=<list>` (from `operatorConfig.dns01RecursiveNameservers`, default `1.1.1.1:53` and
    `9.9.9.9:53`) plus `--dns01-recursive-nameservers-only`. Red Hat documents that DNS01 propagation checks against the
    cluster's own DNS fail when the public zone (e.g. `example.com` on Route53) overlaps the cluster's private hosted
    zone — the private zone shadows the public records, so cert-manager never sees its own TXT records. Checking
    propagation through public recursive resolvers instead makes DNS01 work on such clusters, which is why the chart
    sets the override unconditionally. The list is conjunction semantics: the controller queries EVERY listed resolver
    and requires the record on all of them — a second entry is an additional requirement, not a failover backup — so
    every listed resolver must actually serve the zone's records. An empty or missing list fails the render.
  - `--enable-certificate-owner-ref=false`. Certificate Secrets are created by cert-manager, not by Helm, so the only
    deletion path when a Certificate resource is removed (e.g. at `helm uninstall`) is the owner reference cascading the
    Secret. Keeping the flag explicitly off — which matches the upstream default at cert-manager 1.20 — makes the
    teardown contract below deterministic. The flag is controller-global, so it applies to the CA-family and NLB Secrets
    as well, not only to the platform serving certificates.

The convergence is a desired-subset read-modify-write merge patch carrying the live `metadata.resourceVersion` (a
concurrent modification is rejected with HTTP 409 and retried): only the managed field is compared and patched, and
every other field the operator sets on the object is never touched. The hook runs on every install and upgrade, so a
drifted value is re-converged then; between hook runs the operator's reconciles win. Because the Job waits on the
operator-created object rather than creating anything, the chart installs cleanly even if the operator's object has not
appeared yet.

The hook runs as the `converge-cert-manager` ServiceAccount with resourceName-scoped grants only: get on exactly the
`certmanagers.operator.openshift.io` CRD and get/patch on exactly the `CertManager` `cluster` object. There is no create
or delete verb — the object belongs to the operator.

**Uninstall contract:** `helm uninstall` never deletes the `CertManager`/`cluster` object. It is the operator's own
singleton — the operator recreates it if it is ever deleted — and the converged controller arguments persist on it until
the operator or a user changes them. Nothing of this surface is walked back at uninstall.

Issuers
-------

Two issuer families are supported, and they are not interchangeable:

- **CA (`ca.enabled`, default `true`)** — a self-signed ClusterIssuer provisions an ECDSA CA Certificate whose keypair
  lands in the `cert-manager-ca` Secret in the `cert-manager` namespace, and the `ca-issuer` ClusterIssuer signs from
  it. Set `ca.tlsCrt`/`ca.tlsKey` to bring your own CA keypair instead of self-provisioning; the two must be set
  together or not at all — rendering fails on a half-supplied keypair, which would otherwise silently self-provision a
  different CA. This is the issuer required by the `postgres-cluster` chart: its TLS configuration needs a CA-capable
  issuer because the referenced Secret doubles as `serverCASecret` and must carry a `ca.crt`, which ACME issuance does
  not produce.
- **ACME (`acme` map)** — one ClusterIssuer per key, with DNS01 or HTTP01 solvers and per-issuer credential Secrets
  (rendered from `secrets` entries under each ACME provider). ACME certificates are unusable for `postgres-cluster`'s
  server CA; use them for platform or route certificates. Each entry requires `server` and `email`, and every solver
  requires `type: dns` (with `dnsConfig`) or `type: http` (with `ingressClassName`); rendering fails on anything else,
  since an unknown type would render no solver at all and leave the ClusterIssuer unable to answer challenges.

`certificates.clusterIssuer` names the ClusterIssuer used by managed platform certificates. Rendering fails unless it
names a rendered ClusterIssuer — a key of the `acme` map, or `ca-issuer` when `ca.enabled`. The default value `zerossl`
deliberately names no issuer when `acme` is empty, so enabling a managed certificate without configuring an issuer fails
loudly at render time instead of issuing nothing.

Cluster trust
-------------

When `ca.enabled` and `ca.trust.enabled` are both true, the chart integrates the CA family with cluster trust: a
`trust-ca-set` hook Job (post-install,post-upgrade) propagates the CA certificate from the `cert-manager-ca` Secret into
the `openshift-config/user-ca-bundle` ConfigMap and points the cluster Proxy's `spec.trustedCA` at it, so in-cluster
clients trust certificates issued by `ca-issuer` (or by the bring-your-own CA). The Job waits up to
`ca.trustTimeoutSeconds` (default 120) for the `cert-manager-ca` Secret to exist before failing, and it fails — never
installs an empty bundle — when the Secret carries no certificate: an empty referenced bundle degrades the Proxy (the
Cluster Network Operator keeps the last-good merged bundle and reports an `InvalidProxyConfig` / `ProxyCAMergeFailure`
condition instead of trusting nothing).

Both objects are user-owned cluster inputs the release never owns blindly: it never modifies content it did not install,
and on uninstall it deletes the bundle ConfigMap only once removing this chart's entries has emptied it. Both are
modified under the same rules as every other platform write in this chart: read-modify-write merge patches carrying the
live `metadata.resourceVersion`, with a concurrent modification rejected with HTTP 409 and retried (5 attempts, 2s
apart).

**The bundle is merged, never replaced.** The hook classifies every PEM block in the existing bundle: a block belongs to
this chart when it byte-equals the Secret's current `tls.crt`, or when its base64 payload is listed in the
`trust-ca-history` annotation on the bundle — an annotation that is replaced, not appended to, on every hook run with
the payload that run installed (payloads rather than hashes, because `jq` has no hash function). The hook maintains
exactly one of its own entries: the previously recorded block that is no longer current is pruned, so repeated CA
replacements do not accumulate. Foreign blocks are never removed or reordered, and content the hook cannot fully parse
as PEM certificates plus whitespace (mismatched PEM markers, unrecognized non-PEM regions, or non-empty content holding
zero PEM blocks such as whitespace) stops the hook instead of being modified.

**Foreign references stop the hook.** When the Proxy's `spec.trustedCA` already names any other ConfigMap, the set hook
refuses to overwrite it — point `trustedCA` at `user-ca-bundle` or unset it manually, then re-run. When it already names
`user-ca-bundle` and the bundle holds exactly the current CA certificate, the hook recognizes its own prior output and
records the `trust-ca-owns-proxy-reference` annotation on the bundle. That annotation marks that this chart set the
reference, and it is written only on a transition into owning it — and only after the reference write itself has
succeeded, so a failed reference write never leaves an ownership record behind: a reference a third party set is never
claimed, even when the hook creates or heals the bundle underneath it — teardown leaves such a reference in place.

**The CA is a stable, manually-managed root.** The `selfsigned-ca` Certificate pins `duration: 87600h` (`ca.duration`)
and `privateKey.rotationPolicy: Never`, killing cert-manager's 90-day/key-rotating defaults: the anchor is valid ten
years, and renewal at ~2/3 of the lifetime reuses the private key, so the CA's identity never churns. The hook
propagates whatever the Secret currently holds on every run — that is propagation, not rotation. Changing `ca.duration`
(or swapping the BYO keypair) triggers an asynchronous re-issuance by cert-manager; the bundle converges on the _next_
hook run (a later upgrade or the re-created Job), not necessarily within the same upgrade, and until then the previous
anchor stays valid and trusted.

**Legacy blocks from pre-0.2.0 installs are not auto-removed.** Releases older than 0.2.0 wrote the bundle with a
key-rotating 90-day CA and kept no history annotation, so the block they installed is indistinguishable from a foreign
one. It remains in the bundle as an inert entry (verifiers skip expired root candidates; chains verify through the live
anchor) until a one-time manual prune — edit `openshift-config/user-ca-bundle` and delete the expired `selfsigned-ca`
block by hand.

**Teardown walks the footprint back.** A `trust-ca-remove` Job (pre-delete) unsets the Proxy reference — but only when
the ownership annotation records that this chart set it — then removes the blocks the Secret's current certificate and
the history annotation identify, and deletes the `user-ca-bundle` ConfigMap only when nothing remains in it (a non-empty
bundle is written back, since the referenced ConfigMap must never be emptied). Deleting the emptied bundle while a third
party still holds the reference returns the cluster to its prior (degraded) condition — the same state it was in before
this chart was installed, which is the expected outcome of the walk-back, not a defect. When the Secret is unreadable
and no history annotation exists, nothing can be identified and the hook fails safe with a diagnostic instead of
deleting anything. **Uninstall residue is expected in one case**: when the legacy (pre-0.2.0) path ran on the live
cluster, the reference is un-annotated and the legacy block is un-recorded, so uninstall leaves the Proxy reference set
and the legacy block in place until the manual prune above — that is the documented behavior, not a bug. **A second
residue arises when the write recording `trust-ca-owns-proxy-reference` fails after the set hook has already pointed
`spec.trustedCA` at the bundle, and its shape depends on why the write failed.** If the bundle ConfigMap itself vanished
mid-run, the reference is set but points at a missing ConfigMap, which degrades cluster trust (the Proxy references a
nonexistent `trustedCA` bundle) — that case is recoverable by re-running the hook, which recreates the bundle with the
current CA, with a further run then recording ownership; uninstalling before that leaves a dangling reference. For any
other ownership-write failure the bundle is intact and the reference keeps functioning — a later run re-records
ownership only when the bundle holds exactly the current CA at its start (a merged bundle holding foreign blocks never
qualifies), so uninstall otherwise leaves the reference in place, pointing at the surviving bundle contents; the manual
cleanup is unsetting `spec.trustedCA` on the Proxy.

**The trust gate is independent of issuance.** Setting `ca.trust.enabled: false` (with `ca.enabled: true`) renders the
issuance objects — the CA family, `ca-issuer`, and the `cert-manager-ca` Secret — and nothing of the trust surface: no
ServiceAccount, RBAC, ConfigMap, or hook Jobs. Because Helm runs pre-delete hooks only on uninstall, flipping
`ca.trust.enabled` off after an install stops rendering the cleanup hook too: the Proxy reference and the bundle entry
persist until removed manually, or until the chart is uninstalled with trust re-enabled (which renders the walk-back
hook again). The manual cleanup one-liner:

```sh
oc patch proxy cluster --type=merge --patch '{"spec":{"trustedCA":null}}'
oc edit configmap user-ca-bundle -n openshift-config   # remove this chart's block(s)
```

**RBAC scope, honestly stated.** The trust surface runs as the `trust-ca` ServiceAccount with resourceName-scoped
grants: get on exactly the `cert-manager-ca` Secret, get/patch/delete on exactly the `user-ca-bundle` ConfigMap, and
get/patch on exactly the Proxy `cluster` object. The grants are bound through the `cert-manager-trust-ca`
ClusterRoleBinding. One grant is broader than that surface: **create on configmaps in `openshift-config` is unscoped**,
because RBAC cannot resourceName-scope create and the hook must create the bundle when it is absent. A `user-ca-bundle`
ConfigMap created by something else (the same name-collision caveat class as the router-ca one) is merged into, never
replaced; a foreign _reference_ is never overwritten. The CA Secret itself persists across uninstall — the
owner-reference override described under "Teardown and persistence" applies chart-wide — so a CA that outlives its chart
keeps signing for anything that still trusts it.

DNS01 for private names
-----------------------

ACME issuance requires the ACME server to reach back and validate domain control:

- **HTTP01** serves a challenge route on the cluster. Red Hat documents that HTTP01 fails when the ACME server cannot
  reach that route — which is the case for any name that is not publicly resolvable, such as `*.apps.cluster.internal`
  subdomains. HTTP01 also cannot issue wildcard certificates at all.
- **DNS01** publishes a TXT record in the domain's DNS zone and is therefore the only viable solver for private cluster
  names, and the only mechanism for wildcards regardless. It requires control of the domain's public zone and DNS
  provider credentials — for an AWS cluster, Route53 access keys rendered through the per-issuer `secrets` entries.

Let's Encrypt
-------------

The production endpoint is `https://acme-v02.api.letsencrypt.org/directory`. Start against the staging endpoint
(`https://acme-staging-v02.api.letsencrypt.org/directory`) while debugging solver configuration — staging issues
untrusted certificates but its limits are effectively unbounded (~30,000 certificates/week), so iterative failures do
not burn production quota.

Production rate limits (2025+ model) matter for automation: 50 certificates per week per registered domain, but only **5
certificates per week per exact identifier set** — the set of DNS names on the certificate. Repeatedly deploying with
the same wildcard set (`apps.cluster.example.com` + `*.apps.cluster.example.com`) hits that 5-per-week ceiling on the
sixth issuance in a rolling multi-cluster or re-deploy scenario, even though the domain limit allows 50. Renewals driven
by ARI are exempt, so a stable long-lived issuance is unaffected. The examples leave `preferredChain` unset: Let's
Encrypt's cross-signed intermediates (R3/R4) expired on 2025-09-15 and the DST-rooted cross-sign is retired, so the
default ISRG chains are correct for any modern trust store.

ZeroSSL
-------

The ZeroSSL ACME endpoint (`https://acme.zerossl.com/v2/DV90`) requires external account binding (EAB): generate an EAB
credential in the ZeroSSL dashboard, render the HMAC key through a per-issuer `secrets` entry, and reference it under
`externalAccountBinding.keySecretRef`. The EAB credential is reusable across accounts since 2022, so one dashboard
credential serves every cluster. ZeroSSL issues 90-day certificates and its free tier caps subdomains at 6 labels
including the wildcard label (`*.apps.cluster.example.com` is 5 labels — fine; deeper wildcard levels are not). The EAB
HMAC key must be un-padded base64url. `keyAlgorithm` is deprecated upstream (HS256 is hardcoded) and is omitted from the
chart's examples.

Stuck ACME challenges
---------------------

A `Challenge` object's spec is immutable — cert-manager's admission webhook rejects spec changes — so a Challenge whose
solver references a target that no longer exists (for example a Route53 hosted zone ID replaced when a zone is
recreated) cannot be corrected in place. The Challenge's finalizer cleanup retries against the missing target forever,
and the stale Challenge, its Order, and its CertificateRequest objects block clean re-presentation of the certificate.
Recovery is manual: strip the Challenge's finalizer (a metadata patch is accepted where a spec patch is not), delete the
Certificate along with its CertificateRequests, Orders, and Challenges, and recreate the Certificate — `helm upgrade`
re-renders the release's Certificate objects, and a fresh chain issues cleanly.

Managed platform certificates
-----------------------------

`certificates.{api,router,nlbRouter}.managed` control whether the chart issues certificates for the API server, the
default IngressController, and the NLB router respectively:

- `router: true` issues the `router-default` Certificate (Secret `router-cert` in `openshift-ingress`) and a hook Job
  writes `IngressController/default.spec.defaultCertificate` to reference it. The router hot-reloads renewals with no
  rolling update.
- `api: true` issues the `openshift-api` Certificate and a hook Job writes it into
  `APIServer/cluster.spec.servingCerts.namedCertificates`. The first named certificate rolls a new API-server revision;
  subsequent Secret updates reload without disruption. Never add `api-int.<cluster>` to `dnsNames` — naming it degrades
  the cluster.
- `nlbRouter: true` issues a Certificate for the NLB router hostnames only; the external load balancer references its
  Secret, and no platform object is patched.

By default all three are `false`: stock OpenShift clusters keep their platform-issued certificates unless a service opts
in, so installing this chart does not replace platform certs.

The platform references are written by hook Jobs, not release-owned manifests: `IngressController/default` and
`APIServer/cluster` exist on every OpenShift cluster, so manifesting them from a chart makes plain `helm install` reject
the release on the ownership preflight (and any adopt-then-delete path a GitOps tool might take would delete platform
objects on uninstall). Each hook Job is gated on its `managed` flag, runs as a `post-install,post-upgrade` hook, runs on
the shared `global.toolsImage` (which must carry `oc` and `jq`), and holds a narrow, resourceName-scoped grant —
get/patch on exactly `IngressController/default` (Role in `openshift-ingress-operator`) for the router mode, and
get/patch on exactly `APIServer/cluster` for the API mode. The reference write is a read-modify-write merge patch
carrying the live `metadata.resourceVersion`, so a concurrent modification is rejected with HTTP 409 and retried (5
attempts, 2s apart) rather than clobbering.

The hooks fail closed on foreign references instead of overwriting another owner's configuration:

- **Router**: an unset `defaultCertificate` (the stock-cluster state) is a valid target and is written; a reference to
  `router-cert` is a no-op; a reference to any other Secret stops the hook with an error naming the foreign reference.
- **API**: `namedCertificates` is an atomic list, so entries cannot be merged per-item. An empty or absent list is
  written with this chart's entry; a list exactly equal to this chart's entry is a no-op; a list containing any other
  entry — or this chart's entry plus a foreign one — stops the hook with an error naming the foreign names.

Changing `certificates.api.dnsNames` on an existing install rewrites this chart's expected entry, so the live
`namedCertificates` list is no longer equal to the new reference and the API hook stops by design — the list must be
brought back in line manually (or emptied) before the hook can write it again.

The hooks patch the reference immediately and do not wait for issuance: the platform keeps serving the previous
certificate until the ACME certificate issues, then reconciles on its own (the router hot-reloads; the API server
reloads the Secret). This avoids failing the install on slow or failed ACME issuance. While issuance is pending the
affected operators report a degraded condition; the `Certificate` resource's Ready condition and its failure reason are
the diagnostic path (for DNS01, typically the solver credentials or zone control, and the propagation-check behavior
described above).

Teardown and persistence
------------------------

Certificates keep serving after `helm uninstall`, by design:

- The serving Secrets persist (the `--enable-certificate-owner-ref=false` override above keeps cert-manager from
  cascading them when the Certificate resources are deleted), and the platform references written by the hook Jobs stay
  in place. The platform keeps serving the kept Secret's certificate until it expires — after that the endpoint breaks
  until the chart is reinstalled or the reference is manually restored. Removal of a router reference reverts the router
  to the platform-generated wildcard certificate.
- The controller-global owner-ref flag applies chart-wide, so the `cert-manager-ca` Secret (the CA family) and the NLB
  Secret also persist across uninstall. A CA that outlives its chart keeps signing for anything that still trusts it;
  treat an uninstall as "issuance stops", not "trust is revoked".
- First-install caveat: the operator may not have reconciled the `--enable-certificate-owner-ref=false` override before
  the controller issues a first certificate, so a Secret created on the very first install can carry the owner reference
  and be cascaded away with the Certificate at uninstall. The persistence contract is deterministic for issuance after
  the operator reconcile lands; on a first install followed immediately by an uninstall, verify the Secret survived if
  it matters.

**Reinstall contract:** the owner-reference override above leaves the persisted Secrets owned by no release, and a
same-namespace reinstall can collide with them. Where the new release renders a Secret of the same name — the concrete
case is the `postgres-cluster` chart's TLS placeholder Secret (e.g. `keycloak-postgres-certificate` under the keycloak
chart's dependency) — Helm's ownership preflight rejects the install: the persisted Secret already exists outside the
release. Delete the orphan Secret first; cert-manager reissues it from the new Certificate. Persisted Secrets the
release does not render (the serving Secrets such as `router-cert`, the CA family) do not block the install: the
recreated Certificates reissue into the existing Secret names.

Examples
--------

A stock cluster — CA chain, `ca-issuer`, cluster trust, and no platform certificates touched (with the operator
installed via `install-operators` as above):

```yaml
global:
  cluster:
    name: mycluster
    baseDomain: example.com
```

CA-trusted platform certificates (opt in per service; explicit wildcard DNS names for the router):

```yaml
global:
  cluster:
    name: mycluster
    baseDomain: example.com

certificates:
  clusterIssuer: ca-issuer
  api:
    managed: true
  router:
    managed: true
    dnsNames:
      - apps.mycluster.example.com
      - "*.apps.mycluster.example.com"
```

Let's Encrypt with Route53 DNS01 for a private cluster — public-zone control required:

```yaml
acme:
  letsencrypt:
    server: https://acme-v02.api.letsencrypt.org/directory
    email: <your email here>
    solvers:
      - type: dns
        dnsConfig:
          route53:
            accessKeyID: <AWS access key ID>
            hostedZoneID: <hosted zone ID>
            region: us-east-2
            secretAccessKeySecretRef:
              key: secret-access-key
              name: acme-letsencrypt-route53-creds
        dnsZones:
          - example.com
    secrets:
      - name: route53-creds
        stringData:
          secret-access-key: <AWS secret access key>

certificates:
  clusterIssuer: letsencrypt
  router:
    managed: true
```

An ACME issuer (ZeroSSL with Route53 DNS01) alongside the CA:

```yaml
acme:
  zerossl:
    server: https://acme.zerossl.com/v2/DV90
    email: <your email here>
    externalAccountBinding:
      keyID: <ZeroSSL EAB key ID>
      keySecretRef:
        name: acme-zerossl-eabsecret
        key: secret
    solvers:
      - type: dns
        dnsConfig:
          route53:
            accessKeyID: <AWS access key ID>
            hostedZoneID: <hosted zone ID>
            region: us-east-2
            secretAccessKeySecretRef:
              key: secret-access-key
              name: acme-zerossl-route53-creds
        dnsZones:
          - example.com
    secrets:
      - name: route53-creds
        stringData:
          secret-access-key: <AWS secret access key>
      - name: eabsecret
        stringData:
          secret: <ZeroSSL EAB HMAC key>

certificates:
  clusterIssuer: zerossl
  router:
    managed: true
```

To pre-provision the ACME account key instead of letting cert-manager generate one, set
`disableAccountKeyGeneration: true` and add the following keys to an existing `acme.letsencrypt` block — a `secrets`
entry named `privatekey` carrying the account key under `tls.key` — rather than repeating the key, since a second
`letsencrypt:` entry would fail YAML validation. The chart renders that entry as the `acme-<name>-privatekey` Secret the
issuer's `privateKeySecretRef` points at, so `disableAccountKeyGeneration` is valid only when the pre-provisioned key is
in place:

```yaml
acme:
  letsencrypt:
    disableAccountKeyGeneration: true
    secrets:
      - name: privatekey
        data:
          tls.key: <base64-encoded PEM account key>
```
