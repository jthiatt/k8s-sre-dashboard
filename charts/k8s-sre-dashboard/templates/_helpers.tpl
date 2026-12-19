{{- define "sre.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sre.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{ include "sre.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "sre.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "sre.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}{{ .Values.serviceAccount.name | default (include "sre.fullname" .) }}{{- else -}}{{ .Values.serviceAccount.name | default "default" }}{{- end -}}
{{- end -}}

{{/* The Secret the tokens come from: the user's, or the chart's when an inline token is set; empty if neither. */}}
{{- define "sre.secretName" -}}
{{- if .Values.existingSecret -}}{{ .Values.existingSecret }}{{- else if or .Values.github.token .Values.splunk.apiToken (.Values.argocd | default dict).token -}}{{ include "sre.fullname" . }}{{- end -}}
{{- end -}}

{{/* RUNBOOKS_DIR: built-in, then ConfigMap, then git-sync; later directories win on the same file name. */}}
{{- define "sre.runbooksDir" -}}
{{- $dirs := list -}}
{{- if .Values.runbooks.builtin }}{{ $dirs = append $dirs "/app/runbooks" }}{{ end -}}
{{- if or .Values.runbooks.files .Values.runbooks.existingConfigMap }}{{ $dirs = append $dirs "/runbooks/configmap" }}{{ end -}}
{{- if .Values.runbooks.gitSync.enabled }}{{ $dirs = append $dirs (printf "/runbooks/git/root/current/%s" .Values.runbooks.gitSync.subPath | trimSuffix "/") }}{{ end -}}
{{- join ":" $dirs -}}
{{- end -}}
