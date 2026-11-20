{{/*
Expand the name of the chart.
*/}}
{{- define "keycloak.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "keycloak.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "keycloak.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "keycloak.labels" -}}
helm.sh/chart: {{ include "keycloak.chart" . }}
{{ include "keycloak.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "keycloak.selectorLabels" -}}
app.kubernetes.io/name: {{ include "keycloak.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Render a realm client entry string value through tpl against the chart
context, so client-spec strings can reference global.oidc.* (e.g.
`'{{ .Values.global.oidc.secret }}'`). Plain strings pass through
unchanged. Realm map keys and client names are not templated — they stay
literal.
*/}}
{{- define "keycloak.oidc.tplValue" -}}
{{- tpl (toString .value) .root -}}
{{- end }}

{{/*
Render a boolean field with an effective default of true: nil (absent or
null values key) emits true, any other value emits verbatim — unlike the
`default` function, which treats an explicit false as empty and would
invert it.
*/}}
{{- define "keycloak.defaultTrue" -}}
{{- if kindIs "invalid" . -}}
true
{{- else -}}
{{ . }}
{{- end -}}
{{- end -}}

{{/*
Render-time validation for a realm's identity surface. The groups map is
the only group source, so every membership reference (generated.groups,
users.*.groups) must name a group in it, and every realm user must carry
a password: explicit users a `password` or `credentials`, generated users
`generated.password` when `generated.count > 0`. The groups map must be
the name-keyed map shape. A realm that would import with a dangling group
reference or a passwordless user fails the render with an actionable
message instead.
*/}}
{{- define "keycloak.realm.validate" -}}
{{- $name := .name }}
{{- $realm := .realm }}
{{- $generated := $realm.generated | default dict }}
{{- $generatedGroups := .generatedGroups }}
{{- $groups := $realm.groups | default dict }}
{{- if not (kindIs "map" $groups) }}
{{- fail (printf "realm %s: groups must be a name-keyed map (groups.<name>: {optional GroupRepresentation}) — the old list format is no longer supported; convert each list entry to a map key of its group name" $name) }}
{{- end }}
{{- if gt (int ($generated.count | default 0)) 0 }}
{{- if not $generated.password }}
{{- fail (printf "realm %s: generated.password is required when generated.count > 0" $name) }}
{{- end }}
{{- range $gname := $generatedGroups }}
{{- if not (hasKey $groups $gname) }}
{{- fail (printf "realm %s: generated users reference group %q, which the realm's groups map does not define — add groups.%s to the realm, or set generated.groups: []" $name $gname $gname) }}
{{- end }}
{{- end }}
{{- end }}
{{- range $username, $user := ($realm.users | default dict) }}
{{- if not (or $user.password $user.credentials) }}
{{- fail (printf "realm %s: user %q has no password or credentials — set users.%s.password (or provide users.%s.credentials)" $name $username $username $username) }}
{{- end }}
{{- range $gname := (default list $user.groups) }}
{{- if not (hasKey $groups $gname) }}
{{- fail (printf "realm %s: user %q references group %q, which the realm's groups map does not define — add groups.%s to the realm, or remove the membership" $name $username $gname $gname) }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Full name of the postgres-cluster dependency's Cluster, replicating the
postgres-cluster chart's fullname derivation against the dependency's values
(subchart templates cannot be invoked with a subchart context). This is the
authoritative statement of the cross-chart naming contract: the default
bootstrap creates the `app` database owned by `app` with credentials in a
`<fullname>-app` Secret, and the Keycloak CR consumes the read-write service
at `<fullname>-rw`.
*/}}
{{- define "keycloak.pg.fullname" -}}
{{- $pg := index .Values "postgres" | default dict -}}
{{- if $pg.fullnameOverride -}}
{{- $pg.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default "postgres-cluster" $pg.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}
