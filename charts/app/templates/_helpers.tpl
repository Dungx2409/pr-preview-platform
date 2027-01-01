{{/*
Expand the name of the chart.
*/}}
{{- define "app.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "app.fullname" -}}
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
Create a default fully qualified postgres name.
*/}}
{{- define "app.postgresFullname" -}}
{{- printf "%s-postgres" (include "app.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Generate a deterministic per-release postgres password when none is provided.
Deriving from the release name keeps it stable across Argo CD re-syncs (no
password churn) while avoiding a shared hardcoded default.
*/}}
{{- define "app.postgresPassword" -}}
{{- .Values.postgres.password | default (printf "%s" .Release.Name | sha256sum | trunc 16) -}}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "app.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "app.labels" -}}
helm.sh/chart: {{ include "app.chart" . }}
{{ include "app.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- if .Values.pr.number }}
pr: {{ .Values.pr.number | quote }}
{{ (get (.Values.repo | default dict) "label") | default "preview" }}: "true"
{{- end }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "app.selectorLabels" -}}
app.kubernetes.io/name: {{ include "app.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "app.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "app.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Create a default fully qualified configmap name.
*/}}
{{- define "app.configMapName" -}}
{{- printf "%s-config" (include "app.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end }}

{{/*
Return "true" when Argo CD sync-wave annotations should be rendered.
*/}}
{{- define "app.syncWavesEnabled" -}}
{{- $syncWaves := .Values.syncWaves | default dict -}}
{{- $hooks := .Values.hooks | default dict -}}
{{- $migration := $hooks.migration | default dict -}}
{{- if or $syncWaves.enabled $migration.enabled -}}true{{- end -}}
{{- end }}

{{/*
Render an Argo CD sync-wave annotation line when sync waves are enabled.
Expects [root, waveStr].
*/}}
{{- define "app.syncWaveAnnotation" -}}
{{- $root := index . 0 -}}
{{- $wave := index . 1 -}}
{{- if eq (include "app.syncWavesEnabled" $root) "true" -}}
argocd.argoproj.io/sync-wave: {{ $wave | quote }}
{{- end -}}
{{- end }}

{{/*
Resolve a service image reference.
Expects [root, svc]. Precedence: svc.digest -> svc.tag -> image.digest -> image.tag.
*/}}
{{- define "app.serviceImageRef" -}}
{{- $root := index . 0 -}}
{{- $svc := index . 1 -}}
{{- $image := $root.Values.image | default dict -}}
{{- if $svc.digest -}}
{{- printf "%s@%s" $svc.image $svc.digest -}}
{{- else if $svc.tag -}}
{{- printf "%s:%s" $svc.image $svc.tag -}}
{{- else if $image.digest -}}
{{- printf "%s@%s" $svc.image $image.digest -}}
{{- else -}}
{{- printf "%s:%s" $svc.image $image.tag -}}
{{- end -}}
{{- end }}

{{/*
Resolve effective replica count for a service.
Expects [root, svc]. Uses svc.replicas when explicitly set (including 0).
*/}}
{{- define "app.serviceReplicas" -}}
{{- $root := index . 0 -}}
{{- $svc := index . 1 -}}
{{- if hasKey $svc "replicas" -}}
{{- $svc.replicas | int -}}
{{- else -}}
{{- $root.Values.replicaCount | int -}}
{{- end -}}
{{- end }}

{{/*
Render PostgreSQL environment variables for app workloads and migration jobs.
Standard vars match v1; envMapping == "split" appends DATABASE_HOST/PORT/NAME/USER/PASSWORD/SSL.
*/}}
{{- define "app.postgresEnvVars" -}}
{{- if .Values.postgres.enabled -}}
{{- $pgHost := include "app.postgresFullname" . -}}
{{- $secretName := .Values.postgres.existingSecret | default $pgHost -}}
- name: POSTGRES_USER
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_USER
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_PASSWORD
- name: POSTGRES_DB
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_DB
- name: DATABASE_URL
  value: "postgresql://$(POSTGRES_USER):$(POSTGRES_PASSWORD)@{{ $pgHost }}:{{ .Values.postgres.service.port }}/$(POSTGRES_DB)"
{{- if eq (.Values.postgres.envMapping | default "standard") "split" }}
- name: DATABASE_HOST
  value: {{ $pgHost | quote }}
- name: DATABASE_PORT
  value: {{ .Values.postgres.service.port | quote }}
- name: DATABASE_NAME
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_DB
- name: DATABASE_USER
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_USER
- name: DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $secretName }}
      key: POSTGRES_PASSWORD
- name: DATABASE_SSL
  value: "false"
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Normalized services list for multi-service or single-service (monolith) workloads.
Produces a list of service maps, each normalized to:
  name, image, port, healthcheck, buildDir, path.
Optional v2 per-service keys are carried through when explicitly set (non-null).
When .Values.services is absent/empty, derives one service from the legacy app block
for full backward compatibility.
*/}}
{{- define "app.services" -}}
{{- $services := list -}}
{{- $optionalKeys := list "digest" "tag" "paths" "replicas" "strategy" "probes" "resources" "env" "envFrom" "useConfigMap" "useExistingSecret" "extraVolumeMounts" "extraVolumes" "securityContext" "podSecurityContext" -}}
{{- if and .Values.services (gt (len .Values.services) 0) -}}
  {{- range .Values.services -}}
    {{- $raw := . -}}
    {{- $name := $raw.name -}}
    {{- $image := $raw.image -}}
    {{- $port := ($raw.port | default 8000) | int -}}
    {{- $healthcheck := $raw.healthcheck | default "/healthz" -}}
    {{- $buildDir := $raw.buildDir | default $name -}}
    {{- $path := $raw.path | default "/" -}}
    {{- $svc := dict "name" $name "image" $image "port" $port "healthcheck" $healthcheck "buildDir" $buildDir "path" $path -}}
    {{- range $k := $optionalKeys -}}
      {{- if hasKey $raw $k -}}
        {{- $v := index $raw $k -}}
        {{- if not (kindIs "invalid" $v) -}}
          {{- $_ := set $svc $k $v -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
    {{- $services = append $services $svc -}}
  {{- end -}}
{{- else -}}
  {{- $app := .Values.app | default dict -}}
  {{- $appName := (get $app "name") | default "demo-app" -}}
  {{- $appImage := (get $app "image") | default (get (.Values.image | default dict) "repository") | default "ghcr.io/dungx2409/demo-app" -}}
  {{- $appPort := (get $app "port") | default (get (.Values.service | default dict) "targetPort") | default 8000 | int -}}
  {{- $appHealthcheck := (get $app "healthcheck") | default "/healthz" -}}
  {{- $appBuildDir := (get $app "buildDir") | default $appName -}}
  {{- $appPath := (get $app "path") | default "/" -}}
  {{- $svc := dict "name" $appName "image" $appImage "port" $appPort "healthcheck" $appHealthcheck "buildDir" $appBuildDir "path" $appPath -}}
  {{- $services = append $services $svc -}}
{{- end -}}
{{- toYaml $services -}}
{{- end }}

{{/*
Create a default fully qualified service name.
Accepts either:
  - dict with "root" (or "context") and "service" (service map or name string) or "name"
  - list with [root, service_map_or_name]
  - root context alone (falls back to app.fullname)
When .Values.services is absent/empty, returns app.fullname for backward compatibility.
When .Values.services is present, appends the service name to app.fullname.
*/}}
{{- define "app.serviceFullname" -}}
{{- $root := . -}}
{{- $svcName := "" -}}
{{- if kindIs "slice" . -}}
  {{- $root = index . 0 -}}
  {{- $s := index . 1 -}}
  {{- if kindIs "map" $s -}}
    {{- $svcName = $s.name -}}
  {{- else -}}
    {{- $svcName = printf "%s" $s -}}
  {{- end -}}
{{- else if kindIs "map" . -}}
  {{- if hasKey . "root" -}}
    {{- $root = .root -}}
  {{- else if hasKey . "context" -}}
    {{- $root = .context -}}
  {{- end -}}
  {{- if hasKey . "service" -}}
    {{- if kindIs "map" .service -}}
      {{- $svcName = .service.name -}}
    {{- else -}}
      {{- $svcName = printf "%s" .service -}}
    {{- end -}}
  {{- else if hasKey . "name" -}}
    {{- $svcName = .name -}}
  {{- else if hasKey . "serviceName" -}}
    {{- $svcName = .serviceName -}}
  {{- end -}}
{{- end -}}
{{- $base := include "app.fullname" $root -}}
{{- if not (and $root.Values.services (gt (len $root.Values.services) 0)) -}}
  {{- $base -}}
{{- else if or (not $svcName) (eq $svcName "app") -}}
  {{- $base -}}
{{- else -}}
  {{- printf "%s-%s" $base $svcName | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end }}

{{/*
Per-service selector labels.
When .Values.services is absent/empty, keeps component: app for backward compatibility.
When .Values.services is present, sets component: <service.name>.
*/}}
{{- define "app.serviceSelectorLabels" -}}
{{- $root := . -}}
{{- $svcName := "" -}}
{{- if kindIs "slice" . -}}
  {{- $root = index . 0 -}}
  {{- $s := index . 1 -}}
  {{- if kindIs "map" $s -}}
    {{- $svcName = $s.name -}}
  {{- else -}}
    {{- $svcName = printf "%s" $s -}}
  {{- end -}}
{{- else if kindIs "map" . -}}
  {{- if hasKey . "root" -}}
    {{- $root = .root -}}
  {{- else if hasKey . "context" -}}
    {{- $root = .context -}}
  {{- end -}}
  {{- if hasKey . "service" -}}
    {{- if kindIs "map" .service -}}
      {{- $svcName = .service.name -}}
    {{- else -}}
      {{- $svcName = printf "%s" .service -}}
    {{- end -}}
  {{- else if hasKey . "name" -}}
    {{- $svcName = .name -}}
  {{- else if hasKey . "serviceName" -}}
    {{- $svcName = .serviceName -}}
  {{- end -}}
{{- end -}}
{{ include "app.selectorLabels" $root }}
{{- if and $root.Values.services (gt (len $root.Values.services) 0) }}
app.kubernetes.io/component: {{ $svcName }}
{{- else }}
app.kubernetes.io/component: app
{{- end }}
{{- end }}

{{/*
Per-service common labels.
*/}}
{{- define "app.serviceLabels" -}}
{{- $root := . -}}
{{- $svcName := "" -}}
{{- if kindIs "slice" . -}}
  {{- $root = index . 0 -}}
  {{- $s := index . 1 -}}
  {{- if kindIs "map" $s -}}
    {{- $svcName = $s.name -}}
  {{- else -}}
    {{- $svcName = printf "%s" $s -}}
  {{- end -}}
{{- else if kindIs "map" . -}}
  {{- if hasKey . "root" -}}
    {{- $root = .root -}}
  {{- else if hasKey . "context" -}}
    {{- $root = .context -}}
  {{- end -}}
  {{- if hasKey . "service" -}}
    {{- if kindIs "map" .service -}}
      {{- $svcName = .service.name -}}
    {{- else -}}
      {{- $svcName = printf "%s" .service -}}
    {{- end -}}
  {{- else if hasKey . "name" -}}
    {{- $svcName = .name -}}
  {{- else if hasKey . "serviceName" -}}
    {{- $svcName = .serviceName -}}
  {{- end -}}
{{- end -}}
{{ include "app.labels" $root }}
{{- if and $root.Values.services (gt (len $root.Values.services) 0) }}
app.kubernetes.io/component: {{ $svcName }}
{{- else }}
app.kubernetes.io/component: app
{{- end }}
{{- end }}
