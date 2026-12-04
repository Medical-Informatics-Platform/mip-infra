#!/usr/bin/env bash
# scripts/kind-argo-test.sh
#
# End-to-end smoke test of the Argo CD overlay against an ephemeral kind
# cluster. Verifies that:
#   - kustomize build argo-setup/patches applies cleanly
#   - all HA workloads reach Ready
#   - our tightened ClusterRoles are the ones effectively in the API server
#   - PDBs exist and select live pods
#   - AppProjects in projects/static/ + base/argo-projects/argo-projects.yaml apply and
#     pass Argo CD's own admission (i.e. the CRDs accept them)
#   - the controller SA can in fact list namespaces (sanity SubjectAccessReview)
#   - the controller SA cannot create ClusterRoles / Webhooks (negative SAR)
#   - the notebook RBAC reconciler (base/mip-infrastructure/notebook-operator)
#     binds only in labelled federation-* namespaces, copies the spawn API CA
#     there, and its admission policies refuse anything else
#   - the controller SA writes Calico policies only in mip-notebooks-system
#   - the Submariner route watchdog (base/mip-infrastructure/rbac/submariner-rbac.yaml)
#     may delete only the route agent pod on its own node
#   - no service account may write a Submariner enrollment record
#     (base/mip-infrastructure/rbac/submariner-remote-admission.yaml)
#
# Usage:
#   bash scripts/kind-argo-test.sh           # spin up, test, tear down
#   KEEP=1 bash scripts/kind-argo-test.sh    # leave the cluster running
#   CLUSTER=foo bash scripts/kind-argo-test.sh  # custom kind cluster name
#
# Requires: kind, kubectl, kustomize, docker.
set -euo pipefail

CLUSTER=${CLUSTER:-mip-argo-test}
REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
KEEP=${KEEP:-0}

# Shared cluster/Argo bring-up helpers (need/step/fail, ensure_kind_cluster,
# install_argo_overlay, ...). Also sets NS + GATEWAY_API_VERSION.
# shellcheck source=e2e/lib.sh
source "$REPO_ROOT/scripts/e2e/lib.sh"

need kind; need kubectl; need kustomize; need docker

trap teardown_cluster EXIT

step "Create kind cluster '$CLUSTER'"
ensure_kind_cluster

step "Start registry mirrors"
start_registry_mirrors

step "Install Gateway API CRDs (forward-compat SAR)"
install_gateway_api_crds

step "Apply Argo CD overlay"
install_argo_overlay

step "Wait for HA workloads to be Ready"
wait_argo_rollouts

step "Verify tightened ClusterRoles are live"
# argocd-server must NOT have cluster-wide secret read.
if kubectl auth can-i get secrets --all-namespaces \
     --as=system:serviceaccount:$NS:argocd-server >/dev/null 2>&1 \
   && [[ "$(kubectl auth can-i get secrets --all-namespaces \
              --as=system:serviceaccount:$NS:argocd-server)" == "yes" ]]; then
  fail "argocd-server can still get secrets cluster-wide (tightening not in effect)"
fi
echo "OK: argocd-server cannot get secrets cluster-wide"

# argocd-application-controller must NOT have admissionregistration writes.
if [[ "$(kubectl auth can-i create validatingwebhookconfigurations \
           --as=system:serviceaccount:$NS:argocd-application-controller)" == "yes" ]]; then
  fail "argocd-application-controller can still create ValidatingWebhookConfigurations"
fi
echo "OK: argocd-application-controller cannot create Webhooks"

# But it MUST still be able to write Gateway API HTTPRoutes (forward-compat).
# Note: Gateway API CRDs are installed on this kind cluster so `kubectl auth can-i`
# can resolve the resource type during SubjectAccessReview.
if [[ "$(kubectl auth can-i create httproutes.gateway.networking.k8s.io \
           --as=system:serviceaccount:$NS:argocd-application-controller)" != "yes" ]]; then
  fail "argocd-application-controller cannot write Gateway API HTTPRoutes"
fi
echo "OK: argocd-application-controller can write Gateway API HTTPRoutes"

# Sanity positive: it CAN list namespaces.
if [[ "$(kubectl auth can-i list namespaces \
           --as=system:serviceaccount:$NS:argocd-application-controller)" != "yes" ]]; then
  fail "argocd-application-controller cannot list namespaces (RBAC broken?)"
fi
echo "OK: argocd-application-controller can list namespaces"

# argocd-notifications-controller must NOT escalate beyond its narrow upstream
# Role: e.g. it must not be able to create ClusterRoles or read cluster-wide
# secrets. Verify both negatives.
if [[ "$(kubectl auth can-i create clusterroles \
           --as=system:serviceaccount:$NS:argocd-notifications-controller)" == "yes" ]]; then
  fail "argocd-notifications-controller can create ClusterRoles"
fi
if [[ "$(kubectl auth can-i get secrets --all-namespaces \
           --as=system:serviceaccount:$NS:argocd-notifications-controller)" == "yes" ]]; then
  fail "argocd-notifications-controller can read secrets cluster-wide"
