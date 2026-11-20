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
The chart-rendered standard client-scope set: the scopes the conventional
realm default set (acr, basic, email, groups, profile, roles,
service_account, web-origins) references, carrying standard mapper shapes
per upstream Keycloak 26.2 (services/src/main/java/org/keycloak/protocol/oidc/OIDCLoginProtocolFactory.java
and the mapper classes it wires). The profile scope renders the four
load-bearing mappers of upstream's 14-mapper set (username, given name,
family name, full name); every other scope renders upstream's full mapper
set. The RHBK operator's import path creates
NO built-in client scopes, so without these definitions every conventional
defaultClientScopes entry but `groups` would silently drop and strip the
claims it carries (preferred_username, email, sub). The `groups` scope is
the chart's own group-membership claim scope, not an upstream scope.
Consumer clientScopes of the same name win — the chart fills only the
names the consumer does not define. Rendered as a JSON array.
*/}}
{{- define "keycloak.standardClientScopes" -}}
{{- list
  (dict
    "name" "groups"
    "description" "Group membership claim for OpenShift groups sync"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "false"
      "include.in.token.scope" "false")
    "protocolMappers" (list (dict
      "name" "groups"
      "protocol" "openid-connect"
      "protocolMapper" "oidc-group-membership-mapper"
      "consentRequired" false
      "config" (dict
        "claim.name" "groups"
        "full.path" "false"
        "multivalued" "true"
        "access.token.claim" "true"
        "id.token.claim" "true"
        "userinfo.token.claim" "true"
        "introspection.token.claim" "true"))))
  (dict
    "name" "profile"
    "description" "OpenID Connect built-in scope: profile"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "true"
      "include.in.token.scope" "true")
    "protocolMappers" (list
      (dict
        "name" "username"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-attribute-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "username"
          "claim.name" "preferred_username"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "given name"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-attribute-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "firstName"
          "claim.name" "given_name"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "family name"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-attribute-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "lastName"
          "claim.name" "family_name"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "full name"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-full-name-mapper"
        "consentRequired" false
        "config" (dict
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))))
  (dict
    "name" "email"
    "description" "OpenID Connect built-in scope: email"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "true"
      "include.in.token.scope" "true")
    "protocolMappers" (list
      (dict
        "name" "email"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-attribute-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "email"
          "claim.name" "email"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "email verified"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-property-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "emailVerified"
          "claim.name" "email_verified"
          "jsonType.label" "boolean"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "userinfo.token.claim" "true"
          "introspection.token.claim" "true"))))
  (dict
    "name" "basic"
    "description" "OpenID Connect scope for add all basic claims to the token"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "false"
      "include.in.token.scope" "false")
    "protocolMappers" (list
      (dict
        "name" "auth_time"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usersessionmodel-note-mapper"
        "consentRequired" false
        "config" (dict
          "user.session.note" "AUTH_TIME"
          "claim.name" "auth_time"
          "jsonType.label" "long"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "sub"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-sub-mapper"
        "consentRequired" false
        "config" (dict
          "access.token.claim" "true"
          "introspection.token.claim" "true"))))
  (dict
    "name" "acr"
    "description" "OpenID Connect scope for add acr (authentication context class reference) to the token"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "false"
      "include.in.token.scope" "false")
    "protocolMappers" (list (dict
      "name" "acr loa level"
      "protocol" "openid-connect"
      "protocolMapper" "oidc-acr-mapper"
      "consentRequired" false
      "config" (dict
        "access.token.claim" "true"
        "id.token.claim" "true"
        "introspection.token.claim" "true"))))
  (dict
    "name" "roles"
    "description" "OpenID Connect scope for add user roles to the access token"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "true"
      "include.in.token.scope" "false")
    "protocolMappers" (list
      (dict
        "name" "realm roles"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-realm-role-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "foo"
          "claim.name" "realm_access.roles"
          "jsonType.label" "String"
          "multivalued" "true"
          "access.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "client roles"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usermodel-client-role-mapper"
        "consentRequired" false
        "config" (dict
          "user.attribute" "foo"
          "claim.name" "resource_access.${client_id}.roles"
          "jsonType.label" "String"
          "multivalued" "true"
          "access.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "audience resolve"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-audience-resolve-mapper"
        "consentRequired" false
        "config" (dict
          "access.token.claim" "true"
          "introspection.token.claim" "true"))))
  (dict
    "name" "service_account"
    "description" "Specific scope for a client enabled for service accounts"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "false"
      "include.in.token.scope" "false")
    "protocolMappers" (list
      (dict
        "name" "Client ID"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usersessionmodel-note-mapper"
        "consentRequired" false
        "config" (dict
          "user.session.note" "clientId"
          "claim.name" "client_id"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "Client Host"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usersessionmodel-note-mapper"
        "consentRequired" false
        "config" (dict
          "user.session.note" "clientHost"
          "claim.name" "clientHost"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "introspection.token.claim" "true"))
      (dict
        "name" "Client IP Address"
        "protocol" "openid-connect"
        "protocolMapper" "oidc-usersessionmodel-note-mapper"
        "consentRequired" false
        "config" (dict
          "user.session.note" "clientAddress"
          "claim.name" "clientAddress"
          "jsonType.label" "String"
          "access.token.claim" "true"
          "id.token.claim" "true"
          "introspection.token.claim" "true"))))
  (dict
    "name" "web-origins"
    "description" "OpenID Connect scope for add allowed web origins to the access token"
    "protocol" "openid-connect"
    "attributes" (dict
      "display.on.consent.screen" "false"
      "include.in.token.scope" "false")
    "protocolMappers" (list (dict
      "name" "allowed web origins"
      "protocol" "openid-connect"
      "protocolMapper" "oidc-allowed-origins-mapper"
      "consentRequired" false
      "config" (dict
        "access.token.claim" "true"
        "introspection.token.claim" "true"))))
| toJson -}}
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
