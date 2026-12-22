{{/*
Evaluates whether the aigateway modelsAsAService component is Managed. Safe
against an unset dataScienceCluster/components tree — evaluates false instead
of nil-pointer.
*/}}
{{- define "openshift-ai.maasManaged" -}}
{{- $dsc := .Values.dataScienceCluster | default dict -}}
{{- $comps := dig "components" dict $dsc -}}
{{- $aigateway := dig "aigateway" dict $comps -}}
{{- $maas := dig "modelsAsAService" dict $aigateway -}}
{{- eq (dig "managementState" "" $maas) "Managed" -}}
{{- end -}}

{{/*
The maasDb wiring selector, membership-validated at every evaluation: an
unknown value fails the render instead of silently rendering nothing. Returns
the wiring mode name.
*/}}
{{- define "openshift-ai.maasDb.wiring" -}}
{{- $maasDb := .Values.maasDb | default dict -}}
{{- if not (kindIs "map" $maasDb) -}}
{{- fail (printf "maasDb must be a map (got %s)" (kindOf $maasDb)) -}}
{{- end -}}
{{- $w := dig "wiring" "none" $maasDb -}}
{{- if not (has $w (list "none" "connection" "externalCluster")) -}}
{{- fail (printf "maasDb.wiring must be one of none, connection, externalCluster (got %v)" $w) -}}
{{- end -}}
{{- $w -}}
{{- end -}}

{{/*
Validates the maasDb block for the gated wiring surfaces: the selected mode's
fields must be present (an incomplete endpoint or Cluster reference cannot
wire anything), and the externalCluster wait timeout must bound a Job
deadline. Filling in both mode blocks is allowed — `wiring` selects the one
that renders and the other block is inert (README-documented precedence).
*/}}
{{- define "openshift-ai.maasDb.validated" -}}
{{- $maasDb := .Values.maasDb -}}
{{- $wiring := include "openshift-ai.maasDb.wiring" . -}}
{{- if eq $wiring "connection" -}}
{{- $c := dig "connection" dict $maasDb -}}
{{- range $f := list "host" "user" "password" "database" "sslmode" -}}
{{- $v := dig $f "" $c -}}
{{- if not (kindIs "string" $v) -}}
{{- fail (printf "maasDb.connection.%s must be a string (got %s)" $f (kindOf $v)) -}}
{{- end -}}
{{- if eq (trim $v) "" -}}
{{- fail (printf "maasDb.connection.%s is required when maasDb.wiring is connection — an incomplete endpoint cannot wire the maas-db-config secret" $f) -}}
{{- end -}}
{{- end -}}
{{- $port := dig "port" nil $c -}}
{{- if kindIs "invalid" $port -}}
{{- fail "maasDb.connection.port is required when maasDb.wiring is connection — an incomplete endpoint cannot wire the maas-db-config secret" -}}
{{- end -}}
{{- if not (or (kindIs "int" $port) (kindIs "int64" $port) (and (kindIs "float64" $port) (eq $port (mulf (floor $port) 1.0)))) -}}
{{- fail (printf "maasDb.connection.port must be an integer (got %s)" (kindOf $port)) -}}
{{- end -}}
{{- if or (lt (int $port) 1) (gt (int $port) 65535) -}}
{{- fail (printf "maasDb.connection.port must be between 1 and 65535 (got %v)" $port) -}}
{{- end -}}
{{- end -}}
{{- if eq $wiring "externalCluster" -}}
{{- $e := dig "externalCluster" dict $maasDb -}}
{{- range $f := list "namespace" "name" -}}
{{- $v := dig $f "" $e -}}
{{- if not (kindIs "string" $v) -}}
{{- fail (printf "maasDb.externalCluster.%s must be a string (got %s)" $f (kindOf $v)) -}}
{{- end -}}
{{- if eq (trim $v) "" -}}
{{- fail (printf "maasDb.externalCluster.%s is required when maasDb.wiring is externalCluster — an incomplete Cluster reference cannot wire the maas-db-config secret" $f) -}}
{{- end -}}
{{- end -}}
{{- $infra := dig "infraNamespace" "" $maasDb -}}
{{- if not (kindIs "string" $infra) -}}
{{- fail (printf "maasDb.infraNamespace must be a string (got %s)" (kindOf $infra)) -}}
{{- end -}}
{{- if eq (trim $infra) "" -}}
{{- fail "maasDb.infraNamespace is required when maasDb.wiring is externalCluster — the wiring hook writes the target secret into the infrastructure namespace" -}}
{{- end -}}
{{- $_ := include "openshift-ai.waitSeconds.validated" (dict "field" "maasDb.waitTimeoutSeconds" "value" (dig "waitTimeoutSeconds" nil $maasDb)) -}}
{{- end -}}
{{- end -}}