fi
echo "OK: argocd-notifications-controller is properly scoped"

step "Verify PodDisruptionBudgets are present and bound"
expected_pdbs=(
  argocd-application-controller
  argocd-server
  argocd-repo-server
  argocd-dex-server
  argocd-redis-ha-haproxy
  argocd-redis-ha-server
)
for pdb in "${expected_pdbs[@]}"; do
  current=$(kubectl -n "$NS" get pdb "$pdb" \
              -o jsonpath='{.status.currentHealthy}' 2>/dev/null || echo MISSING)
  if [[ "$current" == "MISSING" ]]; then
    fail "PDB $pdb missing"
  fi
  if [[ "$current" -lt 1 ]]; then
    fail "PDB $pdb has currentHealthy=$current (selector mismatch?)"
  fi
  echo "OK: PDB $pdb currentHealthy=$current"
done

step "Apply static AppProjects"
apply_static_appprojects

step "Verify AppProjects landed"
got=$(kubectl -n "$NS" get appprojects -o name | wc -l | tr -d ' ')
if [[ "$got" -lt 5 ]]; then
  fail "expected at least 5 AppProjects, got $got"
fi
echo "OK: $got AppProjects present"

step "Verify default AppProject is deny-all"
default_dest=$(kubectl -n "$NS" get appproject default \
                 -o jsonpath='{.spec.destinations}')
if [[ "$default_dest" != "[]" && -n "$default_dest" ]]; then
  fail "default AppProject is not deny-all: destinations=$default_dest"
fi
echo "OK: default AppProject is deny-all"

step "Verify NetworkPolicy actually blocks unauthorized traffic"
# argocd-repo-server netpol only allows ingress on 8081 from a small set of
# argo pods. A pod running in another namespace with no matching labels must
# not be able to reach port 8081. kindnet (the default kind CNI) enforces
# NetworkPolicies natively as of v1.4+ shipped with kindest/node:v1.32+.
NETPOL_TEST_NS=netpol-probe
ALLOWLISTED_PROBE=allowlisted-probe
kubectl create namespace "$NETPOL_TEST_NS" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$NETPOL_TEST_NS" run probe \
  --image="$PROBE_IMAGE" \
  --restart=Never --command -- sleep 600 >/dev/null
kubectl -n "$NETPOL_TEST_NS" wait pod/probe --for=condition=Ready --timeout=120s
# $NS enforces Pod Security "restricted", so the probe needs a compliant
# securityContext, with a numeric UID since the curl image's user is a name.
kubectl -n "$NS" run "$ALLOWLISTED_PROBE" \
  --labels='app.kubernetes.io/name=argocd-server' \
  --image="$PROBE_IMAGE" \
  --override-type=strategic \
  --overrides='{"spec": {"securityContext": {"runAsNonRoot": true, "runAsUser": 10000, "runAsGroup": 10000, "seccompProfile": {"type": "RuntimeDefault"}}, "containers": [{"name": "'"$ALLOWLISTED_PROBE"'", "securityContext": {"allowPrivilegeEscalation": false, "capabilities": {"drop": ["ALL"]}}}]}}' \
  --restart=Never --command -- sleep 600 >/dev/null
kubectl -n "$NS" wait pod/"$ALLOWLISTED_PROBE" --for=condition=Ready --timeout=120s

# Negative: probe pod in another namespace, no matching labels — TCP connect
# to repo-server:8081 must fail.
if kubectl -n "$NETPOL_TEST_NS" exec probe -- \
     nc -z -w 5 "argocd-repo-server.${NS}.svc.cluster.local" 8081 \
     >/dev/null 2>&1; then
  fail "NetworkPolicy did not block cross-namespace ingress to argocd-repo-server:8081"
fi
echo "OK: argocd-repo-server:8081 is blocked from unauthorized pod"

# Positive: a pod carrying the argocd-server label matches the repo-server
# allowlist, so a plain TCP connect to 8081 must succeed.
if ! kubectl -n "$NS" exec "$ALLOWLISTED_PROBE" -- \
       nc -z -w 5 "argocd-repo-server.${NS}.svc.cluster.local" 8081 \
       >/dev/null 2>&1; then
  fail "Allowlisted pod cannot reach argocd-repo-server:8081 (netpol too tight?)"
fi
echo "OK: allowlisted pod can reach argocd-repo-server:8081"

kubectl -n "$NS" delete pod "$ALLOWLISTED_PROBE" --wait=false >/dev/null 2>&1 || true
kubectl delete namespace "$NETPOL_TEST_NS" --wait=false >/dev/null 2>&1 || true

