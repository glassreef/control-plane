{{- define "glassreef-stack.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{ .Values.secrets.existingSecret }}
{{- else -}}
{{ .Release.Name }}-secrets
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.keycloakPublicUrl" -}}
{{- if .Values.keycloak.publicUrl -}}
{{ .Values.keycloak.publicUrl | trimSuffix "/" }}
{{- else -}}
{{ .Values.global.publicScheme }}://{{ .Values.global.publicHost }}:{{ .Values.keycloak.port }}
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.controlPlanePublicUrl" -}}
{{- if .Values.controlPlane.publicUrl -}}
{{ .Values.controlPlane.publicUrl | trimSuffix "/" }}
{{- else -}}
{{ .Values.global.publicScheme }}://{{ .Values.global.publicHost }}:{{ .Values.controlPlane.port }}
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.gatewayPublicUrl" -}}
{{- if .Values.agentgateway.publicUrl -}}
{{ .Values.agentgateway.publicUrl | trimSuffix "/" }}
{{- else -}}
{{ .Values.global.publicScheme }}://{{ .Values.global.publicHost }}:{{ .Values.agentgateway.port }}
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.reefWebPublicUrl" -}}
{{- if .Values.reefWeb.publicUrl -}}
{{ .Values.reefWeb.publicUrl | trimSuffix "/" }}
{{- else -}}
{{ .Values.global.publicScheme }}://{{ .Values.global.publicHost }}:{{ .Values.reefWeb.port }}
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.oidcIssuer" -}}
{{- if .Values.controlPlane.oidcIssuer -}}
{{ .Values.controlPlane.oidcIssuer | trimSuffix "/" }}
{{- else -}}
{{ include "glassreef-stack.keycloakPublicUrl" . }}/realms/glassreef
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.oidcInternalIssuer" -}}
{{- if .Values.controlPlane.oidcInternalIssuer -}}
{{ .Values.controlPlane.oidcInternalIssuer | trimSuffix "/" }}
{{- else if .Values.keycloak.enabled -}}
http://keycloak:{{ .Values.keycloak.port }}/realms/glassreef
{{- else -}}
{{ include "glassreef-stack.oidcIssuer" . }}
{{- end -}}
{{- end -}}

{{- define "glassreef-stack.oidcJwksUrl" -}}
{{- if .Values.controlPlane.oidcJwksUrl -}}
{{ .Values.controlPlane.oidcJwksUrl }}
{{- else if .Values.keycloak.enabled -}}
http://keycloak:{{ .Values.keycloak.port }}/realms/glassreef/protocol/openid-connect/certs
{{- else -}}
{{ include "glassreef-stack.oidcIssuer" . }}/.well-known/jwks.json
{{- end -}}
{{- end -}}