{{/*
Resolves a gateway's referenced GatewayClass name. The default lives solely
in values.yaml; an unset or empty class fails with a required message instead
of being silently defaulted or rendering an empty reference.
*/}}
{{- define "openshift-ai.gateway.className" -}}
{{- $class := .gateway.gatewayClassName -}}
{{- if kindIs "invalid" $class -}}
{{- fail "gatewayClassName is required — unset the gateway or provide a non-empty class name" -}}
{{- end -}}
{{- if not (kindIs "string" $class) -}}
{{- fail (printf "gatewayClassName must be a string (got %s)" (kindOf $class)) -}}
{{- end -}}
{{- if eq (trim $class) "" -}}
{{- fail "gatewayClassName must be a non-empty string — an empty value cannot reference a GatewayClass" -}}
{{- end -}}
{{- $class -}}
{{- end -}}

{{/*
Resolves a gateway listener hostname from a dict context with root (top-level
chart context), gateway (the gateway values map) and subdomain ("maas" or
"inference"). A nonempty gateway hostname override is returned verbatim
(untrimmed, unvalidated); nil, empty, false or zero fall back to
<subdomain>.apps.<global.cluster.name>.<global.cluster.baseDomain>.
*/}}
{{- define "openshift-ai.gateway.hostname" -}}
{{- .gateway.hostname | default (printf "%s.apps.%s.%s" .subdomain .root.Values.global.cluster.name .root.Values.global.cluster.baseDomain) -}}
{{- end -}}

{{/*
Resolves a gateway's routeNamespaceSelector and fails rendering when it is
absent or empty — an empty LabelSelector would allow routes from every
namespace. Supported matchExpressions are preserved as-is.
*/}}
{{- define "openshift-ai.routeNamespaceSelector" -}}
{{- $sel := .gateway.routeNamespaceSelector -}}
{{- if kindIs "invalid" $sel -}}
{{- fail "routeNamespaceSelector is required (an unset selector would allow routes from all namespaces)" -}}
{{- end -}}
{{- if not (kindIs "map" $sel) -}}
{{- fail (printf "routeNamespaceSelector must be a LabelSelector map (got %s) — an empty or invalid selector allows routes from all namespaces" (kindOf $sel)) -}}
{{- end -}}
{{- $hasLabels := hasKey $sel "matchLabels" -}}
{{- $hasExprs := hasKey $sel "matchExpressions" -}}
{{- if $hasLabels -}}
{{- if not (kindIs "map" $sel.matchLabels) -}}
{{- fail (printf "routeNamespaceSelector.matchLabels must be a map (got %s)" (kindOf $sel.matchLabels)) -}}
{{- end -}}
{{- end -}}
{{- if $hasExprs -}}
{{- if not (kindIs "slice" $sel.matchExpressions) -}}
{{- fail (printf "routeNamespaceSelector.matchExpressions must be a list (got %s)" (kindOf $sel.matchExpressions)) -}}
{{- end -}}
{{- end -}}
{{- if and (or (not $hasLabels) (eq (len $sel.matchLabels) 0)) (or (not $hasExprs) (eq (len $sel.matchExpressions) 0)) -}}
{{- fail "routeNamespaceSelector must set matchLabels or matchExpressions (an empty selector allows routes from all namespaces)" -}}
{{- end -}}
{{- toYaml $sel -}}
{{- end -}}

