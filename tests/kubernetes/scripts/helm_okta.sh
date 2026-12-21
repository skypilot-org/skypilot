#!/bin/bash

# This script deploys SkyPilot with OAuth2 Proxy (Okta) authentication on a kind cluster
# created by 'sky local up'. It includes specific fixes for kind cluster networking issues.
#
# Key modifications for kind cluster compatibility:
# 1. Disables ingress-nginx subchart to avoid conflicts with the existing nginx from 'sky local up'
# 2. Disables nginx admission webhook to allow OAuth2 proxy snippet annotations
# 3. Patches OAuth2 proxy ingress annotations to use internal cluster service URLs
# 4. Uses localhost with NodePort for accessing the API server
# 5. Supports automated login for testing (when test credentials are provided)
#
# Concurrency: safe to run alongside other instances of this script on the
# same kind cluster and Docker daemon (e.g., multiple Buildkite agents on one
# VM). Each run derives a unique run id for its namespace, helm release and
# image tag, and takes a cluster-wide lock around the shared ingress-nginx
# controller, NodePorts and localhost hostnames.
#
# Prerequisites:
# - Run 'sky local up' first to create the kind cluster with nginx ingress
# - Set required environment variables: OKTA_CLIENT_ID, OKTA_CLIENT_SECRET, OKTA_TEST_USERNAME, OKTA_TEST_PASSWORD, OKTA_ISSUER_URL
# - Configure your Okta app with both redirect URIs:
#   * http://localhost:30082/oauth2/callback (for host access)
#   * http://host.docker.internal:30082/oauth2/callback (for container access)
#
# Usage:
#   OKTA_CLIENT_ID=your_client_id OKTA_CLIENT_SECRET=your_secret \
#   OKTA_TEST_USERNAME=test@example.com OKTA_TEST_PASSWORD=pass \
#   OKTA_ISSUER_URL=https://your-org.okta.com \
#   ./helm_okta.sh
#
#   All environment variables are required:
#   - OKTA_CLIENT_ID: OAuth application client ID
#   - OKTA_CLIENT_SECRET: OAuth application client secret
#   - OKTA_TEST_USERNAME: Test user email/username
#   - OKTA_TEST_PASSWORD: Test user password
#   - OKTA_ISSUER_URL: Okta issuer URL (e.g., https://your-org.okta.com)
#   - DOCKER_IMAGE (optional): Local docker image name and tag to build
#     (defaults to skypilot:okta-<run-id>)

# Per-run id: several agent containers may share one kind cluster and Docker
# daemon, so every run gets its own namespace, helm release and image tag.
RUN_ID=$(echo "${BUILDKITE_JOB_ID:-$(date +%s)-$$}" | tr -cd 'a-z0-9' | tail -c 8)
NAMESPACE=skypilot-okta-$RUN_ID
NODEPORT=30082
HTTPS_NODEPORT=30099
RELEASE_NAME=skypilot-okta-$RUN_ID

# Cluster-wide lock. The Okta redirect URI, the ingress hosts (localhost /
# host.docker.internal) and the NodePorts are fixed, so only one run at a
# time may use the shared ingress-nginx controller. Held from just before
# the controller is patched until cleanup.
LOCK_NAME=helm-okta-lock
LOCK_NAMESPACE=kube-system
# A run is capped at 30 minutes by the smoke test, so an older lock is stale.
LOCK_STALE_AGE=1860
LOCK_MAX_WAIT=3600 # seconds to wait for the lock before giving up
LOCK_ACQUIRED=false
DOCKER_IMAGE_IS_RUN_SCOPED=false

# Uninstall helm release and delete namespace, waiting for full cleanup.
# Reused by the trap handler, deploy_and_login pre-deploy, and between-tests.
cleanup_helm_release() {
    if helm status "$RELEASE_NAME" -n "$NAMESPACE" >/dev/null 2>&1; then
        echo "Uninstalling helm release $RELEASE_NAME..."
        helm uninstall "$RELEASE_NAME" -n "$NAMESPACE" --wait 2>/dev/null || true
        echo "✅ Helm release uninstalled"
    fi
    if kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; then
        echo "Deleting namespace $NAMESPACE..."
        kubectl delete namespace "$NAMESPACE" --ignore-not-found=true
        while kubectl get namespace "$NAMESPACE" >/dev/null 2>&1; do
            echo "Waiting for namespace $NAMESPACE to be deleted..."
            sleep 2
        done
        echo "✅ Namespace $NAMESPACE deleted"
    else
        echo "Namespace $NAMESPACE does not exist, skipping deletion"
    fi
}