step "Notebook RBAC reconciler: bindings follow labelled federation namespaces"
# base/mip-infrastructure/notebook-operator/rbac.yaml is applied out-of-band in
# production. The reconciler (common/notebook-operator/manifests/reconcile.sh)
# runs here as its ServiceAccount through impersonation, so RBAC and the
# admission policies are exercised exactly as from the CronJob. The notebook
# CRDs come from the mip release tag (docs/getting-started.md), so
# the SubjectAccessReviews on notebooks below resolve the resource.
NB_RBAC="$REPO_ROOT/base/mip-infrastructure/notebook-operator/rbac.yaml"
NB_SCRIPT="$REPO_ROOT/common/notebook-operator/manifests/reconcile.sh"
NB_CRD_BASE=https://raw.githubusercontent.com/Medical-Informatics-Platform/mip/refs/tags/9.3.0/operator/config/crd/bases
NB_MANAGER=system:serviceaccount:mip-notebooks-system:mip-notebook-rbac-manager
NB_ARGO="system:serviceaccount:$NS:argocd-application-controller"
NB_FED=federation-smoke             # labelled: bindings expected
NB_UNLABELLED=federation-unlabelled # right name, no label: nothing expected
NB_OTHER=notafed                    # label but wrong name: nothing expected
NB_HUB="system:serviceaccount:$NB_FED:jupyterhub"
NB_SPAWN=system:serviceaccount:mip-notebooks-system:mip-notebook-spawn-api
kubectl apply -f "$NB_CRD_BASE/notebooks.mip.ebrains.eu_notebooks.yaml" >/dev/null
kubectl apply -f "$NB_CRD_BASE/notebooks.mip.ebrains.eu_notebookprofiles.yaml" >/dev/null
kubectl apply --server-side --force-conflicts -f "$NB_RBAC" >/dev/null
for ns in "$NB_FED" "$NB_UNLABELLED" "$NB_OTHER"; do
  kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done
kubectl label namespace "$NB_FED" "$NB_OTHER" mip.namespace-type=federation --overwrite >/dev/null
# A binding as the admin-applied file used to create it (client-side apply, no
# label): the reconciler must adopt it in place.
kubectl -n "$NB_FED" create rolebinding mip-notebook-operator \
  --clusterrole=mip-notebook-operator \
  --serviceaccount=mip-notebooks-system:mip-notebook-operator \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
# The API server compiles the policies asynchronously; wait until it has seen
# them and reports no type-checking warnings.
for policy in mip-notebook-rbac-manager mip-notebook-rbac-manager-configmaps mip-jupyterhub-secrets; do
  kubectl wait --for=jsonpath='{.status.observedGeneration}'=1 \
    "validatingadmissionpolicy/$policy" --timeout=60s >/dev/null
  warnings=$(kubectl get validatingadmissionpolicy "$policy" \
               -o jsonpath='{.status.typeChecking.expressionWarnings}')
  [[ -z "$warnings" ]] || fail "policy $policy has type-checking warnings: $warnings"
done
sleep 3

KUBECTL="kubectl --as=$NB_MANAGER" sh "$NB_SCRIPT"
for rb in mip-notebook-operator mip-notebook-spawn-api; do
  kubectl -n "$NB_FED" get rolebinding "$rb" >/dev/null 2>&1 \
    || fail "reconciler did not create RoleBinding $rb in $NB_FED"
done
if kubectl -n "$NB_FED" get rolebinding mip-jupyterhub >/dev/null 2>&1; then
  fail "reconciler created the former hub RoleBinding mip-jupyterhub in $NB_FED"
fi
managed_by=$(kubectl -n "$NB_FED" get rolebinding mip-notebook-operator \
               -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}')
[[ "$managed_by" == "mip-notebook-rbac-manager" ]] \
  || fail "reconciler did not adopt the admin-created RoleBinding (managed-by='$managed_by')"
for ns in "$NB_UNLABELLED" "$NB_OTHER"; do
  if kubectl -n "$ns" get rolebinding mip-notebook-operator >/dev/null 2>&1; then
    fail "reconciler created a RoleBinding in $ns"
  fi
done
echo "OK: reconciler bound only $NB_FED and adopted the existing binding"
got=$(kubectl -n mip-notebooks-system get configmap mip-notebook-operator-watch \
        -o jsonpath='{.data.WATCH_NAMESPACES}')
[[ "$got" == "$NB_FED" ]] || fail "watch list is '$got', expected $NB_FED"
got=$(kubectl -n mip-notebooks-system get configmap mip-notebook-operator-watch \
        -o jsonpath='{.data.restarted_for}')
[[ "$got" == "$NB_FED" ]] || fail "restart marker is '$got', expected $NB_FED"
echo "OK: watch list = $NB_FED, operator restart recorded"

# The spawn API CA. Without an issued certificate the reconciler warns and distributes nothing.
if kubectl -n "$NB_FED" get configmap mip-notebooks-ca >/dev/null 2>&1; then
  fail "CA ConfigMap distributed although no certificate is issued"