{{/*
Validates a positive-integral wait timeout in seconds, suitable for a
Kubernetes activeDeadlineSeconds (int32). Rejects nulls, bools, strings,
fractional values and values exceeding the int32 range; returns the validated
integer. Shared by the bootstrap Jobs' wait values.
*/}}
{{- define "openshift-ai.waitSeconds.validated" -}}
{{- $field := .field -}}
{{- $v := .value -}}
{{- if kindIs "invalid" $v -}}
{{- fail (printf "%s is required — a missing wait timeout cannot bound the job" $field) -}}
{{- end -}}
{{- if kindIs "bool" $v -}}
{{- fail (printf "%s must be an integer (got bool)" $field) -}}
{{- end -}}
{{- if not (or (kindIs "int" $v) (and (kindIs "float64" $v) (eq $v (mulf (floor $v) 1.0)))) -}}
{{- fail (printf "%s must be an integer (got %s)" $field (kindOf $v)) -}}
{{- end -}}
{{- $n := int $v -}}
{{- if le $n 0 -}}
{{- fail (printf "%s must be positive (got %v)" $field $v) -}}
{{- end -}}
{{- if gt $n 2147483647 -}}
{{- fail (printf "%s exceeds the int32 range (got %v)" $field $v) -}}
{{- end -}}
{{- $n -}}
{{- end -}}

{{/*
Release-qualified name of the replica-management surface's resources
(ClusterRole / ClusterRoleBinding / ServiceAccount / ConfigMap / hook Jobs /
CronJob). Collision-resistant across release namespaces.
*/}}
{{- define "openshift-ai.replicaSurface.fullname" -}}
{{- $base := printf "%s-replicas" .Release.Name -}}
{{- $hash := sha256sum (printf "%s/%s" .Release.Namespace .Release.Name) | trunc 8 -}}
{{- printf "%s-%s" (trimSuffix "-" ($base | trunc 54)) $hash -}}
{{- end -}}

{{/*
Chart labels for the replica-management resources.
*/}}
{{- define "openshift-ai.replicaSurface.labels" -}}
app.kubernetes.io/name: openshift-ai
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
Resolves the replica-management surface's gate: it renders when at least one
component is managed (a non-null count), OR when asCronJob is not a boolean
or is explicitly false — either enters the templates so the validation can
fail loudly on the invalid or nothing-to-ship composition instead of
silently rendering nothing.
*/}}
{{- define "openshift-ai.replicaSurface.enabled" -}}
{{- $r := .Values.replicas | default dict -}}
{{- $managed := false -}}
{{- range $c := list "dashboard" "operator" -}}
{{- if not (kindIs "invalid" (dig $c nil $r)) -}}{{- $managed = true -}}{{- end -}}
{{- end -}}
{{- $asCronJob := dig "asCronJob" true $r -}}
{{- if or $managed (not (kindIs "bool" $asCronJob)) (eq $asCronJob false) -}}true{{- end -}}
{{- end -}}

{{/*
Validates the replicas block: managed counts must be nonnegative integers
(explicit 0 is managed — presence-aware, not falsey), asCronJob must be a
boolean, the schedule must be a non-empty string when the CronJob mode is
selected, the wait timeout must bound a Job deadline, and the partial-manifests
mode must have something to ship.
*/}}
{{- define "openshift-ai.replicaSurface.config.validated" -}}
{{- $r := .Values.replicas | default dict -}}
{{- if not (kindIs "map" $r) -}}
{{- fail (printf "replicas must be a map (got %s)" (kindOf $r)) -}}
{{- end -}}
{{- $asCronJob := dig "asCronJob" true $r -}}
{{- if not (kindIs "bool" $asCronJob) -}}
{{- fail (printf "replicas.asCronJob must be a boolean (got %s)" (kindOf $asCronJob)) -}}
{{- end -}}
{{- $managed := false -}}
{{- range $c := list "dashboard" "operator" -}}
{{- $v := dig $c nil $r -}}
{{- if not (kindIs "invalid" $v) -}}
{{- $managed = true -}}
{{- if not (or (kindIs "int" $v) (kindIs "int64" $v) (and (kindIs "float64" $v) (eq $v (mulf (floor $v) 1.0)))) -}}
{{- fail (printf "replicas.%s must be an integer or null (got %s)" $c (kindOf $v)) -}}
{{- end -}}
{{- if lt (int $v) 0 -}}
{{- fail (printf "replicas.%s must be nonnegative (got %v)" $c $v) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $asCronJob -}}
{{- $sched := dig "schedule" "*/15 * * * *" $r -}}
{{- if not (kindIs "string" $sched) -}}
{{- fail (printf "replicas.schedule must be a cron schedule string (got %s)" (kindOf $sched)) -}}
{{- end -}}
{{- if eq (trim $sched) "" -}}
{{- fail "replicas.schedule must be a non-empty cron schedule string" -}}
{{- end -}}
{{- end -}}
{{- $wait := include "openshift-ai.waitSeconds.validated" (dict "field" "replicas.waitTimeoutSeconds" "value" (dig "waitTimeoutSeconds" 240 $r)) -}}
{{- if and (not $asCronJob) (not $managed) -}}
{{- fail "replicas.asCronJob: false with no managed components has nothing to ship — set replicas.dashboard or replicas.operator to a count, or remove the replicas.asCronJob override to use the CronJob drift-corrector" -}}
{{- end -}}
{{- end -}}

