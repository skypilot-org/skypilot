{{- define "skypilot.checkResources" -}}
{{- $cpu := .Values.apiService.resources.requests.cpu | default "0" -}}
{{- $memory := .Values.apiService.resources.requests.memory | default "0" -}}

{{- /* Convert CPU to numeric value */ -}}
{{- $cpuNum := 0.0 -}}
{{- if kindIs "string" $cpu -}}
  {{- if hasSuffix "m" $cpu -}}
    {{- $cpuNum = float64 (divf (trimSuffix "m" $cpu | atoi) 1000) -}}
  {{- else -}}
    {{- $cpuNum = float64 ($cpu | atoi) -}}
  {{- end -}}
{{- else -}}
  {{- $cpuNum = float64 $cpu -}}
{{- end -}}

{{- /* Convert memory to Gi */ -}}
{{- $memNum := 0.0 -}}
{{- if hasSuffix "Gi" $memory -}}
  {{- $memNum = float64 (trimSuffix "Gi" $memory | atoi) -}}
{{- else if hasSuffix "Mi" $memory -}}
  {{- $memNum = float64 (divf (trimSuffix "Mi" $memory | atoi) 1024) -}}
{{- else if hasSuffix "G" $memory -}}
  {{- $memNum = float64 ($memory | trimSuffix "G" | atoi) -}}
{{- else if hasSuffix "M" $memory -}}
  {{- $memNum = float64 (divf (trimSuffix "M" $memory | atoi) 1024) -}}
{{- end -}}

{{- if or (lt $cpuNum 4.0) (lt $memNum 8.0) -}}
{{/* TODO(aylei): add a reference to the tuning guide once complete */}}
  {{- fail "Error\nDeploying a SkyPilot API server requires at least 4 CPU cores and 8 GiB memory. You can either:\n1. Change `--set apiService.resources.requests.cpu` and `--set apiService.resources.requests.memory` to meet the requirements or unset them to use defaults\n2. add `--set apiService.skipResourceCheck=true` in command args to bypass this check (not recommended for production)\nto resolve this issue and then try again." -}}
{{- end -}}

{{- end -}}

{{/*
Resolve the image name, overriding the registry when global.imageRegistry is set.
Usage: {{ include "common.image" (dict "root" . "image" "repo/name:tag") }}
*/}}
{{- define "common.image" -}}
{{- $image := default "" .image -}}
{{- $registry := default "" .root.Values.global.imageRegistry -}}
{{- if $registry -}}
  {{- $imagePath := trimPrefix "/" $image -}}
  {{- $parts := splitList "/" $imagePath -}}
  {{- if gt (len $parts) 1 -}}
    {{- $first := index $parts 0 -}}
    {{- if or (contains "." $first) (contains ":" $first) (eq $first "localhost") -}}
      {{- $imagePath = join "/" (slice $parts 1) -}}
    {{- end -}}
  {{- end -}}
  {{- printf "%s/%s" (trimSuffix "/" $registry) $imagePath -}}
{{- else -}}
  {{- $image -}}
{{- end -}}
{{- end -}}

{{/*
Pod scheduling aligned with apiService (nodeSelector, affinity, tolerations).
Applied to oauth2-proxy and bundled redis so they schedule like the API server
when umbrella charts set apiService.nodeSelector / tolerations / affinity.
*/}}
{{- define "skypilot.apiPodScheduling" -}}
{{- with .Values.apiService.nodeSelector }}
      nodeSelector:
        {{- toYaml . | nindent 8 }}
{{- end }}
{{- with .Values.apiService.affinity }}
      affinity:
        {{- toYaml . | nindent 8 }}
{{- end }}
{{- with .Values.apiService.tolerations }}
      tolerations:
        {{- toYaml . | nindent 8 }}
{{- end }}
{{- end -}}


{{/*
Check for apiService.config during upgrade and display warning
*/}}
{{- define "skypilot.checkUpgradeConfig" -}}
{{- if and .Release.IsUpgrade .Values.apiService.config -}}
WARNING: apiService.config is set during an upgrade operation, which will be IGNORED.