fi
# cert-manager is not installed here: its CRDs (the release the e2e harness installs) and the
# CertificateRequests cert-manager would leave behind, shaped as cert-manager makes them (the
# Certificate named in an annotation, no label): one of the notebook CA that is not Ready, the
# current Ready one with a test CA in its status, a Ready one of another issuer and, newest of
# all, a Ready one of a ClusterIssuer with the same name. The reconciler must pick the Ready one
# of Issuer notebook-api-proxy-ca.
NB_CM_VERSION=$(sed -n 's/^CERT_MANAGER_VERSION=//p' "$REPO_ROOT/scripts/e2e/run-e2e.sh")
kubectl apply -f "https://github.com/cert-manager/cert-manager/releases/download/${NB_CM_VERSION}/cert-manager.crds.yaml" >/dev/null
NB_TEST_CA=$(printf -- '-----BEGIN CERTIFICATE-----\nnotebook-api-proxy smoke test\n-----END CERTIFICATE-----')
nb_request() { # $1 certificate, $2 revision, $3 issuer, $4 issuer kind (default Issuer)
  cat <<EOF
apiVersion: cert-manager.io/v1
kind: CertificateRequest
metadata:
  name: $1-$2
  annotations: {cert-manager.io/certificate-name: $1, cert-manager.io/certificate-revision: "$2"}
spec:
  request: $(printf 'smoke' | base64)
  issuerRef: {name: $3, kind: ${4:-Issuer}}
EOF
}
{ nb_request notebook-api-proxy 1 notebook-api-proxy-ca; echo ---
  nb_request mip-notebook-spawn-api 1 notebook-api-proxy-ca; echo ---
  nb_request other 1 other-issuer; } | kubectl -n mip-notebooks-system apply -f - >/dev/null
# Creation times have one-second resolution: this one must be the newest.
sleep 1
nb_request cluster 1 notebook-api-proxy-ca ClusterIssuer | kubectl -n mip-notebooks-system apply -f - >/dev/null
kubectl -n mip-notebooks-system patch certificaterequest notebook-api-proxy-1 --subresource=status \
  --type=merge -p "{\"status\":{\"ca\":\"$(printf 'stale' | base64)\",\"conditions\":[{\"type\":\"Ready\",\"status\":\"False\",\"reason\":\"Pending\",\"lastTransitionTime\":\"2026-01-01T00:00:00Z\"}]}}" >/dev/null
kubectl -n mip-notebooks-system patch certificaterequest mip-notebook-spawn-api-1 --subresource=status \
  --type=merge -p "{\"status\":{\"ca\":\"$(printf '%s\n' "$NB_TEST_CA" | base64 | tr -d '\n')\",\"conditions\":[{\"type\":\"Ready\",\"status\":\"True\",\"reason\":\"Issued\",\"lastTransitionTime\":\"2026-01-01T00:00:00Z\"}]}}" >/dev/null
for cr in other-1 cluster-1; do
  kubectl -n mip-notebooks-system patch certificaterequest "$cr" --subresource=status \
    --type=merge -p "{\"status\":{\"ca\":\"$(printf -- '-----BEGIN CERTIFICATE-----\nforeign\n-----END CERTIFICATE-----\n' | base64 | tr -d '\n')\",\"conditions\":[{\"type\":\"Ready\",\"status\":\"True\",\"reason\":\"Issued\",\"lastTransitionTime\":\"2026-01-01T00:00:00Z\"}]}}" >/dev/null
done
KUBECTL="kubectl --as=$NB_MANAGER" sh "$NB_SCRIPT"
got=$(kubectl -n "$NB_FED" get configmap mip-notebooks-ca -o jsonpath='{.data.ca\.crt}')
[[ "$got" == "$NB_TEST_CA"* ]] || fail "CA ConfigMap in $NB_FED holds '$got'"
for ns in "$NB_UNLABELLED" "$NB_OTHER"; do
  if kubectl -n "$ns" get configmap mip-notebooks-ca >/dev/null 2>&1; then
    fail "CA ConfigMap created in $ns"
  fi
done
echo "OK: spawn API CA from the Ready request distributed to $NB_FED only"

# The admission policies. Every request below is allowed by RBAC alone and must
# be refused by the named policy (server-side dry run as the account).
nb_denied() { # $1 account, $2 policy, $3 description; kubectl verb arguments follow; manifest on stdin
  local who=$1 policy=$2 what=$3 out; shift 3
  if out=$(kubectl --as="$who" "$@" --dry-run=server -f - 2>&1); then
    fail "admission allowed: $what"
  fi
  grep -q "$policy" <<<"$out" || fail "refused by something other than $policy ($what): $out"
  echo "OK: denied: $what"
}
# A value the CA rule accepts, on one line.
NB_TEST_PEM='-----BEGIN CERTIFICATE----- smoke'
nb_configmap() { # $1 namespace, $2 name, $3 key, $4 with the managed-by label (yes/no), $5 value (default x)
  cat <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: $2
  namespace: $1
EOF
  [[ "$4" == no ]] || echo '  labels: {app.kubernetes.io/managed-by: mip-notebook-rbac-manager}'
  echo "data: {$3: '${5:-x}'}"
}
nb_configmap "$NB_OTHER" mip-notebooks-ca ca.crt yes "$NB_TEST_PEM" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "CA ConfigMap in a namespace not named federation-*" create
nb_configmap "$NB_FED" other-name ca.crt yes "$NB_TEST_PEM" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "ConfigMap with another name" create
nb_configmap "$NB_FED" notebook-api-proxy-ca ca.crt yes "$NB_TEST_PEM" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "CA ConfigMap under its former name" create
nb_configmap "$NB_FED" mip-notebooks-ca other-key yes "$NB_TEST_PEM" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "CA ConfigMap with another key" create
nb_configmap "$NB_FED" mip-notebooks-ca ca.crt yes \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "CA ConfigMap whose ca.crt is not a PEM certificate" create
kubectl -n "$NB_UNLABELLED" create configmap mip-notebooks-ca --from-literal=ca.crt=x >/dev/null
nb_configmap "$NB_UNLABELLED" mip-notebooks-ca ca.crt no \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager-configmaps "delete of a CA ConfigMap it does not manage" delete