{{/*
The managed-component lines of components.txt ("<namespace> <name> <count>"),
newline-separated without a trailing newline. The component→Deployment
mapping is fixed: the rhods-dashboard lives in the product applications
namespace and the rhods-operator in the operator namespace.
*/}}
{{- define "openshift-ai.replicaSurface.components" -}}
{{- $r := .Values.replicas | default dict -}}
{{- $targets := dict
      "dashboard" "redhat-ods-applications rhods-dashboard"
      "operator" "redhat-ods-operator rhods-operator" -}}
{{- $lines := list -}}
{{- range $c := list "dashboard" "operator" -}}
{{- $v := dig $c nil $r -}}
{{- if not (kindIs "invalid" $v) -}}
{{- $lines = append $lines (printf "%s %v" (get $targets $c) $v) -}}
{{- end -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/*
Validates a gateway's replicas override: null omits the patch field; explicit
values must be nonnegative integers.
*/}}
{{- define "openshift-ai.replicas.validated" -}}
{{- if not (eq (kindOf .value) "invalid") -}}
{{- $n := int .value -}}
{{- if not (or (kindIs "int" .value) (and (kindIs "float64" .value) (eq .value (mulf (floor .value) 1.0)))) -}}
{{- fail (printf "gateway replicas must be an integer or null (got %s)" (kindOf .value)) -}}
{{- end -}}
{{- if lt $n 0 -}}
{{- fail "gateway replicas must be nonnegative" -}}
{{- end -}}
{{- $n -}}
{{- end -}}
{{- end -}}

{{/*
Release-qualified name of an operand hook surface's resources (ServiceAccount
/ ClusterRole / ClusterRoleBinding / ConfigMap / hook Jobs), parameterized by
.family (e.g. "operator-configs", "dashboard-config", "mlflow").
Collision-resistant across release namespaces, mirroring the replicaSurface
naming.
*/}}
{{- define "openshift-ai.hookSurface.fullname" -}}
{{- $base := printf "%s-%s" .root.Release.Name .family -}}
{{- $hash := sha256sum (printf "%s/%s" .root.Release.Namespace .root.Release.Name) | trunc 8 -}}
{{- printf "%s-%s" (trimSuffix "-" ($base | trunc 54)) $hash -}}
{{- end -}}

{{/*
Chart labels for the operand hook surface resources.
*/}}
{{- define "openshift-ai.hookSurface.labels" -}}
app.kubernetes.io/name: openshift-ai
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
The chart-managed OdhDashboardConfig spec as JSON: the notebookController
block always renders, and the dashboardConfig/templateDisablement/
templateOrder passthrough blocks render only when set (matching the
pre-hook release manifest's `with` semantics, where empty maps are omitted).
*/}}
{{- define "openshift-ai.dashboardConfig.spec" -}}
{{- $spec := dict "notebookController" (dict
      "enabled" .Values.showJupyterInEnabledApplications
      "notebookNamespace" "rhods-notebooks"
      "pvcSize" .Values.defaultWorkbenchPvcSize) -}}
{{- with .Values.dashboardConfig -}}
{{- $_ := set $spec "dashboardConfig" . -}}
{{- end -}}
{{- with .Values.templateDisablement -}}
{{- $_ := set $spec "templateDisablement" . -}}
{{- end -}}
{{- with .Values.templateOrder -}}
{{- $_ := set $spec "templateOrder" . -}}
{{- end -}}
{{- $spec | toJson -}}
{{- end -}}