# Age in seconds of a k8s creationTimestamp (2024-01-02T03:04:05Z); empty if
# unparseable.
timestamp_age() {
    python3 -c 'import datetime, sys
try:
    t = datetime.datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ")
    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - t.replace(
        tzinfo=datetime.timezone.utc).timestamp()
    print(int(age))
except ValueError:
    pass' "$1" 2>/dev/null
}

# Acquire the cluster-wide lock. kubectl create is atomic, so the first run
# to create the configmap wins; everyone else waits. A lock older than
# LOCK_STALE_AGE (holder died without releasing) is deleted and retried.
# Remove exactly this tag from the kind node. crictl rmi resolves the tag to
# an image and deletes every tag of it, and two runs of the same checkout can
# build the same image, so it could delete another run's tag.
remove_kind_image_tag() {
    local ref="$1"
    case "$ref" in
        */*) case "${ref%%/*}" in *.*|*:*|localhost) ;; *) ref="docker.io/$ref" ;; esac ;;
        *) ref="docker.io/library/$ref" ;;
    esac
    docker exec skypilot-control-plane ctr -n k8s.io images rm "$ref" >/dev/null 2>&1 || true
}

# Delete what runs that died without cleanup left behind. Only the lock holder
# deploys, so while we hold it any other skypilot-okta-* namespace is
# abandoned, and its ingresses would keep claiming the shared hosts.
remove_abandoned_runs() {
    local ns
    for ns in $(kubectl get namespaces -o name 2>/dev/null | sed 's|namespace/||' | grep '^skypilot-okta-' | grep -vx "$NAMESPACE"); do
        echo "Removing abandoned okta run namespace $ns..."
        kubectl delete ingress --all -n "$ns" --ignore-not-found=true || return 1
        # The release is named after its namespace. Uninstall it before the
        # namespace goes, or its cluster-scoped and skypilot-system RBAC is
        # left with no release record to remove it.
        if helm status "$ns" -n "$ns" >/dev/null 2>&1; then
            helm uninstall "$ns" -n "$ns" --wait || return 1
        fi
        kubectl delete namespace "$ns" --ignore-not-found=true --wait=false >/dev/null || return 1
    done
}

acquire_lock() {
    echo "Acquiring cluster lock $LOCK_NAME (owner $RUN_ID)..."
    local deadline=$(( $(date +%s) + LOCK_MAX_WAIT ))
    while true; do
        if kubectl create configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
            --from-literal=owner="$RUN_ID" >/dev/null 2>&1; then
            LOCK_ACQUIRED=true
            echo "✅ Lock $LOCK_NAME acquired"
            return 0
        fi
        local owner created age
        owner=$(kubectl get configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
            -o jsonpath='{.data.owner}' 2>/dev/null)
        created=$(kubectl get configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
            -o jsonpath='{.metadata.creationTimestamp}' 2>/dev/null)
        age=$(timestamp_age "$created")
        if [ -n "$age" ] && [ "$age" -ge "$LOCK_STALE_AGE" ]; then
            echo "⚠️  Lock $LOCK_NAME held by ${owner:-unknown} for ${age}s (> ${LOCK_STALE_AGE}s), treating as stale and deleting it"
            kubectl delete configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
                --ignore-not-found=true >/dev/null 2>&1
            continue
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            echo "❌ Timed out after $((LOCK_MAX_WAIT / 60)) minutes waiting for lock $LOCK_NAME (held by ${owner:-unknown})"
            return 1
        fi
        echo "Lock $LOCK_NAME is held by ${owner:-unknown}, waiting 30s..."
        sleep 30
    done
}

# Release the lock, but only if this run still owns it.
release_lock() {
    if [ "$LOCK_ACQUIRED" = "true" ]; then
        LOCK_ACQUIRED=false
        local owner
        owner=$(kubectl get configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
            -o jsonpath='{.data.owner}' 2>/dev/null)
        if [ "$owner" = "$RUN_ID" ]; then
            kubectl delete configmap "$LOCK_NAME" -n "$LOCK_NAMESPACE" \
                --ignore-not-found=true >/dev/null 2>&1
            echo "✅ Lock $LOCK_NAME released"
        else
            echo "⚠️  Lock $LOCK_NAME is owned by ${owner:-unknown}, not this run; not releasing"
        fi
    fi
}

# Cleanup function to delete namespace and resources
cleanup() {
    echo ""
    echo "🧹 Cleaning up resources..."
    # A cancelled CI job gets SIGTERM and is killed a few seconds later, so
    # first drop this run's ingresses (the only objects on the shared hosts)
    # and the lock; the slower namespace teardown below can then be cut off
    # without blocking the next run.
    kubectl delete ingress --all -n "$NAMESPACE" --ignore-not-found=true \
        --wait=false >/dev/null 2>&1 || true
    release_lock
    cleanup_helm_release

    # Restore sky/server/common.py to original state
    echo "Restoring sky/server/common.py..."
    if git checkout sky/server/common.py 2>/dev/null; then
        echo "✅ sky/server/common.py restored"
    else
        echo "⚠️  Could not restore sky/server/common.py (file may not be tracked or changes may not exist)"
    fi

    # Remove api_server section from ~/.sky/config.yaml if it exists
    local config_file="$HOME/.sky/config.yaml"
    if [ -f "$config_file" ] && grep -q "^api_server:" "$config_file"; then
        echo "Removing api_server section from $config_file..."
        sed -i '/^api_server:/,/^[[:space:]]*endpoint:/d' "$config_file"
        echo "✅ api_server section removed from config.yaml"
    else
        echo "⚠️  $config_file does not exist or does not contain api_server section"
    fi

    # Remove ~/.sky/cookies.txt if it exists
    local cookies_file="$HOME/.sky/cookies.txt"
    if [ -f "$cookies_file" ]; then
        echo "Removing $cookies_file..."
        rm -f "$cookies_file"
        echo "✅ cookies.txt removed"
    else
        echo "⚠️  $cookies_file does not exist"
    fi

    # Remove this run's image (exactly $DOCKER_IMAGE, never other runs'
    # skypilot images) from the kind node and the host Docker daemon
    if [[ "$DOCKER_IMAGE_IS_RUN_SCOPED" == "true" ]]; then
        echo "Removing image $DOCKER_IMAGE..."
        remove_kind_image_tag "$DOCKER_IMAGE"
        docker image rm "$DOCKER_IMAGE" 2>/dev/null || true
    fi

    # Release the cluster-wide lock (only if this run still owns it)
    release_lock

    echo "🧹 Cleanup complete"
}

# Set up trap to call cleanup function on script exit
trap cleanup EXIT
# Turn SIGTERM/SIGINT (job cancelled or timed out) into an exit so cleanup runs.
trap 'exit 143' TERM
trap 'exit 130' INT

# Assert all required environment variables are provided
if [[ -z "$OKTA_CLIENT_ID" ]]; then
    echo "❌ OKTA_CLIENT_ID is required"
    exit 1
fi

if [[ -z "$OKTA_CLIENT_SECRET" ]]; then
    echo "❌ OKTA_CLIENT_SECRET is required"
    exit 1
fi

if [[ -z "$OKTA_TEST_USERNAME" ]]; then
    echo "❌ OKTA_TEST_USERNAME is required"
    exit 1
fi

if [[ -z "$OKTA_TEST_PASSWORD" ]]; then
    echo "❌ OKTA_TEST_PASSWORD is required"
    exit 1
fi

if [[ -z "$OKTA_ISSUER_URL" ]]; then
    echo "❌ OKTA_ISSUER_URL is required"
    exit 1
fi

# Set default DOCKER_IMAGE if not provided
if [[ -z "$DOCKER_IMAGE" ]]; then
    DOCKER_IMAGE="skypilot:okta-$RUN_ID"
    DOCKER_IMAGE_IS_RUN_SCOPED=true
    echo "ℹ️  DOCKER_IMAGE not provided, using default: $DOCKER_IMAGE"
fi

echo "Using OAuth client ID: $OKTA_CLIENT_ID"
echo "Using test credentials for user: $OKTA_TEST_USERNAME"
echo "Using Okta issuer URL: $OKTA_ISSUER_URL"
echo "Building Docker image locally: $DOCKER_IMAGE"

# Debug: Check if running inside Docker container
if [ -f /.dockerenv ]; then
    echo "ℹ️  Running inside Docker container"
fi

# Determine the appropriate hostname for accessing the cluster
if [ -f /.dockerenv ]; then
    # Running inside Docker container, use host.docker.internal to access host
    CLUSTER_HOST="host.docker.internal"
    echo "ℹ️  Using host.docker.internal to access kind cluster from container"
else
    # Running on host, use localhost
    CLUSTER_HOST="localhost"
    echo "ℹ️  Using localhost to access kind cluster from host"
fi

# Verify that nginx ingress controller is already running (installed by sky local up)
echo "Verifying nginx ingress controller is running..."
if ! kubectl get pods -n ingress-nginx -l app.kubernetes.io/component=controller --no-headers | grep -q "Running"; then
    echo "ERROR: nginx ingress controller is not running. Please run 'sky local up' first."
    exit 1
fi
echo "nginx ingress controller is running ✓"

# Build the Docker image locally
echo "Building Docker image locally..."
echo "docker buildx build -t $DOCKER_IMAGE $BUILD_ARGS --load -f Dockerfile ."
docker buildx build -t $DOCKER_IMAGE $BUILD_ARGS --load -f Dockerfile .
if [ $? -ne 0 ]; then
    echo "❌ Failed to build Docker image"
    exit 1
fi
echo "✅ Docker image built successfully"

# Remove this run's previous image (exactly $DOCKER_IMAGE) so the tag cannot
# point at an older build; never touch other runs' skypilot images.
echo "Removing old $DOCKER_IMAGE image from kind cluster (if present)..."
remove_kind_image_tag "$DOCKER_IMAGE"
echo "✅ Old image removed from kind cluster"

# Load the image into kind cluster
echo "Loading image $DOCKER_IMAGE into kind cluster..."
kind load docker-image $DOCKER_IMAGE --name skypilot
echo "✅ Docker image loaded into kind cluster"

# Compare layer diff IDs, not image IDs: with Docker's containerd image store
# (the default since Docker 29), `docker images` shows the image index digest
# while crictl shows the config digest, so the two IDs never match.
image_layers() {
    python3 -c 'import json, sys
d = json.load(sys.stdin)
if isinstance(d, dict):
    d = d.get("info", {}).get("imageSpec", {}).get("rootfs", {}).get("diff_ids")
print(" ".join(d or []))'
}
LATEST_IMAGE_LAYERS=$(docker image inspect -f '{{json .RootFS.Layers}}' "$DOCKER_IMAGE" | image_layers)
KIND_IMAGE_LAYERS=$(docker exec skypilot-control-plane crictl inspecti -o json "$DOCKER_IMAGE" 2>/dev/null | image_layers)
echo "Latest built image layers: $LATEST_IMAGE_LAYERS"

# Verify the image we just built is the one loaded in the cluster
echo "Verifying latest image is loaded in Kind cluster..."
if [ -n "$LATEST_IMAGE_LAYERS" ] && [ "$LATEST_IMAGE_LAYERS" = "$KIND_IMAGE_LAYERS" ]; then
    echo "✅ Latest image $DOCKER_IMAGE confirmed in Kind cluster"
else
    echo "❌ Latest image $DOCKER_IMAGE not found in Kind cluster (layers: ${KIND_IMAGE_LAYERS:-none})"
    echo "Available skypilot images in cluster:"
    docker exec skypilot-control-plane crictl images | grep skypilot
    exit 1
fi

# Add required Helm repositories for dependencies
echo "Adding required Helm repositories..."
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo update
echo "✅ Helm repositories added successfully"

# Build Helm chart dependencies with automatic update fallback
echo "Building Helm chart dependencies..."
if ! helm dependency build ./charts/skypilot; then
    echo "Lock file is likely out of sync. Running 'helm dependency update'..."
    if ! helm dependency update ./charts/skypilot; then
        echo "❌ Failed to update Helm chart dependencies"
        exit 1
    fi
    echo "Retrying 'helm dependency build'..."
    if ! helm dependency build ./charts/skypilot; then
        echo "❌ Failed to build Helm chart dependencies after update"
        exit 1
    fi
fi
echo "✅ Helm chart dependencies built successfully"

# Debug: List available images in kind cluster
echo "Debug: Listing available images in kind cluster..."
docker exec skypilot-control-plane crictl images | grep -E "(skypilot|local)" || echo "No skypilot images found"

# Take the cluster-wide lock before touching the shared ingress-nginx
# controller and before deploying. Everything above (image build, load,
# layer check, helm dependencies) is per-run and safe to do in parallel.
acquire_lock || exit 1
remove_abandoned_runs || { echo "❌ Failed to remove an abandoned okta run"; exit 1; }

# Disable nginx ingress admission webhook to allow snippet annotations
echo "Disabling nginx ingress admission webhook to allow OAuth2 proxy snippet annotations..."
if kubectl get validatingwebhookconfigurations ingress-nginx-admission >/dev/null 2>&1; then
    kubectl delete validatingwebhookconfigurations ingress-nginx-admission
    echo "✅ nginx ingress admission webhook disabled"
else
    echo "nginx ingress admission webhook not found, skipping deletion"
fi

# Enable snippet annotations on the ingress controller itself.
# Since ingress-nginx 1.9 the controller drops snippet directives
# (configuration-snippet, auth-snippet) when rendering nginx.conf unless
# allow-snippet-annotations is true in its ConfigMap (the default is false,
# and the kind deploy.yaml leaves the ConfigMap empty). Deleting the
# admission webhook above only bypasses the admission-time rejection — the
# controller still strips the snippets at runtime. The chart's
# configuration-snippet carries the trusted-proxy secret
# (proxy_set_header X-SkyPilot-Proxy-Auth) that the API server requires
# when auth is enforced at the ingress, so without this every authenticated
# request is rejected with 401.
echo "Enabling snippet annotations on the ingress-nginx controller..."
kubectl patch configmap ingress-nginx-controller -n ingress-nginx --type merge -p '{
    "data": {
        "allow-snippet-annotations": "true",
        "annotations-risk-level": "Critical"
    }
}'
if kubectl get deployment ingress-nginx-controller -n ingress-nginx >/dev/null 2>&1; then
    kubectl -n ingress-nginx rollout restart deployment ingress-nginx-controller
    kubectl -n ingress-nginx rollout status deployment ingress-nginx-controller --timeout=180s
fi
echo "✅ snippet annotations enabled on the ingress-nginx controller"

# Patch the nginx ingress controller service to use NodePort $NODEPORT
echo "Configuring nginx ingress controller to use NodePort $NODEPORT..."
kubectl patch svc ingress-nginx-controller -n ingress-nginx -p '{
    "spec": {
        "type": "NodePort",
        "ports": [
            {
                "name": "http",
                "port": 80,
                "protocol": "TCP",
                "targetPort": "http",
                "nodePort": '$NODEPORT'
            },
            {
                "name": "https",
                "port": 443,
                "protocol": "TCP",
                "targetPort": "https",
                "nodePort": '$HTTPS_NODEPORT'
            }
        ]
    }
}'
if [ $? -ne 0 ]; then
    echo "Error: Failed to patch nginx ingress controller service"
    exit 1
fi
echo "nginx ingress controller configured for NodePort $NODEPORT ✓"

deploy_and_login() {
    local mode="$1"
    echo "============================================="
    echo "Deploying SkyPilot with OAuth mode: $mode"
    echo "============================================="

    # Ensure a clean state before deploying (critical for retries on the
    # same container where a previous helm release may still be installed).
    cleanup_helm_release

    echo "Installing Skypilot Helm chart..."
    if [[ "$mode" == "legacy" ]]; then
        helm upgrade --install $RELEASE_NAME ./charts/skypilot --devel \
            --namespace $NAMESPACE \
            --create-namespace \
            --set apiService.image=$DOCKER_IMAGE \
            --set imagePullPolicy=Never \
            --set apiService.resources.requests.cpu=2 \
            --set apiService.resources.requests.memory=4Gi \
            --set apiService.resources.limits.cpu=2 \
            --set apiService.resources.limits.memory=4Gi \
            --set apiService.skipResourceCheck=true \
            --set auth.oauth.enabled=false \
            --set ingress.enabled=true \
            --set ingress.oauth2-proxy.enabled=true \
            --set ingress.oauth2-proxy.oidc-issuer-url="$OKTA_ISSUER_URL" \
            --set ingress.oauth2-proxy.client-id="$OKTA_CLIENT_ID" \
            --set ingress.oauth2-proxy.client-secret="$OKTA_CLIENT_SECRET" \
            --set ingress-nginx.enabled=false
    else
        helm upgrade --install $RELEASE_NAME ./charts/skypilot --devel \
            --namespace $NAMESPACE \
            --create-namespace \
            --set apiService.image=$DOCKER_IMAGE \
            --set imagePullPolicy=Never \
            --set apiService.resources.requests.cpu=2 \
            --set apiService.resources.requests.memory=4Gi \
            --set apiService.resources.limits.cpu=2 \
            --set apiService.resources.limits.memory=4Gi \
            --set apiService.skipResourceCheck=true \
            --set auth.oauth.enabled=true \
            --set auth.oauth.oidc-issuer-url="$OKTA_ISSUER_URL" \
            --set auth.oauth.client-id="$OKTA_CLIENT_ID" \
            --set auth.oauth.client-secret="$OKTA_CLIENT_SECRET" \
            --set ingress-nginx.enabled=false
    fi

    if [ $? -ne 0 ]; then
        echo "❌ Failed to install Helm chart"
        exit 1
    fi
    echo "✅ Helm chart installed successfully"

    # Fix imagePullPolicy for Docker-in-Docker environments
    # The Helm chart hardcodes imagePullPolicy: Always, but we need Never for local images
    # Patch BOTH the main container and the logrotate sidecar
    echo "Fixing imagePullPolicy for local Docker image..."
    kubectl patch deployment $RELEASE_NAME-api-server -n $NAMESPACE -p '{"spec":{"template":{"spec":{"containers":[{"name":"skypilot-api","imagePullPolicy":"Never"},{"name":"logrotate","imagePullPolicy":"Never"}]}}}}'
    echo "✅ imagePullPolicy patched to Never for all containers"

    # Wait for deployment rollout to complete after patching
    # This ensures the new pod is created and the PVC is bound
    echo "Waiting for deployment rollout to complete..."
    if ! kubectl rollout status deployment/$RELEASE_NAME-api-server -n $NAMESPACE --timeout=600s; then
        echo "Warning: Deployment rollout check failed. Checking deployment status..."
        kubectl describe deployment $RELEASE_NAME-api-server -n $NAMESPACE
        exit 1
    fi
    echo "✅ Deployment rollout completed"

    # Wait for pods to be ready
    echo "Waiting for pods to be ready..."

    # Wait for pods with increased timeout and better error handling
    # The chart labels pods app=<release name>-api, which is release-specific
    if ! kubectl wait --namespace $NAMESPACE \
        --for=condition=ready pod \
        --selector=app=$RELEASE_NAME-api \
        --timeout=600s; then
        echo "Warning: Pod readiness check timed out. Checking pod status and cluster resources for debugging..."

        echo "=== Pod Status ==="
        kubectl describe pods -n $NAMESPACE -l app=$RELEASE_NAME-api

        echo "=== Pod Logs ==="
        kubectl logs -n $NAMESPACE -l app=$RELEASE_NAME-api

        echo "=== Cluster Node Resources ==="
        kubectl describe nodes

        echo "=== Events ==="
        kubectl get events -n $NAMESPACE --sort-by=.metadata.creationTimestamp

        echo "=== Resource Usage ==="
        kubectl top nodes 2>/dev/null || echo "Metrics server not available"

        exit 1
    fi

    echo "Patching ingress configuration for kind cluster..."
    # Base patch for the release's ingress rules applicable to both modes
    kubectl patch ingress $RELEASE_NAME-ingress -n $NAMESPACE --type='merge' -p='{
      "spec": {
        "rules": [
          {
            "host": "localhost",
            "http": {
              "paths": [
                {
                  "path": "/",
                  "pathType": "Prefix",
                  "backend": {
                    "service": {
                      "name": "'$RELEASE_NAME'-api-service",
                      "port": { "number": 80 }
                    }
                  }
                }
              ]
            }
          },
          {
            "host": "host.docker.internal",
            "http": {
              "paths": [
                {
                  "path": "/",
                  "pathType": "Prefix",
                  "backend": {
                    "service": {
                      "name": "'$RELEASE_NAME'-api-service",
                      "port": { "number": 80 }
                    }
                  }
                }
              ]
            }
          }
        ]
      }
    }'

    if [[ "$mode" == "legacy" ]]; then
        # Add oauth2-proxy annotations to main ingress.
        # Only override auth-url / auth-signin (kind-cluster networking: the
        # auth request must go to the in-cluster oauth2-proxy service, and the
        # sign-in page must use the NodePort). Keep the chart-rendered
        # auth-snippet and configuration-snippet: the configuration-snippet
        # carries the trusted-proxy secret (proxy_set_header
        # X-SkyPilot-Proxy-Auth) that proves a request passed the
        # authenticated ingress. Nulling it out strips that header, and the
        # API server (SKYPILOT_SERVER_TRUSTED_PROXY_SECRET set) then rejects
        # every authenticated request with 401. The auth-snippet declares
        # $x_skypilot_auth_mode, which the configuration-snippet references,
        # so the two must stay paired.
        kubectl patch ingress $RELEASE_NAME-ingress -n $NAMESPACE --type='merge' -p='{
          "metadata": {
            "annotations": {
              "nginx.ingress.kubernetes.io/auth-url": "http://'$RELEASE_NAME'-oauth2-proxy.'$NAMESPACE'.svc.cluster.local:4180/oauth2/auth",
              "nginx.ingress.kubernetes.io/auth-signin": "http://$host:'$NODEPORT'/oauth2/start?rd=$escaped_request_uri"
            }
          }
        }'

        # Patch oauth2-proxy ingress hosts if it exists
        if kubectl get ingress $RELEASE_NAME-oauth2-proxy -n $NAMESPACE >/dev/null 2>&1; then
            kubectl patch ingress $RELEASE_NAME-oauth2-proxy -n $NAMESPACE --type='merge' -p='{
              "spec": {
                "rules": [
                  {"host": "localhost", "http": {"paths": [{"path": "/oauth2", "pathType": "Prefix", "backend": {"service": {"name": "'$RELEASE_NAME'-oauth2-proxy", "port": {"number": 4180}}}}]}},
                  {"host": "host.docker.internal", "http": {"paths": [{"path": "/oauth2", "pathType": "Prefix", "backend": {"service": {"name": "'$RELEASE_NAME'-oauth2-proxy", "port": {"number": 4180}}}}]}}
                ]
              }
            }'
        fi
    else
        # Ensure oauth annotations are removed for new auth mode
        kubectl patch ingress $RELEASE_NAME-ingress -n $NAMESPACE --type='merge' -p='{
          "metadata": {
            "annotations": {
              "nginx.ingress.kubernetes.io/auth-url": null,
              "nginx.ingress.kubernetes.io/auth-signin": null,
              "nginx.ingress.kubernetes.io/auth-snippet": null,
              "nginx.ingress.kubernetes.io/configuration-snippet": null
            }
          }
        }'
    fi
    echo "Ingress configuration updated ✓"

    # Get the API server URL
    echo "Getting API server URL..."
    ENDPOINT=http://${CLUSTER_HOST}:${NODEPORT}
    echo "API server endpoint: $ENDPOINT"

    # Test the API server with retry logic.
    # For legacy mode, the OAuth2 proxy must be intercepting requests (HTTP 302).
    # For new mode, the SkyPilot API server handles auth directly (HTTP 307).
    # Accepting any code < 400 is too permissive - a 307 in legacy mode means
    # the OAuth2 proxy annotations haven't taken effect yet.
    echo "Testing API server endpoint ($mode)..."
    MAX_RETRIES=10
    RETRY_INTERVAL=30
    RETRY_COUNT=0
    if [[ "$mode" == "legacy" ]]; then
        EXPECTED_CODE=302
    else
        EXPECTED_CODE=307
    fi
    while [ $RETRY_COUNT -lt $MAX_RETRIES ]; do
        echo "Attempt $((RETRY_COUNT + 1))/$MAX_RETRIES: Testing endpoint (expecting HTTP $EXPECTED_CODE)..."
        HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" ${ENDPOINT})
        echo "HTTP response code: $HTTP_CODE"
        if [ "$HTTP_CODE" -eq "$EXPECTED_CODE" ]; then
            echo "API server is responding correctly (HTTP $HTTP_CODE)!"
            break
        elif [ "$HTTP_CODE" -ge 400 ]; then
            echo "API server not ready yet (HTTP $HTTP_CODE - nginx error). Waiting ${RETRY_INTERVAL} seconds..."
        else
            echo "Got HTTP $HTTP_CODE but expected $EXPECTED_CODE (auth proxy may not be ready). Waiting ${RETRY_INTERVAL} seconds..."
        fi
        if [ $RETRY_COUNT -lt $((MAX_RETRIES - 1)) ]; then
            sleep $RETRY_INTERVAL
        fi
        RETRY_COUNT=$((RETRY_COUNT + 1))
    done
    if [ $RETRY_COUNT -eq $MAX_RETRIES ]; then
        echo "Error: API server failed to return expected HTTP $EXPECTED_CODE after $((MAX_RETRIES * RETRY_INTERVAL)) seconds"
        echo "Last HTTP code: $HTTP_CODE"
        echo "Debugging info:"
        kubectl get ingress -n $NAMESPACE -o yaml 2>&1 | head -60
        echo "=== Ingress controller logs (last 50 lines) ==="
        kubectl logs -n ingress-nginx deployment/ingress-nginx-controller --tail=50 2>&1
        exit 1
    fi

    echo "🔄 Performing automated login for mode: $mode..."
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    LOGIN_OUTPUT=$(python3 "$SCRIPT_DIR/okta_auto_login.py" direct --endpoint "$ENDPOINT" --username "$OKTA_TEST_USERNAME" --password "$OKTA_TEST_PASSWORD" 2>&1)
    LOGIN_EXIT_CODE=$?
    echo "Login output: $LOGIN_OUTPUT"
    if [[ $LOGIN_EXIT_CODE -eq 0 ]] && echo "$LOGIN_OUTPUT" | grep -q "SUCCESS:"; then
        echo "✅ Automated test complete for mode: $mode"
    else
        echo "❌ Error happened during automated login test for mode: $mode"
        echo "Login exit code: $LOGIN_EXIT_CODE"
        exit 1
    fi
}

# Run tests for both legacy ingress.oauth2-proxy route and new auth.oauth route
deploy_and_login "legacy"

# Clean up SkyPilot resources between tests
echo ""
echo "🧹 Cleaning up SkyPilot resources between tests..."
cleanup_helm_release

deploy_and_login "new"

# Apply cookie header fix to sky/server/common.py before sky api login
echo "Applying cookie header fix to sky/server/common.py..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Find the project root by looking for sky/server/common.py
COMMON_PY="$(cd "$SCRIPT_DIR/../../.." && pwd)/sky/server/common.py"
if [ -f "$COMMON_PY" ]; then
    # Use sed to replace the simple cookie assignment with the multi-line version
    # This fixes the requests library cookie issue with localhost:non-standard-port
    sed -i '/kwargs\['\''cookies'\''\] = get_api_cookie_jar()/c\
        cookie_jar = get_api_cookie_jar()\
        if cookie_jar:\
            # Convert cookie jar to Cookie header string to work around requests\
            # library edge case: cookies are not sent when using localhost with\
            # non-standard ports (e.g., localhost:30082), even when domain matches.\
            # The requests library'\''s cookie filtering logic incorrectly filters out\
            # valid cookies in this case. Setting the Cookie header manually\
            # bypasses this filtering and guarantees cookies are sent.\
            cookie_parts = []\
            for cookie in cookie_jar:\
                cookie_parts.append(f'\''{cookie.name}={cookie.value}'\'')\
            if cookie_parts:\
                if '\''Cookie'\'' not in headers:\
                    headers['\''Cookie'\''] = '\''; '\''.join(cookie_parts)\
        kwargs['\''cookies'\''] = cookie_jar' "$COMMON_PY"
    echo "✅ Cookie header fix applied"
else
    echo "⚠️  sky/server/common.py not found at $COMMON_PY"
    exit 1
fi

# sky api login
# NOTE: the failure branches must use { ...; exit 1; }, not ( ... && exit 1 ):
# the parentheses run the exit in a subshell, so a failure here used to be
# printed but never failed the script (and hid a broken sky api login step).
python3 "$SCRIPT_DIR/okta_auto_login.py" sky-api --endpoint "$ENDPOINT" --username "$OKTA_TEST_USERNAME" --password "$OKTA_TEST_PASSWORD" || { echo "❌ Failed: sky api login"; exit 1; }

# The deployed API server may only create the skypilot-system namespace it
# needs for launches if it already exists (its ClusterRole limits namespace
# access by name, which RBAC cannot apply to create). On a fresh kind cluster
# no earlier test has created it, so create it here with the admin context.
kubectl create namespace skypilot-system --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# run basic k8s ssh test
pytest tests/smoke_tests/test_basic.py::test_kubernetes_slurm_ssh_proxy_connection --kubernetes || { echo "❌ Failed: basic k8s ssh test"; exit 1; }