nb_binding() { # $1 namespace, $2 name, $3 ClusterRole, $4 subject name, $5 subject namespace
  cat <<EOF
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $2
  namespace: $1
  labels: {app.kubernetes.io/managed-by: mip-notebook-rbac-manager}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: $3}
subjects: [{kind: ServiceAccount, name: $4, namespace: $5}]
EOF
}
nb_binding "$NB_OTHER" mip-notebook-operator mip-notebook-operator mip-notebook-operator mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "binding in a namespace not named federation-*" create
nb_binding "$NB_UNLABELLED" mip-notebook-operator mip-notebook-operator mip-notebook-operator mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "binding in a federation-* namespace without the label" create
nb_binding "$NB_FED" mip-notebook-operator mip-notebook-operator jupyterhub "$NB_FED" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "operator binding with the hub as subject" create
nb_binding "$NB_FED" mip-notebook-spawn-api mip-notebook-spawn-api mip-notebook-spawn-api "$NB_FED" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "spawn API binding with a subject from another namespace" create
nb_binding "$NB_FED" other-name mip-notebook-spawn-api mip-notebook-spawn-api mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "binding named differently from its ClusterRole" create
nb_binding "$NB_FED" mip-notebook-spawn-api mip-notebook-spawn-api jupyterhub "$NB_FED" \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "spawn API binding with the hub as subject" create
nb_binding "$NB_FED" mip-notebook-spawn-api mip-notebook-spawn-api mip-notebook-operator mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "spawn API binding with the controller as subject" create
nb_binding "$NB_FED" admin admin mip-notebook-operator mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "binding to a ClusterRole outside the allow-list" create
nb_binding "$NB_FED" mip-notebook-spawn-api mip-notebook-spawn-api mip-notebook-spawn-api mip-notebooks-system \
  | sed '/managed-by/d' \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "binding without the managed-by label" create
# A binding with a managed name that the reconciler did not create may not be deleted by it.
kubectl -n "$NB_UNLABELLED" create rolebinding mip-notebook-spawn-api --clusterrole=mip-notebook-spawn-api \
  --serviceaccount=mip-notebooks-system:mip-notebook-spawn-api >/dev/null
nb_binding "$NB_UNLABELLED" mip-notebook-spawn-api mip-notebook-spawn-api mip-notebook-spawn-api mip-notebooks-system \
  | nb_denied "$NB_MANAGER" mip-notebook-rbac-manager "delete of a binding it does not manage" delete
# Gone again, so that the checks below see the spawn API unbound in $NB_UNLABELLED.
kubectl -n "$NB_UNLABELLED" delete rolebinding mip-notebook-spawn-api >/dev/null
# Control: the policy matches only the reconciler account.
nb_binding "$NB_UNLABELLED" mip-notebook-operator mip-notebook-operator mip-notebook-operator mip-notebooks-system \
  | kubectl create --dry-run=server -f - >/dev/null || fail "the policy matched a cluster administrator"
echo "OK: the policy constrains only the reconciler account"

# The spawn API may create the token Secrets and nothing else: <notebook>-<uid>-token, owned by
# that Notebook.
NB_UID=00000000-0000-4000-8000-000000000000
nb_secret() { # $1 name, $2 type ('' for none), $3 owning Notebook ('' for none)
  cat <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: $1
  namespace: $NB_FED
EOF
  # API validation requires this before any admission policy sees the request.
  [[ "$2" != kubernetes.io/service-account-token ]] \
    || echo '  annotations: {kubernetes.io/service-account.name: jupyterhub}'
  if [[ -n "$3" ]]; then
    cat <<EOF
  ownerReferences:
    - {apiVersion: notebooks.mip.ebrains.eu/v1alpha1, kind: Notebook, name: $3, uid: $NB_UID}
EOF
  fi
  [[ -z "$2" ]] || echo "type: $2"
  echo 'stringData: {token: x}'
}
nb_secret "jupyter-smoke-$NB_UID-token" '' jupyter-smoke \
  | kubectl --as="$NB_SPAWN" create --dry-run=server -f - >/dev/null \
  || fail "spawn API cannot create a token Secret"