To update your SkyPilot config, follow the instructions in the upgrade guide:
https://docs.skypilot.co/en/latest/reference/api-server/api-server-admin-deploy.html#setting-the-skypilot-config
{{- end -}}
{{- end -}}

{{/*
Compute full release name with optional fullnameOverride.
*/}}
{{- define "skypilot.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use
*/}}
{{- define "skypilot.serviceAccountName" -}}
{{- if .Values.rbac.serviceAccountName -}}
{{ .Values.rbac.serviceAccountName }}
{{- else -}}
{{ include "skypilot.fullname" . }}-api-sa
{{- end -}}
{{- end -}}

{{/*
Create the namespace if not exist
*/}}
{{- define "skypilot.ensureNamespace" -}}
{{ if not (lookup "v1" "Namespace" "" .) }}
apiVersion: v1
kind: Namespace
metadata:
  name: {{ . }}
  annotations:
    {{/* Keep the namespace when uninstalling the chart, so that the deployed sky resources (if any) can still work even if the API server get uninstalled */ -}}
    helm.sh/resource-policy: keep
{{ end -}}
{{- end -}}

{{/* Whether to enable basic auth */}}
{{- define "skypilot.enableBasicAuthInAPIServer" -}}
{{- if and (not (index .Values.ingress "oauth2-proxy" "enabled")) .Values.apiService.enableUserManagement -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Get initial basic auth secret name */}}
{{- define "skypilot.initialBasicAuthSecretName" -}}
{{- if .Values.apiService.initialBasicAuthSecret -}}
{{ .Values.apiService.initialBasicAuthSecret }}
{{- else if .Values.apiService.initialBasicAuthCredentials -}}
{{ printf "%s-initial-basic-auth" (include "skypilot.fullname" .) }}
{{- else -}}
{{- /* Return empty string */ -}}
{{ "" }}
{{- end -}}
{{- end -}}

{{/* API server start arguments */}}
{{- define "skypilot.apiArgs" -}}
--deploy{{ if include "skypilot.enableBasicAuthInAPIServer" . | trim | eq "true" }} --enable-basic-auth{{ end }}{{ if .Values.apiService.host }} --host={{ .Values.apiService.host }}{{ end }}
{{- end -}}

{{- define "skypilot.oauth2ProxyURL" -}}
http://{{ include "skypilot.fullname" . }}-oauth2-proxy:4180
{{- end -}}

{{/* oauth2-proxy HTTP bind address; mirrors apiService.host address family so an
     IPv6 (e.g. "::") deployment binds a wildcard the pod's IPv6 network can reach. */}}
{{- define "skypilot.oauth2HttpAddress" -}}
{{- if and .Values.apiService.host (contains ":" .Values.apiService.host) -}}
[::]:4180
{{- else -}}
0.0.0.0:4180
{{- end -}}
{{- end -}}