{{/*
Full OdhDashboardConfig creation payload as JSON, carrying the chart-created
proof annotation the pre-delete hook requires before it deletes the object.
*/}}
{{- define "openshift-ai.dashboardConfig.object" -}}
{{- $object := dict
      "apiVersion" "opendatahub.io/v1alpha"
      "kind" "OdhDashboardConfig"
      "metadata" (dict
        "name" "odh-dashboard-config"
        "namespace" "redhat-ods-applications"
        "labels" (dict
          "app.kubernetes.io/part-of" "rhods-dashboard"
          "app.opendatahub.io/rhods-dashboard" "true")
        "annotations" (dict "openshift-ai/chart-created" "true"))
      "spec" (include "openshift-ai.dashboardConfig.spec" . | fromJson) -}}
{{- $object | toJson -}}
{{- end -}}

{{/*
Full MLflow creation payload as JSON with the chart-created proof
annotation. The spec is the mlflow.spec passthrough; an unset spec renders a
spec-less object (matching the pre-hook release manifest's `with` semantics).
*/}}
{{- define "openshift-ai.mlflow.object" -}}
{{- $object := dict
      "apiVersion" "mlflow.opendatahub.io/v1"
      "kind" "MLflow"
      "metadata" (dict
        "name" "mlflow"
        "namespace" "redhat-ods-applications"
        "annotations" (dict "openshift-ai/chart-created" "true")) -}}
{{- with .Values.mlflow.spec -}}
{{- $_ := set $object "spec" . -}}
{{- end -}}
{{- $object | toJson -}}
{{- end -}}

{{/*
Validates enableUserTelemetry as a boolean. The segment-key payload
stringifies the value, so a null renders a literal "<nil>" and any other
non-boolean renders non-boolean text into the ConfigMap patch; an explicit
null also deletes the values.yaml default, so it fails rather than silently
falling back.
*/}}
{{- define "openshift-ai.enableUserTelemetry.validated" -}}
{{- $v := .Values.enableUserTelemetry -}}
{{- if not (kindIs "bool" $v) -}}
{{- fail (printf "enableUserTelemetry must be a boolean (got %s) — set it to true or false; an explicit null removes the default and cannot drive the segment-key telemetry toggle" (kindOf $v)) -}}
{{- end -}}
{{- $v -}}
{{- end -}}

{{/*
The identity of the DataScienceCluster this chart renders, as a JSON object:
every surface that names the object — the release manifest, the readiness
wait hook (RBAC, Job env, and script contract), and the NOTES lookup —
derives from this one definition.
*/}}
{{- define "openshift-ai.dsc.identity" -}}
{{- dict "apiVersion" "datasciencecluster.opendatahub.io/v2" "kind" "DataScienceCluster"
      "group" "datasciencecluster.opendatahub.io" "plural" "datascienceclusters"
      "name" "default-dsc" | toJson -}}
{{- end -}}

{{/*
Render-time composition check between a hook surface and the
DataScienceCluster component that owns the surface's custom resource
definitions: a component explicitly set to anything but Managed never
establishes its CRDs, so a waiting hook Job burns its full wait budget and
fails the install. Conservative — only an explicitly configured component
entry fails (the components tree may describe a DataScienceCluster the chart
does not render, and an absent entry carries no explicit disablement).
Expects a dict with root (chart context), component (the components map key)
and surface (the enabled values surface to name in the diagnostic).
*/}}
{{- define "openshift-ai.dscComponent.validated" -}}
{{- $dsc := .root.Values.dataScienceCluster | default dict -}}
{{- $components := dig "components" dict $dsc -}}
{{- if and (dig "create" true $dsc) (hasKey $components .component) -}}
{{- $component := get $components .component -}}
{{- $state := dig "managementState" "" $component -}}
{{- if ne $state "Managed" -}}
{{- fail (printf "dataScienceCluster.components.%s.managementState is %q but the %s surface is enabled — the component's custom resource definitions never establish and the hook Job burns its full wait budget failing the install; set the component to Managed or disable the surface" .component $state .surface) -}}
{{- end -}}
{{- end -}}
{{- end -}}