echo "OK: spawn API can create jupyter-smoke-$NB_UID-token"
nb_secret keycloak-credentials '' jupyter-smoke \
  | nb_denied "$NB_SPAWN" mip-jupyterhub-secrets "Secret with another name" create
nb_secret "jupyter-other-$NB_UID-token" '' jupyter-smoke \
  | nb_denied "$NB_SPAWN" mip-jupyterhub-secrets "Secret named after another Notebook" create
nb_secret "smoke-$NB_UID-token" '' smoke \
  | nb_denied "$NB_SPAWN" mip-jupyterhub-secrets "Secret owned by a Notebook not named jupyter-*" create
nb_secret "jupyter-smoke-$NB_UID-token" kubernetes.io/service-account-token jupyter-smoke \
  | nb_denied "$NB_SPAWN" mip-jupyterhub-secrets "Secret of ServiceAccount token type" create
nb_secret "jupyter-smoke-$NB_UID-token" '' '' \
  | nb_denied "$NB_SPAWN" mip-jupyterhub-secrets "Secret without its Notebook owner" create

# Who can do what in the federation afterwards.
[[ "$(kubectl auth can-i create rolebindings -n "$NB_FED" --as="$NB_ARGO")" == "no" ]] \
  || fail "argocd-application-controller can create RoleBindings"
[[ "$(kubectl auth can-i bind clusterroles/mip-notebook-operator -n "$NB_FED" --as="$NB_ARGO")" == "no" ]] \
  || fail "argocd-application-controller can bind the notebook ClusterRole"
echo "OK: argocd-application-controller holds no RBAC write"
# Its write on Calico policies of the default tier: mip-notebook-api-access in
# mip-notebooks-system and nowhere else (Role argocd-mip-notebook-api-access of rbac.yaml, no rule
# in its ClusterRole). Calico is not installed here; these are the questions its API server asks
# for each request, on the pseudo-resource tier.networkpolicies: a create against the tier
# wildcard, the other verbs against the name in the request.
nb_tier_allowed() { # $1 verb, $2 namespace ('' for cluster-wide), $3 name; prints true or false
  kubectl create -o jsonpath='{.status.allowed}' -f - <<EOF
apiVersion: authorization.k8s.io/v1
kind: SubjectAccessReview
spec:
  user: $NB_ARGO
  resourceAttributes:
    {group: projectcalico.org, resource: tier.networkpolicies, verb: $1, namespace: "$2", name: "$3"}
EOF
}
nb_tier_expect() { # $1 expected (true/false), $2 verb, $3 namespace, $4 name
  [[ "$(nb_tier_allowed "$2" "$3" "$4")" == "$1" ]] \
    || fail "argocd-application-controller: $2 Calico policy '$4' in '${3:-all namespaces}' is not $1"
}
nb_tier_expect true create mip-notebooks-system 'default.*'
for verb in update patch delete; do
  nb_tier_expect true "$verb" mip-notebooks-system mip-notebook-api-access
  nb_tier_expect false "$verb" mip-notebooks-system other-policy
  nb_tier_expect false "$verb" mip-notebooks-system 'default.*'
  nb_tier_expect false "$verb" "$NB_FED" mip-notebook-api-access
done
for ns in "$NB_FED" kube-system ''; do
  nb_tier_expect false create "$ns" 'default.*'
done
echo "OK: argocd-application-controller writes Calico policies only in mip-notebooks-system"
[[ "$(kubectl auth can-i create rolebindings -n kube-system --as="$NB_MANAGER")" == "yes" ]] \
  || fail "RBAC of the reconciler changed: the admission policy, not RBAC, is meant to scope it"
for verb in "create pods" "create notebooks.notebooks.mip.ebrains.eu" "create secrets"; do
  # shellcheck disable=SC2086  # verb and resource
  [[ "$(kubectl auth can-i $verb -n "$NB_FED" --as="$NB_HUB")" == "no" ]] \
    || fail "jupyterhub can $verb in $NB_FED"
done
echo "OK: jupyterhub holds no Kubernetes rights in $NB_FED"
[[ "$(kubectl auth can-i create pods -n "$NB_FED" \
        --as=system:serviceaccount:mip-notebooks-system:mip-notebook-operator)" == "yes" ]] \
  || fail "notebook operator cannot create pods in $NB_FED"
[[ "$(kubectl auth can-i create pods -n "$NB_UNLABELLED" \
        --as=system:serviceaccount:mip-notebooks-system:mip-notebook-operator)" == "no" ]] \
  || fail "notebook operator can create pods in $NB_UNLABELLED"
echo "OK: notebook operator creates pods only where bound"

# The spawn API account: Notebooks and their token Secrets where bound, never pods or reads of
# Secrets (its Secrets: mip-jupyterhub-secrets, above).
[[ "$(kubectl auth can-i create notebooks.notebooks.mip.ebrains.eu -n "$NB_FED" --as="$NB_SPAWN")" == "yes" ]] \
  || fail "spawn API cannot create Notebooks in $NB_FED"
