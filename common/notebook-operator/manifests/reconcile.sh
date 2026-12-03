#!/bin/sh
# reconcile.sh: per-federation state of the notebook stack, kept by one account.
#
# Runs as mip-notebook-rbac-manager (CronJob in mip-notebooks-system). The account, its RBAC and
# the ValidatingAdmissionPolicies that confine it are applied out-of-band from
# base/mip-infrastructure/notebook-operator/rbac.yaml. Every run is idempotent: the same objects
# are applied server-side, and what this account manages is removed from namespaces that are no
# longer federations.
#
#   1. Federation namespaces: named federation-*, labelled mip.namespace-type=federation (the
#      label is set by the federation-network-policies ApplicationSet, common/security/netpol.yaml).
#   2. In each: RoleBinding mip-notebook-operator (ClusterRole mip-notebook-operator to the
#      operator account), RoleBinding mip-notebook-spawn-api (ClusterRole mip-notebook-spawn-api
#      to the spawn API account), and ConfigMap mip-notebooks-ca (the CA the hub trusts for the
#      spawn API, read from a CertificateRequest status, never from a Secret). All labelled
#      app.kubernetes.io/managed-by=mip-notebook-rbac-manager.
#   3. Prune: managed RoleBindings and CA ConfigMaps in any other namespace (the ConfigMaps by
#      a named get per namespace; the account holds no cluster-wide list on ConfigMaps).
#   4. Operator watch list: ConfigMap mip-notebook-operator-watch, key WATCH_NAMESPACES, read by
#      the operator Deployment at start. It lists exactly the namespaces where the operator
#      binding exists: a watched namespace without it is a 403 that blocks the operator's cache
#      sync. When the list changes the operator pod is deleted and the Deployment recreates it;
#      the key restarted_for records the list the operator was last restarted for, so a failed
#      delete is retried on the next run.
#
# KUBECTL may be overridden, e.g. KUBECTL="kubectl --as=system:serviceaccount:..." in tests.
set -eu

MANAGER=mip-notebook-rbac-manager
OPERATOR_NS=mip-notebooks-system
OPERATOR_SA=mip-notebook-operator
SPAWN_API_SA=mip-notebook-spawn-api
STATE_CM=mip-notebook-operator-watch
CA_ISSUER=notebook-api-proxy-ca
CA_CM=mip-notebooks-ca
MANAGED="app.kubernetes.io/managed-by=${MANAGER}"
KUBECTL=${KUBECTL:-kubectl}

apply() {
  # shellcheck disable=SC2086  # KUBECTL may carry arguments
  $KUBECTL apply --server-side --field-manager="$MANAGER" --force-conflicts -f - >/dev/null
}

# Binding, ClusterRole and ServiceAccount (in the operator namespace) share one name.
binding() { # $1 namespace, $2 name
  cat <<MANIFEST
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: $2
  namespace: $1
  labels:
    app.kubernetes.io/managed-by: ${MANAGER}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: $2
subjects:
  - kind: ServiceAccount
    name: $2
    namespace: ${OPERATOR_NS}
MANIFEST
}

ca_configmap() { # $1 namespace, $2 CA certificate (PEM)
  cat <<MANIFEST
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${CA_CM}
  namespace: $1
  labels:
    app.kubernetes.io/managed-by: ${MANAGER}
data:
  ca.crt: |
$(printf '%s\n' "$2" | sed 's/^/    /')
MANIFEST
}

state_cm() { # $1 watch list, $2 list the operator was last restarted for
  cat <<MANIFEST
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${STATE_CM}
  namespace: ${OPERATOR_NS}
  labels:
    app.kubernetes.io/managed-by: ${MANAGER}
data:
  WATCH_NAMESPACES: "$1"
  restarted_for: "$2"
MANIFEST
}

state() { # $1 key of the state ConfigMap
  # shellcheck disable=SC2086
  $KUBECTL -n "$OPERATOR_NS" get configmap "$STATE_CM" -o jsonpath="{.data.$1}" 2>/dev/null || true
}

