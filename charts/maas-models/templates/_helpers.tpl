{{/*
Chart labels shared by both surfaces (the MaasTenantConfig hook resources and
the LLMInferenceServiceConfig preset).
*/}}
{{- define "maas-models.labels" -}}
app.kubernetes.io/name: maas-models
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
Name of the MaasTenantConfig hook's ServiceAccount / Role / RoleBinding /
ConfigMap / Job. All of these are namespace-scoped resources, so the release
name alone qualifies them within the shared product namespace the release
runs in.
*/}}
{{- define "maas-models.tenantConfig.fullname" -}}
{{- printf "%s-maas-tenant-config" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Validates the maasTenantConfig block for hook rendering: spec must be a
non-empty map (explicit user-supplied merge-patch content — nil, scalars and
lists are rejected rather than silently no-op'ed or wiping the spec), the
target namespace a non-empty string, and the wait timeout a positive integer
suitable for a Kubernetes activeDeadlineSeconds (int32).
*/}}
{{- define "maas-models.tenantConfig.validated" -}}
{{- $cfg := .Values.maasTenantConfig -}}
{{- $spec := dig "spec" nil $cfg -}}
{{- if not (kindIs "map" $spec) -}}
{{- fail (printf "maasTenantConfig.spec must be a map (got %s) — an empty or non-map spec cannot configure the default-tenant object" (kindOf $spec)) -}}
{{- end -}}
{{- if eq (len $spec) 0 -}}
{{- fail "maasTenantConfig.spec must be a non-empty map when enabled — enabling without values cannot configure the default-tenant object" -}}
{{- end -}}
{{- $ns := dig "namespace" "" $cfg -}}
{{- if not (kindIs "string" $ns) -}}
{{- fail (printf "maasTenantConfig.namespace must be a string (got %s)" (kindOf $ns)) -}}
{{- end -}}
{{- if eq (trim $ns) "" -}}
{{- fail "maasTenantConfig.namespace must be a non-empty string — the Role and RoleBinding must name the namespace holding MaasTenantConfig/default-tenant" -}}
{{- end -}}
{{- $w := dig "waitTimeoutSeconds" nil $cfg -}}
{{- if kindIs "invalid" $w -}}
{{- fail "maasTenantConfig.waitTimeoutSeconds is required — a missing wait timeout cannot bound the job" -}}
{{- end -}}
{{- if kindIs "bool" $w -}}
{{- fail "maasTenantConfig.waitTimeoutSeconds must be an integer (got bool)" -}}
{{- end -}}
{{- if not (or (kindIs "int" $w) (and (kindIs "float64" $w) (eq $w (mulf (floor $w) 1.0)))) -}}
{{- fail (printf "maasTenantConfig.waitTimeoutSeconds must be an integer (got %s)" (kindOf $w)) -}}
{{- end -}}
{{- $n := int $w -}}
{{- if le $n 0 -}}
{{- fail (printf "maasTenantConfig.waitTimeoutSeconds must be positive (got %v)" $w) -}}
{{- end -}}
{{- if gt $n 2147483647 -}}
{{- fail (printf "maasTenantConfig.waitTimeoutSeconds exceeds the int32 range (got %v)" $w) -}}
{{- end -}}
{{- end -}}