[[ "$(kubectl auth can-i create notebooks.notebooks.mip.ebrains.eu -n "$NB_UNLABELLED" --as="$NB_SPAWN")" == "no" ]] \
  || fail "spawn API can create Notebooks in $NB_UNLABELLED"
for verb in "create pods" "list notebooks.notebooks.mip.ebrains.eu" "get secrets"; do
  # shellcheck disable=SC2086  # verb and resource
  [[ "$(kubectl auth can-i $verb -n "$NB_FED" --as="$NB_SPAWN")" == "no" ]] \
    || fail "spawn API can $verb in $NB_FED"
done
[[ "$(kubectl auth can-i create tokenreviews.authentication.k8s.io --as="$NB_SPAWN")" == "yes" ]] \
  || fail "spawn API cannot create TokenReviews"
echo "OK: spawn API creates Notebooks and token Secrets only where bound, no pods"

# The hub's spawn API token: valid for the audience mip-notebook-operator only, so the API
# server refuses it (a TokenReview without audiences checks against the API server's own).
kubectl -n "$NB_FED" create serviceaccount jupyterhub --dry-run=client -o yaml | kubectl apply -f - >/dev/null
nb_tok=$(kubectl -n "$NB_FED" create token jupyterhub --audience mip-notebook-operator --duration 10m)
nb_review() { # $1 audiences (JSON list); prints authenticated and the user name
  # --validate=false: client-side schema validation tries to list CRDs as $NB_SPAWN, which
  # intentionally holds no apiextensions rights; the API server still validates TokenReview.
  kubectl --as="$NB_SPAWN" create --validate=false -o jsonpath='{.status.authenticated} {.status.user.username}' -f - <<EOF
apiVersion: authentication.k8s.io/v1
kind: TokenReview
spec: {token: "$nb_tok", audiences: $1}
EOF
}
got=$(nb_review '[]')
[[ "$got" != true* ]] || fail "the API server accepts a token for audience mip-notebook-operator: $got"
got=$(nb_review '[mip-notebook-operator]')
[[ "$got" == "true $NB_HUB" ]] || fail "the spawn API audience does not authenticate the hub: '$got'"
echo "OK: the hub's spawn API token is refused by the API server, accepted for its audience"

# Prune: the namespace stops being a federation.
kubectl label namespace "$NB_FED" mip.namespace-type- >/dev/null
KUBECTL="kubectl --as=$NB_MANAGER" sh "$NB_SCRIPT"
for rb in mip-notebook-operator mip-notebook-spawn-api; do
  if kubectl -n "$NB_FED" get rolebinding "$rb" >/dev/null 2>&1; then
    fail "reconciler did not prune RoleBinding $rb from $NB_FED"
  fi
done
if kubectl -n "$NB_FED" get configmap mip-notebooks-ca >/dev/null 2>&1; then
  fail "reconciler did not prune its CA ConfigMap from $NB_FED"
fi
got=$(kubectl -n mip-notebooks-system get configmap mip-notebook-operator-watch \
        -o jsonpath='{.data.WATCH_NAMESPACES}')
[[ -z "$got" ]] || fail "watch list is '$got' after the last federation left"
echo "OK: reconciler pruned $NB_FED (bindings and CA ConfigMap) and emptied the watch list"
for ns in "$NB_FED" "$NB_UNLABELLED" "$NB_OTHER"; do
  kubectl delete namespace "$ns" --wait=false >/dev/null 2>&1 || true
done

step "Submariner route watchdog: admission policy and rights"
# base/mip-infrastructure/rbac/submariner-rbac.yaml is applied out-of-band in production. Its policy
# uses failurePolicy Fail: if it did not compile, every pod delete in submariner-operator would be
# refused, DaemonSet rollouts included.
SUBM_RBAC="$REPO_ROOT/base/mip-infrastructure/rbac/submariner-rbac.yaml"
SUBM_NS=submariner-operator
WATCHDOG_SA=submariner-gateway-route-watchdog
WATCHDOG="system:serviceaccount:$SUBM_NS:$WATCHDOG_SA"
WATCHDOG_IMAGE=$(sed -n 's/^ *image: *//p' "$REPO_ROOT/common/submariner/operator/gateway-route-watchdog.yaml" | head -n 1)
kubectl apply --server-side --force-conflicts -f "$SUBM_RBAC" >/dev/null
kubectl wait --for=jsonpath='{.status.observedGeneration}'=1 \
  validatingadmissionpolicy/submariner-gateway-route-watchdog --timeout=60s >/dev/null
warnings=$(kubectl get validatingadmissionpolicy submariner-gateway-route-watchdog \
             -o jsonpath='{.status.typeChecking.expressionWarnings}')
[[ -z "$warnings" ]] || fail "policy submariner-gateway-route-watchdog has type-checking warnings: $warnings"
[[ "$(kubectl auth can-i list pods -n "$SUBM_NS" --as="$WATCHDOG")" == "no" ]] \
  || fail "route watchdog can list pods"
[[ "$(kubectl auth can-i deletecollection pods -n "$SUBM_NS" --as="$WATCHDOG")" == "yes" ]] \
  || fail "route watchdog cannot deletecollection pods"