{{- define "skypilot.ingressBasicAuthEnabled" -}}
{{- if and .Values.ingress.enabled (or .Values.ingress.authSecret .Values.ingress.authCredentials) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{- define "skypilot.ingressOAuthEnabled" -}}
{{- if and .Values.ingress.enabled (index .Values.ingress "oauth2-proxy" "enabled") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* OAuth2 Proxy enforced on the ingress this chart renders. Single source
     of truth for the ingress.yaml auth branches. */}}
{{- define "skypilot.oauth2AtIngress" -}}
{{- if and .Values.ingress.enabled (index .Values.ingress "oauth2-proxy" "enabled") (not .Values.auth.oauth.enabled) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{- define "skypilot.ingressOAuthGroupsEnabled" -}}
{{- if and (eq (include "skypilot.oauth2AtIngress" . | trim) "true") (regexMatch "(^|[[:space:]])groups([[:space:]]|$)" ((index .Values.ingress "oauth2-proxy" "scope") | default "")) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Basic auth enforced on the ingress this chart renders. */}}
{{- define "skypilot.basicAuthAtIngress" -}}
{{- if and .Values.ingress.enabled (ne (include "skypilot.oauth2AtIngress" . | trim) "true") (not .Values.auth.oauth.enabled) (ne (include "skypilot.enableBasicAuthInAPIServer" . | trim) "true") (or .Values.ingress.authSecret .Values.ingress.authCredentials) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Whether the ingress this chart renders enforces authentication (basic
     auth or oauth2-proxy), i.e., the API server should only accept requests
     that passed through it. */}}
{{- define "skypilot.ingressAuthEnabled" -}}
{{- if or (eq (include "skypilot.oauth2AtIngress" . | trim) "true") (eq (include "skypilot.basicAuthAtIngress" . | trim) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Strict boolean: true only for the boolean true or the string "true".
     Go templates treat the non-empty string "false" as true, which is what
     `--set x=false` produces when schema validation is skipped
     (--skip-schema-validation), so every check that decides whether the
     deployment is protected goes through this. */}}
{{- define "skypilot.isTrue" -}}
{{- if eq (toString .) "true" -}}true{{- else -}}false{{- end -}}
{{- end -}}

{{/* Refuse to render when a switch that decides how requests are
     authenticated is not a real boolean (or unset). values.schema.json
     already rejects these, but --skip-schema-validation bypasses it, and Go
     templates treat the string "false" as true. Without this, the gates
     (which use isTrue) and the templates that render the server config,
     Ingress and NetworkPolicy (which use plain truthiness) could read the
     same value differently: e.g. auth.externalProxy.enabled="false" with
     basic auth would pass every check but render a server config that trusts
     identity headers. Unset (null or missing, e.g. --reuse-values from an
     older chart) is allowed; each reader handles it. */}}
{{- define "skypilot.validateAuthBooleans" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $ingress := .Values.ingress | default dict -}}
{{- $api := .Values.apiService | default dict -}}
{{- $checks := list
  (list "auth.oauth.enabled" (index ($auth.oauth | default dict) "enabled"))
  (list "auth.externalProxy.enabled" (index ($auth.externalProxy | default dict) "enabled"))
  (list "auth.externalProxy.requireDirectAccessProtection" (index ($auth.externalProxy | default dict) "requireDirectAccessProtection"))
  (list "auth.providedExternally" $auth.providedExternally)
  (list "auth.allowUnauthenticated" $auth.allowUnauthenticated)
  (list "auth.serviceAccount.enabled" (index ($auth.serviceAccount | default dict) "enabled"))
  (list "auth.disableBasicAuthMiddleware" $auth.disableBasicAuthMiddleware)
  (list "networkPolicy.enabled" (index (.Values.networkPolicy | default dict) "enabled"))
  (list "ingress.enabled" $ingress.enabled)
  (list "ingress.upstreamAuthEnabled" $ingress.upstreamAuthEnabled)
  (list "ingress.oauth2-proxy.enabled" (index ((index $ingress "oauth2-proxy") | default dict) "enabled"))
  (list "ingress-nginx.enabled" (index ((index .Values "ingress-nginx") | default dict) "enabled"))
  (list "apiService.enableUserManagement" $api.enableUserManagement)
  (list "apiService.enableServiceAccounts" $api.enableServiceAccounts)
-}}
{{- range $checks -}}
{{- $v := index . 1 -}}
{{- if not (or (kindIs "invalid" $v) (kindIs "bool" $v)) -}}
{{- fail (printf "Error\n%s must be true or false, not the %s %q. A quoted value such as \"false\" counts as true in this chart's templates, so the authentication setup could differ from what you asked for. Use --set (not --set-string) or an unquoted YAML boolean." (index . 0) (kindOf $v) (toString $v)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Whether any authentication method is configured for the API server. */}}
{{- define "skypilot.apiServerAuthConfigured" -}}
{{- if or (eq (include "skypilot.ingressAuthEnabled" . | trim) "true") (eq (include "skypilot.enableBasicAuthInAPIServer" . | trim) "true") (eq (include "skypilot.isTrue" .Values.auth.oauth.enabled) "true") (eq (include "skypilot.isTrue" .Values.auth.externalProxy.enabled) "true") (eq (include "skypilot.isTrue" .Values.auth.providedExternally) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Refuse to deploy an API server without authentication unless the user
     explicitly opts in: an unauthenticated API server grants admin to
     anyone who can reach it (any pod in the cluster, and the internet via
     the default LoadBalancer). */}}
{{- define "skypilot.validateAuthConfigured" -}}
{{- if and (ne (include "skypilot.apiServerAuthConfigured" . | trim) "true") (ne (include "skypilot.isTrue" .Values.auth.allowUnauthenticated) "true") -}}
  {{- fail "Error\nNo authentication is configured for the SkyPilot API server. Without authentication, anyone who can reach it (any pod in the cluster, or anyone on the internet when the ingress LoadBalancer is public) gets full admin access.\nConfigure one of:\n  - ingress.authCredentials or ingress.authSecret (basic auth on the ingress)\n  - ingress.oauth2-proxy.enabled (OAuth2 Proxy on the ingress)\n  - auth.oauth.enabled (OAuth on the API server)\n  - auth.externalProxy.enabled (an external authenticating proxy in front of the API server)\n  - auth.providedExternally (authentication enforced by something outside this chart, e.g. an API server plugin)\nSee https://docs.skypilot.co/en/latest/reference/auth.html\nTo deploy without authentication anyway (e.g., a private test cluster), set auth.allowUnauthenticated=true." -}}
{{- end -}}
{{- end -}}

{{/* Basic auth on the ingress and no external identity proxy declared: no
     request can legitimately carry an identity header (neither
     X-Auth-Request-Email nor apiService.authUserHeaderName), so the API
     server must not trust one. A deployment with an identity proxy in front
     of the ingress declares it with auth.externalProxy. */}}
{{- define "skypilot.disableIdentityHeader" -}}
{{- if and (eq (include "skypilot.basicAuthAtIngress" . | trim) "true") (not .Values.auth.externalProxy.enabled) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Whether to mount the server config (~/.sky/.server.yaml). */}}
{{- define "skypilot.serverConfigEnabled" -}}
{{- if or .Values.auth.externalProxy.enabled (eq (include "skypilot.ingressOAuthEnabled" . | trim) "true") (eq (include "skypilot.disableIdentityHeader" . | trim) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Whether the ingress->API-server shared-secret check is active: auth is
     enforced at the ingress and the user did not opt out. */}}
{{- define "skypilot.upstreamAuthEnabled" -}}
{{- /* A missing or null value means on: `helm upgrade --reuse-values` from a
       chart version without this key replaces the new chart's defaults with
       the old release's values, which would otherwise silently disable the
       check. Only an explicit false turns it off. */ -}}
{{- $optIn := true -}}
{{- if and (hasKey .Values.ingress "upstreamAuthEnabled") (not (kindIs "invalid" .Values.ingress.upstreamAuthEnabled)) -}}
{{- $optIn = .Values.ingress.upstreamAuthEnabled -}}
{{- end -}}
{{- if and (include "skypilot.ingressAuthEnabled" . | trim | eq "true") $optIn -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Name of the Secret holding the ingress->API-server shared secret. */}}
{{- define "skypilot.upstreamSecretName" -}}
{{ include "skypilot.fullname" . }}-upstream-secret
{{- end -}}

{{/* The shared secret value the ingress presents to the API server.

     Resolution order:
     1. .Values.ingress.upstreamSecret, validated as alphanumeric (it is
        embedded in an nginx directive, where `$`, `"` or `;` would expand
        variables or break the config).
     2. Derived from the oauth2-proxy client secret when it is in values, so
        every render yields the same value without cluster access. This keeps
        GitOps (ArgoCD/Flux `helm template`) stable across syncs. Basic auth
        is deliberately NOT a derivation source: the htpasswd hash in
        ingress.authCredentials is often treated as low-sensitivity, and
        deriving from it would turn a leaked hash into direct admin access
        without cracking the password.
     3. The value stored in the existing Secret (stable across `helm
        upgrade`), or a newly generated random one. GitOps users who are not
        covered by (2) must set ingress.upstreamSecret.
     The result is memoized in .Values so every template file in one render
     (Ingress annotation, the Secret, the pod checksum) sees the same value;
     randAlphaNum is re-evaluated on every call. */}}
{{- define "skypilot.ingressUpstreamSecretValue" -}}
{{- $root := . -}}
{{- if not (hasKey $root.Values "_upstreamSecretMemo") -}}
{{- $val := "" -}}
{{- $explicit := $root.Values.ingress.upstreamSecret | default "" | toString -}}
{{- if $explicit -}}
{{- if not (regexMatch "^[A-Za-z0-9]{32,}$" $explicit) -}}
{{- fail "Error\ningress.upstreamSecret must be at least 32 characters of letters and digits only ([A-Za-z0-9]). It is embedded in the ingress nginx config, where characters such as $, \" or ; would be expanded or break the config." -}}
{{- end -}}
{{- $val = $explicit -}}
{{- else -}}
{{- $material := "" -}}
{{- if eq (include "skypilot.oauth2AtIngress" $root | trim) "true" -}}
{{- $oauth2 := index $root.Values.ingress "oauth2-proxy" -}}
{{- if and (not (index $oauth2 "client-details-from-secret")) (index $oauth2 "client-secret") -}}
{{- $material = printf "%s:%s" (index $oauth2 "client-id" | toString) (index $oauth2 "client-secret" | toString) -}}
{{- end -}}
{{- end -}}
{{- if $material -}}
{{- $val = sha256sum (printf "skypilot-upstream-auth/%s/%s/%s" $root.Release.Namespace $root.Release.Name $material) -}}
{{- else -}}
{{- $name := include "skypilot.upstreamSecretName" $root -}}
{{- $existing := lookup "v1" "Secret" $root.Release.Namespace $name | default dict -}}
{{- $stored := dig "data" "secret" "" $existing -}}
{{- $val = randAlphaNum 32 -}}
{{- if $stored -}}
{{- /* Only reuse a stored value that is still valid: it ends up in an nginx
       directive, so a hand-edited Secret must not inject into the config. */ -}}
{{- $decoded := $stored | b64dec -}}
{{- if regexMatch "^[A-Za-z0-9]{32,}$" $decoded -}}
{{- $val = $decoded -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $_ := set $root.Values "_upstreamSecretMemo" $val -}}
{{- end -}}
{{- index $root.Values "_upstreamSecretMemo" -}}
{{- end -}}

{{/* Whether the optional NetworkPolicy is enabled. `helm upgrade
     --reuse-values` from a chart version without this feature supplies only
     the old release's values, so the networkPolicy key can be missing: never
     dereference it directly. */}}
{{- define "skypilot.networkPolicyEnabled" -}}
{{- $np := .Values.networkPolicy | default dict -}}
{{- if eq (include "skypilot.isTrue" $np.enabled) "true" -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Whether an external authenticating proxy (auth.externalProxy) is
     configured to present a shared secret to the API server in the
     X-SkyPilot-Proxy-Auth header. Opt-in: with neither upstreamSecretName nor
     upstreamSecret set, nothing changes for external-proxy deployments. */}}
{{- define "skypilot.externalProxyUpstreamEnabled" -}}
{{- $ep := .Values.auth.externalProxy | default dict -}}
{{- if and $ep.enabled (or $ep.upstreamSecretName $ep.upstreamSecret) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Whether the API server enforces the trusted-proxy secret: either the
     chart's ingress presents it (ingress auth modes) or the user's external
     proxy does. The two are separate switches: in external-proxy mode the
     chart's Ingress must NOT inject the secret, or anyone who can reach the
     Ingress directly would bypass the external proxy. */}}
{{- define "skypilot.serverTrustedProxyCheckEnabled" -}}
{{- if or (eq (include "skypilot.upstreamAuthEnabled" . | trim) "true") (eq (include "skypilot.externalProxyUpstreamEnabled" . | trim) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* Name of the Secret the API server reads the trusted-proxy secret from:
     the user's own Secret (auth.externalProxy.upstreamSecretName, key
     "secret") or the chart-managed one. */}}
{{- define "skypilot.trustedProxySecretRefName" -}}
{{- $ep := .Values.auth.externalProxy | default dict -}}
{{- if and (eq (include "skypilot.externalProxyUpstreamEnabled" . | trim) "true") $ep.upstreamSecretName -}}
{{ $ep.upstreamSecretName }}
{{- else -}}
{{ include "skypilot.upstreamSecretName" . }}
{{- end -}}
{{- end -}}

{{/* Literal secret given in auth.externalProxy.upstreamSecret ("" when the
     user references their own Secret instead). */}}
{{- define "skypilot.externalProxyInlineSecret" -}}
{{- $ep := .Values.auth.externalProxy | default dict -}}
{{- if and (eq (include "skypilot.externalProxyUpstreamEnabled" . | trim) "true") (not $ep.upstreamSecretName) -}}
{{ $ep.upstreamSecret | default "" | toString }}
{{- end -}}
{{- end -}}

{{/* Whether the chart refuses auth.externalProxy without protection against
     direct access (a shared secret or a NetworkPolicy). An explicit
     requireDirectAccessProtection wins. Unset (null, or missing under
     `helm upgrade --reuse-values` from an older chart) means: refuse on a new
     install, only warn on an upgrade, so existing deployments keep upgrading
     while new ones start protected. Argo CD and `helm template` always render
     as an install, so existing deployments managed that way must set it. */}}
{{- define "skypilot.externalProxyRequireProtection" -}}
{{- $v := index (.Values.auth.externalProxy | default dict) "requireDirectAccessProtection" -}}
{{- if kindIs "invalid" $v -}}
{{- if .Release.IsInstall -}}true{{- else -}}false{{- end -}}
{{- else -}}
{{- include "skypilot.isTrue" $v -}}
{{- end -}}
{{- end -}}

{{/* Validate auth.externalProxy.upstreamSecret / upstreamSecretName. */}}
{{- define "skypilot.validateExternalProxyUpstream" -}}
{{- $ep := .Values.auth.externalProxy | default dict -}}
{{- if and (or $ep.upstreamSecretName $ep.upstreamSecret) (not $ep.enabled) -}}
{{- fail "Error\nauth.externalProxy.upstreamSecretName / upstreamSecret only apply when auth.externalProxy.enabled=true." -}}
{{- end -}}
{{- if and $ep.upstreamSecretName (not (regexMatch "^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$" ($ep.upstreamSecretName | toString))) -}}
{{- fail "Error\nauth.externalProxy.upstreamSecretName must be a valid Kubernetes Secret name (lowercase letters, digits, '-' and '.')." -}}
{{- end -}}
{{- if and $ep.upstreamSecretName $ep.upstreamSecret -}}
{{- fail "Error\nSet only one of auth.externalProxy.upstreamSecretName (a Secret you manage, key \"secret\") and auth.externalProxy.upstreamSecret (a literal value)." -}}
{{- end -}}
{{- if and $ep.upstreamSecret (not (regexMatch "^[A-Za-z0-9]{32,}$" ($ep.upstreamSecret | toString))) -}}
{{- fail "Error\nauth.externalProxy.upstreamSecret must be at least 32 characters of letters and digits only ([A-Za-z0-9]), so it can be pasted into any proxy configuration without quoting or variable-expansion surprises." -}}
{{- end -}}
{{- if and (eq (include "skypilot.isTrue" $ep.enabled) "true") (ne (include "skypilot.externalProxyUpstreamEnabled" . | trim) "true") (ne (include "skypilot.upstreamAuthEnabled" . | trim) "true") (ne (include "skypilot.networkPolicyEnabled" . | trim) "true") (eq (include "skypilot.externalProxyRequireProtection" . | trim) "true") -}}
{{- fail "Error\nauth.externalProxy is enabled, but nothing stops other pods in the cluster from connecting to the API server directly and bypassing your proxy. They could send any identity header.\nThis is refused on new installs when auth.externalProxy.requireDirectAccessProtection is unset, and on every install and upgrade when it is true. Argo CD and `helm template` render every sync as a new install. Choose one:\n  - auth.externalProxy.upstreamSecretName (a Secret you manage, key \"secret\") or auth.externalProxy.upstreamSecret: configure your proxy to send the same value in the X-SkyPilot-Proxy-Auth header; the API server then rejects requests without it\n  - networkPolicy.enabled=true: only your proxy can reach the API server (select it with networkPolicy.ingressController or networkPolicy.extraFrom); needs a CNI that enforces NetworkPolicy\n  - or set auth.externalProxy.requireDirectAccessProtection=false to deploy as is and accept the risk" -}}
{{- end -}}
{{- if and (eq (include "skypilot.externalProxyUpstreamEnabled" . | trim) "true") (eq (include "skypilot.upstreamAuthEnabled" . | trim) "true") -}}
{{- fail "Error\nauth.externalProxy.upstreamSecret(Name) cannot be combined with authentication enforced at this chart's ingress (basic auth or oauth2-proxy): that mode already has its own shared secret. Remove one of them." -}}
{{- end -}}
{{- end -}}

{{- define "skypilot.serviceAccountAuthEnabled" -}}
{{- if include "skypilot.ingressBasicAuthEnabled" . | trim | eq "true" -}}
false
{{- else if and .Values.auth .Values.auth.serviceAccount (ne .Values.auth.serviceAccount.enabled nil) -}}
{{- .Values.auth.serviceAccount.enabled -}}
{{- else -}}
{{- .Values.apiService.enableServiceAccounts -}}
{{- end -}}
{{- end -}}

{{/* Validate the oauth config */}}
{{- define "skypilot.validateOAuthConfig" -}}
{{- $authOAuthEnabled := .Values.auth.oauth.enabled -}}
{{- $ingressBasicAuthEnabled := include "skypilot.ingressBasicAuthEnabled" . | trim | eq "true" -}}
{{- $ingressOAuthEnabled := include "skypilot.ingressOAuthEnabled" . | trim | eq "true" -}}

{{- if and $authOAuthEnabled $ingressBasicAuthEnabled -}}
  {{- fail "Error\nauth.oauth.enabled cannot be used together with ingress basic authentication (ingress.authSecret or ingress.authCredentials). These authentication methods are mutually exclusive. Please:\n1. Disable auth.oauth.enabled, OR\n2. Remove ingress.authSecret and ingress.authCredentials\nThen try again." -}}
{{- end -}}

{{- if and $authOAuthEnabled $ingressOAuthEnabled -}}
  {{- fail "Error\nauth.oauth.enabled cannot be used together with ingress OAuth2 proxy authentication (ingress.oauth2-proxy.enabled). These authentication methods are mutually exclusive. Please:\n1. Disable auth.oauth.enabled, OR\n2. Set ingress.oauth2-proxy.enabled to false\nThen try again." -}}
{{- end -}}
{{- end -}}

{{/* Validate the external proxy config */}}
{{- define "skypilot.validateExternalProxyConfig" -}}
{{- $externalProxyEnabled := .Values.auth.externalProxy.enabled -}}
{{- $authOAuthEnabled := .Values.auth.oauth.enabled -}}
{{- $ingressOAuthEnabled := include "skypilot.ingressOAuthEnabled" . | trim | eq "true" -}}

{{- if and $externalProxyEnabled $authOAuthEnabled -}}
  {{- fail "Error\nauth.externalProxy.enabled cannot be used together with auth.oauth.enabled. These authentication methods are mutually exclusive. Please:\n1. Disable auth.externalProxy.enabled, OR\n2. Set auth.oauth.enabled to false\nThen try again." -}}
{{- end -}}

{{- if and $externalProxyEnabled $ingressOAuthEnabled -}}
  {{- fail "Error\nauth.externalProxy.enabled cannot be used together with ingress.oauth2-proxy.enabled. These authentication methods are mutually exclusive. Please:\n1. Disable auth.externalProxy.enabled, OR\n2. Set ingress.oauth2-proxy.enabled to false\nThen try again." -}}
{{- end -}}
{{- end -}}