# 1. Federation namespaces, one per line. Active only: nothing can be created in a terminating
#    namespace. A failing list ends the run here, before anything is pruned. Namespace names are
#    DNS labels; the pattern keeps anything else out of the manifests above.
# shellcheck disable=SC2086
labelled=$($KUBECTL get namespaces -l mip.namespace-type=federation \
  --field-selector status.phase=Active \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
federations=$(printf '%s\n' "$labelled" | grep -E '^federation-[a-z0-9-]+$' | sort || true)
skipped=$(printf '%s\n' "$labelled" | grep -vE '^(federation-[a-z0-9-]+)?$' | tr '\n' ' ' || true)
[ -z "$skipped" ] || echo "WARN: labelled but not named federation-*, ignored: ${skipped}" >&2

#    The CA the hubs trust for the spawn API: status.ca of the newest Ready
#    CertificateRequest signed by Issuer notebook-api-proxy-ca (public material; no Secret is
#    read). Requests are matched by issuer, not by certificate: cert-manager names the
#    Certificate in an annotation, not a label, and keeps only the latest request of each
#    Certificate, so any one that is left will do; they all carry the same CA. The kind is part
#    of the match: a ClusterIssuer of the same name is another CA. Lines: kind/issuer, creation
#    time, Ready status, CA (base64).
# shellcheck disable=SC2086
ca=$($KUBECTL -n "$OPERATOR_NS" get certificaterequests.cert-manager.io \
  -o jsonpath='{range .items[*]}{.spec.issuerRef.kind}/{.spec.issuerRef.name} {.metadata.creationTimestamp} {.status.conditions[?(@.type=="Ready")].status} {.status.ca}{"\n"}{end}' 2>/dev/null \
  | awk -v issuer="Issuer/$CA_ISSUER" '$1 == issuer && $3 == "True" && $4 != "" { print $2, $4 }' \
  | sort | tail -1 | cut -d' ' -f2 | base64 -d 2>/dev/null || true)
case "$ca" in
  "-----BEGIN CERTIFICATE-----"*) ;;
  *) ca=""; echo "WARN: no Ready certificate request from issuer ${CA_ISSUER}; the CA ConfigMap is not distributed" >&2 ;;
esac

# 2. Bindings and the CA ConfigMap. One failure does not stop the others; the run ends non-zero
#    so the Job shows it.
rc=0
bound=""
#    The operator binding alone decides the watch list: a failed spawn API binding must not take
#    the namespace off it.
for ns in $federations; do
  if binding "$ns" "$OPERATOR_SA" | apply; then
    bound="${bound}${ns}
"
    echo "bound ${ns}"
  else
    echo "WARN: binding ${ns} failed" >&2
    rc=1
  fi
  binding "$ns" "$SPAWN_API_SA" | apply || { echo "WARN: ${SPAWN_API_SA} binding in ${ns} failed" >&2; rc=1; }
  if [ -n "$ca" ]; then
    ca_configmap "$ns" "$ca" | apply || { echo "WARN: ${CA_CM} in ${ns} failed" >&2; rc=1; }
  fi
done

# 3. Prune: managed objects outside the labelled set. The labelled set is used, not the bound
#    one, so a transient failure never removes working objects. Individual delete failures warn
#    and set rc=1 instead of aborting before step 4 (e.g. a leftover RoleBinding from an older
#    RBAC schema that this account may no longer delete).
# shellcheck disable=SC2086
managed_rbs=$($KUBECTL get rolebindings --all-namespaces -l "$MANAGED" \
  -o jsonpath='{range .items[*]}{.metadata.namespace} {.metadata.name}{"\n"}{end}')
while read -r ns name; do
  [ -n "$ns" ] || continue
  if ! printf '%s\n' "$federations" | grep -qx "$ns"; then
    # shellcheck disable=SC2086
    if $KUBECTL -n "$ns" delete rolebinding "$name" --ignore-not-found >/dev/null; then
      echo "pruned rolebinding ${ns}/${name}"
    else
      echo "WARN: pruning rolebinding ${ns}/${name} failed" >&2
      rc=1
    fi
  fi
done <<EOF
$managed_rbs
EOF
#    CA ConfigMap: a named get per namespace (no cluster-wide list of ConfigMaps). The copy
#    leaves every namespace that is not a federation.
# shellcheck disable=SC2086
all_ns=$($KUBECTL get namespaces -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
while read -r ns; do
  [ -n "$ns" ] || continue
  printf '%s\n' "$federations" | grep -qx "$ns" && continue
  # shellcheck disable=SC2086
  owner=$($KUBECTL -n "$ns" get configmap "$CA_CM" \
    -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2>/dev/null || true)
  [ "$owner" = "$MANAGER" ] || continue
  # shellcheck disable=SC2086
  if $KUBECTL -n "$ns" delete configmap "$CA_CM" --ignore-not-found >/dev/null; then
    echo "pruned configmap ${ns}/${CA_CM}"
  else
    echo "WARN: pruning configmap ${ns}/${CA_CM} failed" >&2
    rc=1
  fi
done <<EOF
$all_ns
EOF

# 4. Watch list and operator restart.
wanted=$(printf '%s' "$bound" | sort | tr '\n' ',' | sed 's/,$//')
current=$(state WATCH_NAMESPACES)
restarted=$(state restarted_for)
if [ "$wanted" != "$current" ]; then
  state_cm "$wanted" "$restarted" | apply
  echo "watch list: '${current}' -> '${wanted}'"
fi
if [ "$wanted" != "$restarted" ]; then
  # shellcheck disable=SC2086
  $KUBECTL -n "$OPERATOR_NS" delete pod -l "app.kubernetes.io/name=${OPERATOR_SA}" \
    --ignore-not-found --wait=false >/dev/null
  state_cm "$wanted" "$wanted" | apply
  echo "operator restarted for '${wanted}'"
fi
[ -n "$wanted" ] || echo "WARN: no federation namespace bound; the operator exits on an empty WATCH_NAMESPACES" >&2
exit $rc