echo "OK: route watchdog may deletecollection pods and may not list them"

read -r -a workers <<<"$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' \
                           -o jsonpath='{.items[*].metadata.name}')"
node_a=${workers[0]}
node_b=${workers[1]}
smoke_pod() { # $1 name, $2 app label, $3 node; never runs anything, only has to exist
  kubectl apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $1
  namespace: $SUBM_NS
  labels: {app: $2}
spec:
  nodeName: $3
  containers: [{name: pause, image: registry.k8s.io/pause:3.10}]
EOF
}
smoke_pod smoke-routeagent-a submariner-routeagent "$node_a"
smoke_pod smoke-routeagent-b submariner-routeagent "$node_b"
smoke_pod smoke-gateway-a submariner-gateway "$node_a"
sleep 3

# Impersonation carries no node name, so the policy refuses every delete, the route agent's included.
for sel in app%3Dsubmariner-gateway app%3Dsubmariner-routeagent; do
  if out=$(kubectl --as="$WATCHDOG" delete --raw \
             "/api/v1/namespaces/$SUBM_NS/pods?labelSelector=$sel&dryRun=All" 2>&1); then
    fail "admission allowed: route watchdog deletes pods with $sel without a node name"
  fi
  grep -qF "ValidatingAdmissionPolicy 'submariner-gateway-route-watchdog'" <<<"$out" \
    || fail "refused by something other than submariner-gateway-route-watchdog ($sel): $out"
done
echo "OK: denied: route watchdog deletes without a node name"

# With its own pod-bound token, on node A: the route agent on node A only.
kubectl -n "$SUBM_NS" create serviceaccount "$WATCHDOG_SA" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: smoke-watchdog
  namespace: $SUBM_NS
spec:
  nodeName: $node_a
  serviceAccountName: $WATCHDOG_SA
  restartPolicy: Never
  containers:
    - name: probe
      image: $WATCHDOG_IMAGE
      command:
        - /bin/sh
        - -c
        - |
          try() {
            if kubectl delete --raw "/api/v1/namespaces/$SUBM_NS/pods?\$1&dryRun=All" >/dev/null 2>&1; then
              echo "\$2 allowed"
            else
              echo "\$2 denied"
            fi
          }
          try "labelSelector=app%3Dsubmariner-routeagent&fieldSelector=spec.nodeName%3D$node_a" own-routeagent
          try "labelSelector=app%3Dsubmariner-routeagent&fieldSelector=spec.nodeName%3D$node_b" other-routeagent
          try "labelSelector=app%3Dsubmariner-gateway" gateway
EOF
kubectl -n "$SUBM_NS" wait --for=jsonpath='{.status.phase}'=Succeeded pod/smoke-watchdog --timeout=180s >/dev/null \
  || fail "route watchdog probe did not finish: $(kubectl -n "$SUBM_NS" logs smoke-watchdog 2>&1 | tail -n 3)"
got=$(kubectl -n "$SUBM_NS" logs smoke-watchdog)
[[ "$got" == $'own-routeagent allowed\nother-routeagent denied\ngateway denied' ]] \
  || fail "route watchdog with its own token: $got"
echo "OK: with its pod-bound token the watchdog may delete only the route agent on its own node"

step "Submariner enrollment records: admission policy"
# base/mip-infrastructure/rbac/submariner-remote-admission.yaml is applied out-of-band in production. The
# records policy must compile and refuse a record from a service account; an administrator still writes it.
# The other policies of the file need the Submariner CRDs; verify-enrollment.sh checks them on the cluster.
kubectl apply --server-side --force-conflicts \
  -f "$REPO_ROOT/base/mip-infrastructure/rbac/submariner-remote-admission.yaml" >/dev/null
kubectl wait --for=jsonpath='{.status.observedGeneration}'=1 \
  validatingadmissionpolicy/submariner-remote-cluster-records --timeout=60s >/dev/null
warnings=$(kubectl get validatingadmissionpolicy submariner-remote-cluster-records \
             -o jsonpath='{.status.typeChecking.expressionWarnings}')
[[ -z "$warnings" ]] || fail "policy submariner-remote-cluster-records has type-checking warnings: $warnings"
sleep 3
# The gateway's ClusterRole allows configmaps create in every namespace; only the policy stops it.
GATEWAY="system:serviceaccount:$SUBM_NS:submariner-gateway"
if out=$(kubectl --as="$GATEWAY" -n submariner-k8s-broker create configmap cluster-smoke --dry-run=server 2>&1); then
  fail "admission allowed: the gateway account writes an enrollment record"
fi
grep -qF "ValidatingAdmissionPolicy 'submariner-remote-cluster-records'" <<<"$out" \
  || fail "refused by something other than submariner-remote-cluster-records: $out"
kubectl -n submariner-k8s-broker create configmap cluster-smoke --dry-run=server >/dev/null \
  || fail "an administrator cannot write an enrollment record"
echo "OK: service accounts may not write enrollment records; an administrator may"

step "All checks passed"
