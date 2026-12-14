{{/*
Expand the chart name and version as used by the chart label.
*/}}
{{- define "llmisvc.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Standard labels; takes {root, name} so per-model objects can carry the
model name while chart-level objects carry the chart name.
*/}}
{{- define "llmisvc.labels" -}}
{{- $root := .root -}}
{{- $name := .name -}}
helm.sh/chart: {{ include "llmisvc.chart" $root }}
app.kubernetes.io/name: {{ $name }}
app.kubernetes.io/instance: {{ $root.Release.Name }}
{{- if $root.Chart.AppVersion }}
app.kubernetes.io/version: {{ $root.Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ $root.Release.Service }}
{{- end }}

{{/*
Per-model render-time validation: name and served model identity, routing
enum, the replicas/scaling mutual exclusion, and the maasModelRef/routing
coherence rule. Takes {index, model}.
*/}}
{{- define "llmisvc.models.validated" -}}
{{- $model := .model -}}
{{- $index := .index -}}
{{- if not $model.name -}}
{{- fail (printf "models[%d].name is required — the LLMInferenceService and its MaaSModelRef are named from it" $index) -}}
{{- end -}}
{{- with $model.model -}}
{{- if not .name -}}
{{- fail (printf "models[%d].model.name is required — spec.model.name identifies the served model" $index) -}}
{{- end -}}
{{- if not .uri -}}
{{- fail (printf "models[%d].model.uri is required — spec.model.uri is mandatory in the LLMInferenceService schema" $index) -}}
{{- end -}}
{{- else -}}
{{- fail (printf "models[%d].model is required — spec.model carries the served model's name and uri" $index) -}}
{{- end -}}
{{- $routing := "inference" -}}
{{- with $model.routing -}}
{{- $routing = . -}}
{{- end -}}
{{- if and (ne $routing "maas") (ne $routing "inference") -}}
{{- fail (printf "models[%d].routing must be \"maas\" or \"inference\" (got %q)" $index $routing) -}}
{{- end -}}
{{- if and (hasKey $model "replicas") (hasKey $model "scaling") -}}
{{- fail (printf "models[%d] sets both replicas and scaling — fixed replicas and autoscaling are mutually exclusive" $index) -}}
{{- end -}}
{{- if and $model.maasModelRef (ne $routing "maas") -}}
{{- fail (printf "models[%d].maasModelRef requires routing: maas — a MaaSModelRef targets a model served through the maas-default-gateway" $index) -}}
{{- end -}}
{{- end }}
