#!/bin/bash

set -ex

{{- $operator := index . 0 }}
{{- $config := index . 1 }}
{{- $opNamespace := index . 2 }}
{{- $explicitCSVs := $config.approveCSVs | default list }}
{{- $manualInstall := eq ($config.installPlanApproval | default "Automatic") "Manual" }}
{{- if $manualInstall }}
{{- $explicitCSVs = append $explicitCSVs $config.startingCSV }}
{{- end }}

explicit_csvs=({{ join " " $explicitCSVs }})

function operator_installed {
  if (( ${#explicit_csvs[@]} > 0 )); then
    for csv_name in "${explicit_csvs[@]}"; do
      if [ "$(oc get csv "$csv_name" -ojson | jq -r .status.phase)" != "Succeeded" ]; then
        return 1
      fi
    done
    return 0
  fi
  local -a found_csvs
  found_csvs=(
    $(oc get csv -l operators.coreos.com/{{ $operator }}.{{ $opNamespace }} \
      -ojsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
  )
  if (( ${#found_csvs[@]} == 0 )); then
    return 1
  fi
  for csv_name in "${found_csvs[@]}"; do
    if [ "$(oc get csv "$csv_name" -ojson | jq -r .status.phase)" != "Succeeded" ]; then
      return 1
    fi
  done
  return 0
}


while ! operator_installed; do
  sleep 5
done
