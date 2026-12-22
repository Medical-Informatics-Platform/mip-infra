#!/usr/bin/env bash
# scripts/e2e/run-e2e.sh
#
# Component-scoped e2e test against an ephemeral kind cluster, deploying
# through Argo CD exactly like production. A profile selects which component
# is deployed and verified:
#
#   exareme2     federation-A exareme2 (chart + images at the PR's pins)
#   mip-stack    federation-A exareme2 + mip-stack
#   eck          ECK operator (version from the PR's values) + ES + Kibana
#   haproxy      haproxy-public ingress + MetalLB + cert-manager + echo probe
#   datacatalog  datacatalog frontend/backend/db
#
# The committed Application manifests keep `targetRevision: main` (enforced
# by the check-main-revisions workflow). This script renders them and
# rewrites `main` to HEAD_SHA at runtime so Argo CD syncs the commit under
# test — the branch must therefore be pushed (Argo fetches it from GitHub).
#
# Usage:
#   PROFILE=exareme2 bash scripts/e2e/run-e2e.sh    # or: run-e2e.sh exareme2
#   KEEP=1 ...                                       # leave the cluster up
#   CLUSTER=foo ...                                  # custom kind cluster name
#   HEAD_SHA=<sha> ...                               # override commit to sync
#
# Requires: kind, kubectl, kustomize, docker, git, yq;
#           helm for the exareme2/mip-stack profiles.
set -euo pipefail

PROFILE=${PROFILE:-${1:-}}
case "$PROFILE" in
  exareme2|mip-stack|eck|haproxy|datacatalog) ;;
  *) echo "usage: PROFILE=<exareme2|mip-stack|eck|haproxy|datacatalog> $0" >&2; exit 2 ;;
esac

CLUSTER=${CLUSTER:-mip-e2e}
REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
KEEP=${KEEP:-0}

# shellcheck source=lib.sh
source "$REPO_ROOT/scripts/e2e/lib.sh"

# --- pinned tool/manifest versions (Renovate-managed, see renovate.json5) ---
# renovate: datasource=github-releases depName=cert-manager/cert-manager
CERT_MANAGER_VERSION=v1.22.0
# renovate: datasource=github-releases depName=metallb/metallb
METALLB_VERSION=v0.16.2

need kind; need kubectl; need kustomize; need docker; need git; need yq
case "$PROFILE" in exareme2|mip-stack) need helm ;; esac

HEAD_SHA=${HEAD_SHA:-$(git -C "$REPO_ROOT" rev-parse HEAD)}
[[ "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]] || fail "HEAD_SHA is not a 40-hex commit: '$HEAD_SHA'"

WORKDIR=$(mktemp -d)
cleanup() {
  local rc=$?
  rm -rf "$WORKDIR"
  # Reuse the shared teardown (honors KEEP); it exits with $rc for us.
  teardown_cluster "$rc"
}
trap cleanup EXIT

# ------------------------------- helpers -------------------------------------

# render_and_rewrite <kustomize-dir-or-manifest-file> <out-file> <min-rewrites>
#
# Renders the source and rewrites `targetRevision: main` to HEAD_SHA — but
# only on sources whose repoURL is this repo, so a future Application
# tracking another repo's `main` can never be pointed at a mip-infra commit.
# Then applies the check_zero pattern (cf. mip-dev-cluster's
# prepare-mip-infra-fork.sh): hard-fails if fewer than <min-rewrites> lines
# were rewritten, if any `targetRevision: main` survives (loud stop for the
# hypothetical other-repo case), or if the render references the private
# mip-deployments repo (unreachable from CI).
render_and_rewrite() {
  local src=$1 out=$2 expect=$3
  if [[ -d "$src" ]]; then
    kustomize build "$src" >"$out"
  else
    cp "$src" "$out"
  fi
  HEAD_SHA="$HEAD_SHA" yq -i '
    (.spec.source
      | select((.repoURL // "" | test("Medical-Informatics-Platform/mip-infra"))
               and .targetRevision == "main")
    ).targetRevision |= strenv(HEAD_SHA) |
    (.spec.sources[]?
      | select((.repoURL // "" | test("Medical-Informatics-Platform/mip-infra"))
               and .targetRevision == "main")
    ).targetRevision |= strenv(HEAD_SHA)
  ' "$out"

  local got
  got=$(grep -c "targetRevision: ${HEAD_SHA}" "$out" || true)
  if [[ "$got" -lt "$expect" ]]; then
    fail "expected >= $expect rewritten targetRevision lines in $src, got $got"
  fi
  if grep -nE 'targetRevision:[[:space:]]+main([[:space:]]|$)' "$out"; then
    fail "unrewritten 'targetRevision: main' remains in render of $src"
  fi
  if grep -n 'mip-deployments' "$out"; then
    fail "render of $src references the private mip-deployments repo"
  fi
  echo "OK: rewrote $got targetRevision line(s) to ${HEAD_SHA}"
}

# wait_app <application-name> [timeout-seconds]
#
# Waits until the Argo Application is Synced + Healthy. Fails fast (with
# repo-server logs) when error conditions persist across several polls —
# that is where a bad revision rewrite or an unfetchable SHA surfaces.
wait_app() {
  local app=$1 timeout=${2:-600}
  local deadline=$((SECONDS + timeout)) sync='' health='' conds='' err_polls=0
  while (( SECONDS < deadline )); do
    sync=$(kubectl -n "$NS" get application "$app" -o jsonpath='{.status.sync.status}' 2>/dev/null || true)
    health=$(kubectl -n "$NS" get application "$app" -o jsonpath='{.status.health.status}' 2>/dev/null || true)
    if [[ "$sync" == "Synced" && "$health" == "Healthy" ]]; then
      echo "OK: application $app is Synced/Healthy"
      return 0
    fi
    conds=$(kubectl -n "$NS" get application "$app" \
              -o jsonpath='{range .status.conditions[*]}{.type}: {.message}{"\n"}{end}' 2>/dev/null || true)
    if grep -qE 'ComparisonError|InvalidSpecError' <<<"$conds"; then
      err_polls=$((err_polls + 1))
      # 3 min of consecutive errors: long enough to ride out the cold first
      # clone of a chart repo, short enough to fail fast on a bad SHA.
      if (( err_polls >= 18 )); then
        echo "--- application $app conditions:" >&2
        echo "$conds" >&2
        kubectl -n "$NS" logs deploy/argocd-repo-server --tail=50 >&2 || true
        fail "application $app has persistent error conditions"
      fi
    else
      err_polls=0
    fi
    sleep 10
  done
  fail "timeout after ${timeout}s waiting for application $app (sync=${sync:-?} health=${health:-?})"
}

# ensure_probe <namespace> — long-lived in-cluster curl pod, one per namespace.
# A leftover pod from a previous KEEP=1 run may have Completed its sleep
# (restart=Never can never become Ready again), so recreate unless Running.
ensure_probe() {
  local ns=$1 phase
  phase=$(kubectl -n "$ns" get pod e2e-probe -o jsonpath='{.status.phase}' 2>/dev/null || true)
  if [[ -n "$phase" && "$phase" != "Running" && "$phase" != "Pending" ]]; then
    kubectl -n "$ns" delete pod e2e-probe --wait=true >/dev/null
    phase=""
  fi
  if [[ -z "$phase" ]]; then
    kubectl -n "$ns" run e2e-probe --image="$PROBE_IMAGE" \
      --restart=Never --command -- sleep 3600 >/dev/null
  fi
  kubectl -n "$ns" wait pod/e2e-probe --for=condition=Ready --timeout=120s >/dev/null
}

# probe_curl <namespace> <curl-args...> — curl from inside the cluster;
# -f makes non-2xx a failure.
probe_curl() {
  local ns=$1; shift
  kubectl -n "$ns" exec e2e-probe -- curl -fsS --max-time 15 "$@"
}

# assert_body <namespace> <url> <grep -E pattern> <description> [curl-args...]
#
# Service-level truth: asserts response *content*, not just the status code.
assert_body() {
  local ns=$1 url=$2 pattern=$3 desc=$4 body
  shift 4
  if ! body=$(probe_curl "$ns" "$@" "$url"); then
    fail "$desc: request to $url failed"
  fi
  if ! grep -qE "$pattern" <<<"$body"; then
    echo "--- response body (truncated):" >&2
    head -c 500 <<<"$body" >&2; echo >&2
    fail "$desc: response from $url does not match /$pattern/"
  fi
  echo "OK: $desc"
}

# retry <attempts> <sleep-seconds> <description> <command...>
retry() {
  local attempts=$1 pause=$2 desc=$3 i
  shift 3
  for (( i = 1; i <= attempts; i++ )); do
    if "$@"; then return 0; fi
    (( i < attempts )) && sleep "$pause"
  done
  fail "$desc (gave up after $attempts attempts)"
}

assert_pvcs_bound() {
  local ns=$1 pvc phase
  local pvcs
  pvcs=$(kubectl -n "$ns" get pvc -o name)
  [[ -n "$pvcs" ]] || fail "no PVCs found in $ns"
  for pvc in $pvcs; do
    phase=$(kubectl -n "$ns" get "$pvc" -o jsonpath='{.status.phase}')
    [[ "$phase" == "Bound" ]] || fail "$ns/$pvc is $phase, expected Bound"
    echo "OK: $ns/$pvc Bound"
  done
}

# ------------------------- federation deploy (shared) -------------------------

FED_NS_TARGET=federation-a

deploy_federation_apps() {
  step "Create federation-a AppProject"
  # Not part of projects/static/ — in production it is generated by the
  # mip-argo-projects-of-federations ApplicationSet from this chart (whose
  # defaults are federation-a already).
  helm template "$REPO_ROOT/projects/templates/federation" | kubectl apply -f -

  step "Create CI secrets (federation)"
  bash "$REPO_ROOT/scripts/e2e/ci-secrets.sh" federation

  step "Render federation overlay + rewrite revisions to PR head"
  # 2 = the $values self-reference of each of the two shared-apps Applications.
  render_and_rewrite "$REPO_ROOT/tests/e2e/federation" "$WORKDIR/federation.yaml" 2

  if [[ "$PROFILE" == "exareme2" ]]; then
    step "Apply federation-a-exareme2 Application"
    yq 'select(.metadata.name == "federation-a-exareme2")' "$WORKDIR/federation.yaml" \
      | kubectl apply -f -
  else
    step "Apply federation-a Applications (exareme2 + mip-stack)"
    kubectl apply -f "$WORKDIR/federation.yaml"
  fi
}

check_exareme2() {
  step "Wait for federation-a-exareme2 to be Synced/Healthy"
  # Healthy implies the controller readinessProbe (/healthcheck, which itself
  # verifies the worker landscape) and the worker exec-healthchecks pass.
  wait_app federation-a-exareme2 900

  step "Verify exareme2 workloads"
  wait_rollouts "$FED_NS_TARGET" 120s \
    deploy/exaflow-controller-deployment \
    statefulset/exaflow-localworker \
    deploy/exaflow-aggregation-server-deployment
  assert_pvcs_bound "$FED_NS_TARGET"

  step "Verify exareme2 service responses"
  ensure_probe "$FED_NS_TARGET"
  # /healthcheck returns 200 only when the controller can reach its workers.
  probe_curl "$FED_NS_TARGET" "http://exaflow-controller-service:5000/healthcheck" >/dev/null \
    || fail "exaflow controller /healthcheck failed"
  echo "OK: exaflow controller /healthcheck (controller sees its workers)"
  assert_body "$FED_NS_TARGET" "http://exaflow-controller-service:5000/specifications/algorithms" \
    '"name"' "exaflow /specifications/algorithms returns a non-empty algorithm list"
}

check_mip_stack() {
  step "Wait for federation-a-mip-stack to be Synced/Healthy"
  wait_app federation-a-mip-stack 900

  step "Verify mip-stack workloads"
  # The chart defines no probes on platform-ui/backend, so Argo 'Healthy' is
  # weak here — rollout status + direct service checks below carry the signal.
  wait_rollouts "$FED_NS_TARGET" 300s \
    deploy/platform-backend \
    deploy/platform-ui \
    statefulset/exaflow-rabbitmq

  step "Verify postgres accepts connections"
  retry 12 10 "postgres not ready" \
    kubectl -n "$FED_NS_TARGET" exec deploy/platform-backend -c platform-backend-db -- \
      pg_isready -p 5432 -U postgres

  step "Verify mip-stack service responses"
  ensure_probe "$FED_NS_TARGET"
  # Exaflow connects to RabbitMQ asynchronously; retry until the consumer is
  # connected and consuming with the exaflow-rabbitmq Secret credentials.
  local rmq_body rmq_ok=0 attempt
  for attempt in $(seq 1 18); do
    if rmq_body=$(probe_curl "$FED_NS_TARGET" "http://exaflow-controller-service:5000/healthcheck/rabbitmq" 2>/dev/null) \
       && grep -qE '"connected":[[:space:]]*true' <<<"$rmq_body" \
       && grep -qE '"consuming":[[:space:]]*true' <<<"$rmq_body"; then
      echo "OK: exaflow controller connected to and consuming from RabbitMQ"
      rmq_ok=1
      break
    fi
    sleep 5
  done
  if [[ "$rmq_ok" != "1" ]]; then
    echo "--- /healthcheck/rabbitmq last response: ${rmq_body:-<none>}" >&2
    fail "exaflow controller did not connect/consume from RabbitMQ"
  fi
  assert_body "$FED_NS_TARGET" "http://platform-ui:80/" \
    '<html|<!DOCTYPE|<!doctype' "platform-ui serves the frontend"
  # Backend endpoint layout varies across versions; accept the first known
  # path that answers 2xx with content. All of them require the backend to
  # be up with its DB connection established.
  local path body ok=0
  for attempt in $(seq 1 18); do
    for path in /services/algorithms /services/actuator/health /actuator/health; do
      if body=$(probe_curl "$FED_NS_TARGET" "http://platform-backend-service:8080${path}" 2>/dev/null) \
         && [[ -n "$body" ]]; then
        echo "OK: platform-backend answered on ${path}"
        ok=1
        break 2
      fi
    done
    sleep 10
  done
  if [[ "$ok" != "1" ]]; then
    kubectl -n "$FED_NS_TARGET" logs deploy/platform-backend -c platform-backend --tail=100 >&2 || true
    fail "platform-backend did not answer on any known endpoint"
  fi
}

# --------------------------------- profiles -----------------------------------

profile_exareme2() {
  deploy_federation_apps
  check_exareme2
}

profile_mip_stack() {
  deploy_federation_apps
  # mip-stack consumes exaflow-controller-service in the same namespace, so
  # the (already-merged) exareme2 baseline is deployed alongside.
  check_exareme2
  check_mip_stack
}

profile_eck() {
  step "Install ECK operator at the version pinned in the PR's values"
  local op_ver
  op_ver=$(yq '.operator.version' "$REPO_ROOT/common/monitoring/eck/values.yaml")
  [[ "$op_ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "cannot parse operator.version from eck values: '$op_ver'"
  kubectl apply --server-side -f "https://download.elastic.co/downloads/eck/${op_ver}/crds.yaml"
  kubectl apply --server-side -f "https://download.elastic.co/downloads/eck/${op_ver}/operator.yaml"
  kubectl -n elastic-system rollout status statefulset/elastic-operator --timeout=300s

  step "Apply eck-stack Application (CI overlay: shrunk values)"
  render_and_rewrite "$REPO_ROOT/tests/e2e/eck" "$WORKDIR/eck.yaml" 1
  # operator.yaml above creates elastic-system without the labels of the Application's
  # managedNamespaceMetadata. Argo CD 3.6 then hangs when its sync adds them ("waiting for
  # healthy state of /Namespace/elastic-system", argoproj/argo-cd#31436) and does not retry the
  # revision. In production the namespace already carries the labels. Set them here first, as
  # the Application declares them.
  local ns_labels
  ns_labels=$(yq 'select(.kind == "Application" and .metadata.name == "eck-stack")
    | .spec.syncPolicy.managedNamespaceMetadata.labels | to_entries | .[] | .key + "=" + .value' \
    "$WORKDIR/eck.yaml")
  [[ -n "$ns_labels" ]] || fail "no managedNamespaceMetadata labels in the eck-stack Application"
  # shellcheck disable=SC2086  # one argument per label
  kubectl label namespace elastic-system --overwrite $ns_labels
  # The Role of the snapshot copy job, applied by hand in production too. kind has no
  # VolumeSnapshot API, so the job falls back to making the repository read-only.
  kubectl apply -f "$REPO_ROOT/base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml"
  # The admission policy that keeps the snapshot claims from being deleted, and the RBAC of the
  # platform health job, applied by hand too.
  kubectl apply -f "$REPO_ROOT/base/mip-infrastructure/rbac/eck-snapshot-admission.yaml"
  kubectl apply -f "$REPO_ROOT/base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml"
  kubectl apply -f "$WORKDIR/eck.yaml"
  # The kind storage classes bind a volume only when a pod uses it (WaitForFirstConsumer), and
  # only the snapshot copy job uses the copy volume, once a day. A Pending claim keeps the
  # Application Progressing, so a pod that only mounts the claims binds them. It mounts the
  # repository claim too: on kind both must be on the node of the copy job. The Ceph storage
  # classes in production bind at once.
  retry 60 5 "Argo CD did not create the claim elasticsearch-snapshots-copy" \
    kubectl -n elastic-system get pvc elasticsearch-snapshots-copy -o name
  kubectl -n elastic-system apply -f - <<MANIFEST
apiVersion: v1
kind: Pod
metadata:
  name: e2e-bind-snapshot-volumes
spec:
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 65534
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: bind
      image: $PROBE_IMAGE
      command: ["true"]
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: [ALL]}
      volumeMounts:
        - {name: repository, mountPath: /repository, readOnly: true}
        - {name: copy, mountPath: /copy, readOnly: true}
  volumes:
    - name: repository
      persistentVolumeClaim: {claimName: elasticsearch-snapshots, readOnly: true}
    - name: copy
      persistentVolumeClaim: {claimName: elasticsearch-snapshots-copy, readOnly: true}
MANIFEST
  # Argo ships built-in Lua health for Elastic CRDs, so Healthy already
  # means the ES cluster reports green — asserted explicitly below anyway.
  wait_app eck-stack 900

  step "Verify Elasticsearch/Kibana CRD-reported health"
  # yellow is the healthy steady state of a 1-node cluster: replicas of
  # system indices (e.g. Kibana's) can never assign. Red is the failure.
  retry 42 10 "elasticsearch not green/yellow" \
    bash -c "kubectl -n elastic-system get elasticsearch elasticsearch-sample -o jsonpath='{.status.health}' | grep -qE '^(green|yellow)$'"
  echo "OK: elasticsearch CR reports green/yellow"
  retry 42 10 "kibana not green" \
    bash -c "[[ \"\$(kubectl -n elastic-system get kibana kibana-sample -o jsonpath='{.status.health}')\" == green ]]"
  echo "OK: kibana CR reports green"

  step "Verify ES + Kibana APIs from inside the cluster"
  ensure_probe elastic-system
  local es_pw
  es_pw=$(kubectl -n elastic-system get secret elasticsearch-sample-es-elastic-user \
            -o jsonpath='{.data.elastic}' | base64 -d)
  assert_body elastic-system "https://elasticsearch-sample-es-http:9200/_cluster/health" \
    '"status":"(green|yellow)"' "ES /_cluster/health reports green/yellow" -k -u "elastic:${es_pw}"
  # Service truth beyond cluster color: write a document and search it back.
  probe_curl elastic-system -k -u "elastic:${es_pw}" \
    -X POST -H 'Content-Type: application/json' -d '{"probe":"e2e"}' \
    "https://elasticsearch-sample-es-http:9200/e2e-smoke/_doc?refresh=true" >/dev/null \
    || fail "ES rejected a document write"
  assert_body elastic-system \
    "https://elasticsearch-sample-es-http:9200/e2e-smoke/_search?q=probe:e2e" \
    '"value":[1-9]' "ES indexes and finds a written document" -k -u "elastic:${es_pw}"
  assert_body elastic-system "https://kibana-sample-kb-http:5601/api/status" \
    '"level":"available"' "Kibana /api/status reports available" -k -u "elastic:${es_pw}"

  step "Verify that the snapshot claims cannot be deleted"
  local claim out
  for claim in elasticsearch-snapshots elasticsearch-snapshots-copy; do
    if out=$(kubectl -n elastic-system delete pvc "$claim" --dry-run=server 2>&1); then
      fail "the claim $claim can be deleted: $out"
    fi
    grep -q eck-snapshot-claims <<<"$out" || fail "deleting $claim failed for another reason: $out"
  done
  # A collection delete, as the deletion of the namespace does it, sends no name.
  if out=$(kubectl delete --raw \
    "/api/v1/namespaces/elastic-system/persistentvolumeclaims?dryRun=All&labelSelector=app.kubernetes.io%2Fname%3Delasticsearch-snapshots" 2>&1); then
    fail "a collection delete can delete the snapshot claims: $out"
  fi
  grep -q eck-snapshot-claims <<<"$out" || fail "the collection delete failed for another reason: $out"
  echo "OK: the admission policy refuses to delete the snapshot claims, also in a collection delete"

  # Names of the Jobs and indices of this run, so that a kept cluster can run the test again.
  local run
  run=$(date +%s)
  local es=https://elasticsearch-sample-es-http:9200 es_auth=(-k -u "elastic:${es_pw}")
  local body

  step "Verify retention: snapshot repository, snapshot policy, ILM policies"
  # Run the lifecycle CronJob once instead of waiting for its schedule. It uses its own
  # file-realm user and ends with its health checks.
  run_job eck-lifecycle "e2e-lifecycle-$run" 300
  grep -q '^Health: OK' <<<"$JOB_LOG" || fail "the lifecycle job found problems"
  assert_body elastic-system "$es/_snapshot/mip-snapshots" \
    '"location":"/usr/share/elasticsearch/snapshots/mip-snapshots"' \
    "the repository is a subdirectory of the volume" "${es_auth[@]}"
  assert_body elastic-system "$es/_snapshot/mip-snapshots/_verify" '"nodes"' \
    "every ES node can write the snapshot repository" "${es_auth[@]}" -X POST
  assert_body elastic-system "$es/_ilm/policy/filebeat,metricbeat" \
    '"wait_for_snapshot":\{"policy":"daily-snapshots"\}' \
    "ILM policies delete only after a snapshot" "${es_auth[@]}"
  # An index that the snapshot policy selects (the Beats are off here), then one run of the policy.
  probe_curl elastic-system "${es_auth[@]}" \
    -X POST -H 'Content-Type: application/json' -d '{"probe":"e2e"}' \
    "$es/filebeat-e2e/_doc?refresh=true" >/dev/null \
    || fail "cannot write to the index filebeat-e2e"
  local snapshot
  snapshot=$(take_snapshot "$es" "${es_auth[@]}")
  echo "OK: snapshot $snapshot of the policy daily-snapshots succeeded"

  step "Verify that ILM rolls over and deletes with the privileges of the lifecycle user"
  # ILM acts with the privileges of the user that wrote the policy, eck-lifecycle. A data stream
  # on the policy filebeat is moved to the rollover step, then its first index to the delete
  # step (past wait_for_snapshot).
  local stream="filebeat-e2e-ilm-$run" first
  probe_curl elastic-system "${es_auth[@]}" -X PUT -H 'Content-Type: application/json' \
    -d "{\"index_patterns\":[\"$stream\"],\"data_stream\":{},\"priority\":500,\"template\":{\"settings\":{\"index.lifecycle.name\":\"filebeat\"}}}" \
    "$es/_index_template/e2e-ilm-$run" >/dev/null || fail "cannot create the index template e2e-ilm-$run"
  probe_curl elastic-system "${es_auth[@]}" -X POST -H 'Content-Type: application/json' \
    -d '{"@timestamp":"2026-01-01T00:00:00Z"}' "$es/$stream/_doc?refresh=true" >/dev/null \
    || fail "cannot write to the data stream $stream"
  body=$(probe_curl elastic-system "${es_auth[@]}" "$es/_data_stream/$stream") \
    || fail "cannot read the data stream $stream"
  first=$(yq -p json '.data_streams[0].indices[0].index_name' <<<"$body")
  # A new index waits in the phase new until the next ILM run (10 minutes) unless its policy
  # was just written: move it from there too.
  ilm_move "$es" "$first" '"name":"(complete|check-rollover-ready)"' \
    '{"phase":"hot","action":"rollover","name":"attempt-rollover"}' "${es_auth[@]}"
  ilm_move "$es" "$first" '"phase":"hot","action":"complete"' \
    '{"phase":"delete","action":"delete","name":"delete"}' "${es_auth[@]}"
  retry 30 2 "ILM did not delete $first" \
    bash -c "body=\$(kubectl -n elastic-system exec e2e-probe -- curl -fsS --max-time 15 $(printf '%q ' "${es_auth[@]}") \
      '$es/_data_stream/$stream') && ! grep -q '$first' <<<\"\$body\""
  echo "OK: ILM rolled $stream over and deleted $first"
  probe_curl elastic-system "${es_auth[@]}" -X DELETE "$es/_data_stream/$stream" >/dev/null \
    || fail "cannot delete the data stream $stream"
  probe_curl elastic-system "${es_auth[@]}" -X DELETE "$es/_index_template/e2e-ilm-$run" >/dev/null \
    || fail "cannot delete the index template e2e-ilm-$run"

  step "Verify the copy of the snapshot repository"
  run_job eck-snapshot-copy "e2e-snapshot-copy-$run" 300
  grep -q '(readonly) to /copy/mip-snapshots/' <<<"$JOB_LOG" \
    || fail "the copy job did not fall back to a read-only repository, or not into a lineage"
  grep -qE '^snapshots in the copy: [1-9]' <<<"$JOB_LOG" || fail "the copy holds no snapshot"
  echo "OK: the copy volume holds the snapshot"
  kubectl -n elastic-system logs "job/e2e-snapshot-copy-$run" -c view
  # The sidecar stores the time of the copy, which the lifecycle job checks.
  body=$(probe_curl elastic-system "${es_auth[@]}" "$es/eck-snapshot-copy-state/_doc/copy") \
    || fail "the copy job stored no result"
  grep -q '"lastSuccess"' <<<"$body" || fail "the stored copy result has no time: $body"
  echo "OK: the copy job stored the time of the copy"
  body=$(probe_curl elastic-system "${es_auth[@]}" "$es/_snapshot/mip-snapshots") \
    || fail "cannot read the repository settings"
  if grep -q readonly <<<"$body"; then fail "the repository is still read-only: $body"; fi
  take_snapshot "$es" "${es_auth[@]}" >/dev/null
  echo "OK: the repository is writable again after the copy"

  step "Verify the off-site pull with the account of the puller"
  kubectl apply -f "$REPO_ROOT/base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml"
  retry 10 2 "the token of the puller was not created" bash -c \
    "kubectl -n elastic-system get secret eck-snapshot-puller-token -o jsonpath='{.data.token}' | grep -q ."
  local puller=$WORKDIR/puller-kubeconfig admin token key lineage
  token=$(kubectl -n elastic-system get secret eck-snapshot-puller-token -o jsonpath='{.data.token}' | base64 -d)
  kubectl config view --raw --minify >"$puller"
  admin=$(KUBECONFIG=$puller kubectl config view -o jsonpath='{.users[0].name}')
  KUBECONFIG=$puller kubectl config set-credentials eck-snapshot-puller --token "$token" >/dev/null
  KUBECONFIG=$puller kubectl config set-context --current --user eck-snapshot-puller >/dev/null
  KUBECONFIG=$puller kubectl config unset "users.$admin" >/dev/null
  if KUBECONFIG=$puller kubectl -n elastic-system get secrets >/dev/null 2>&1; then
    fail "the puller can read Secrets"
  fi
  out=$(KUBECONFIG=$puller python3 "$REPO_ROOT/scripts/eck-pull-copy.py" "$WORKDIR/offsite" 2>&1) \
    || { echo "$out"; fail "the off-site pull failed"; }
  echo "$out"
  [[ -s $WORKDIR/offsite/.last-pull ]] || fail "the pull wrote no .last-pull"
  compgen -G "$WORKDIR/offsite/.pulls/*-01.json" >/dev/null || fail "the pull wrote no journal"
  # The server gets the copy encrypted, and view decrypts it with the key of the cluster.
  if grep -rlq '"snapshots"' "$WORKDIR/offsite" --exclude-dir=.pulls; then
    fail "a pulled generation is in clear"
  fi
  key=$(kubectl -n elastic-system get secret eck-snapshot-export-key -o jsonpath='{.data.key}' | base64 -d)
  lineage=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["current"])' "$WORKDIR/offsite/.last-pull")
  printf '%s' "$key" | KEY_FILE=/dev/stdin python3 "$REPO_ROOT/scripts/eck-pull-copy.py" \
    view "$WORKDIR/offsite" "$lineage" "$WORKDIR/offsite-restore" || fail "view could not decrypt the pull"
  grep -lq '"snapshots"' "$WORKDIR/offsite-restore"/index-* || fail "view gave no generation in clear"
  echo "OK: the pull is encrypted, and view decrypts it with the key of the cluster"
  out=$(KUBECONFIG=$puller python3 "$REPO_ROOT/scripts/eck-pull-copy.py" "$WORKDIR/offsite" 2>&1) \
    || { echo "$out"; fail "the second off-site pull failed"; }
  grep -qx 'Files to pull: 0' <<<"$out" || fail "the second pull fetched files again: $out"
  [[ $(kubectl -n elastic-system get statefulset eck-snapshot-export -o jsonpath='{.spec.replicas}') == 0 ]] \
    || fail "the pull did not scale the export StatefulSet back to 0"
  echo "OK: the puller pulled the copy, then nothing new, and stopped the export pod"
  # The admission policies let the puller run only list and send in the export pod, and
  # scale it only to 0 or 1.
  if out=$(KUBECONFIG=$puller kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=2 2>&1); then
    fail "the puller could scale the export StatefulSet to 2"
  fi
  grep -q eck-snapshot-puller-scale <<<"$out" || fail "a scale to 2 refused for another reason: $out"
  KUBECONFIG=$puller kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=1 >/dev/null
  retry 30 2 "the export pod did not get ready" bash -c "kubectl -n elastic-system get pod eck-snapshot-export-0 \
    -o jsonpath='{.status.conditions[?(@.type==\"Ready\")].status}' | grep -qx True"
  if out=$(KUBECONFIG=$puller kubectl -n elastic-system exec -c export eck-snapshot-export-0 -- id 2>&1); then
    fail "the puller could run another command in the export pod"
  fi
  grep -q eck-snapshot-puller-exec <<<"$out" || fail "another command refused for another reason: $out"
  KUBECONFIG=$puller kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=0 >/dev/null
  kubectl -n elastic-system wait --for=delete pod/eck-snapshot-export-0 --timeout=120s
  echo "OK: the puller can run no other command in the export pod, and scale it only to 0 or 1"

  step "Verify a restore from the copy"
  run_job eck-snapshot-stage "e2e-snapshot-list-$run" 300 ACTION=list
  grep -qE '^  index-[0-9]+: [1-9][0-9]* snapshots' <<<"$JOB_LOG" \
    || fail "the stage job lists no generation"
  run_job eck-snapshot-stage "e2e-snapshot-stage-$run" 300
  local staged=/usr/share/elasticsearch/snapshots/restore-staging restored="restored-$run-filebeat-e2e"
  probe_curl elastic-system "${es_auth[@]}" -X PUT -H 'Content-Type: application/json' \
    -d "{\"type\":\"fs\",\"settings\":{\"location\":\"$staged\",\"readonly\":true}}" \
    "$es/_snapshot/e2e-from-copy" >/dev/null || fail "cannot register the staged copy"
  assert_body elastic-system "$es/_snapshot/e2e-from-copy/_verify_integrity" '"result":"pass"' \
    "the staged copy passes the repository integrity check" "${es_auth[@]}" -X POST --max-time 120
  probe_curl elastic-system "${es_auth[@]}" -X POST -H 'Content-Type: application/json' \
    -d "{\"indices\":\"filebeat-e2e\",\"rename_pattern\":\"(.+)\",\"rename_replacement\":\"restored-$run-\$1\",\"ignore_index_settings\":[\"index.lifecycle.name\"]}" \
    "$es/_snapshot/e2e-from-copy/$snapshot/_restore?wait_for_completion=true" >/dev/null \
    || fail "cannot restore $snapshot from the staged copy"
  assert_body elastic-system "$es/$restored/_search?q=probe:e2e" '"value":[1-9]' \
    "the document restored from the copy is readable" "${es_auth[@]}"
  probe_curl elastic-system "${es_auth[@]}" -X DELETE "$es/$restored" >/dev/null \
    || fail "cannot delete the index $restored"
  probe_curl elastic-system "${es_auth[@]}" -X DELETE "$es/_snapshot/e2e-from-copy" >/dev/null \
    || fail "cannot unregister the staged copy"
  run_job eck-snapshot-stage "e2e-snapshot-clear-$run" 300 ACTION=clear

  step "Verify that the lifecycle job undoes changes"
  # An added phase, and a read-only repository with an expired lease, as a killed copy job
  # leaves it.
  probe_curl elastic-system "${es_auth[@]}" -X PUT -H 'Content-Type: application/json' \
    -d '{"policy":{"phases":{"hot":{"min_age":"0ms","actions":{"rollover":{"max_age":"1d","max_primary_shard_size":"10gb"}}},"warm":{"min_age":"1d","actions":{"readonly":{}}},"delete":{"min_age":"30d","actions":{"wait_for_snapshot":{"policy":"daily-snapshots"},"delete":{}}}}}}' \
    "$es/_ilm/policy/filebeat" >/dev/null || fail "cannot change the ILM policy filebeat"
  probe_curl elastic-system "${es_auth[@]}" -X PUT -H 'Content-Type: application/json' \
    -d '{"type":"fs","settings":{"location":"/usr/share/elasticsearch/snapshots/mip-snapshots","compress":true,"readonly":true,"eck_copy_lease_until":"2020-01-01T00:00:00+00:00","eck_copy_lease_holder":"e2e"}}' \
    "$es/_snapshot/mip-snapshots" >/dev/null || fail "cannot make the repository read-only"
  run_job eck-lifecycle "e2e-lifecycle-repair-$run" 300
  grep -q '^Health: OK' <<<"$JOB_LOG" || fail "the lifecycle job found problems"
  body=$(probe_curl elastic-system "${es_auth[@]}" "$es/_ilm/policy/filebeat") \
    || fail "cannot read the ILM policy filebeat"
  if grep -q '"warm"' <<<"$body"; then fail "the lifecycle job kept the added phase warm"; fi
  body=$(probe_curl elastic-system "${es_auth[@]}" "$es/_snapshot/mip-snapshots") \
    || fail "cannot read the repository settings"
  if grep -q readonly <<<"$body"; then fail "the lifecycle job left the repository read-only"; fi
  echo "OK: the lifecycle job removed the added phase and made the repository writable"

  step "Verify the platform health job"
  # kind has no Submariner and no federation here: the nodes are Ready, so all is well.
  run_job eck-platform-health "e2e-platform-health-$run" 120
  grep -q '^Platform health: OK' <<<"$JOB_LOG" || fail "the platform health job found problems"
  # A federation whose controller Service has no ready endpoint is down (graceMinutes is 0 here).
  local fake_fed="e2e-federation-$run"
  kubectl create namespace "$fake_fed"
  kubectl label namespace "$fake_fed" mip.namespace-type=federation
  kubectl -n "$fake_fed" create service clusterip exaflow-controller-service --tcp=5000:5000
  retry 30 2 "no EndpointSlice for the Service of $fake_fed" \
    kubectl -n "$fake_fed" get endpointslices -l kubernetes.io/service-name=exaflow-controller-service -o name
  run_job eck-platform-health "e2e-platform-health-down-$run" 120 --expect-failure
  grep -q "federation $fake_fed is down" <<<"$JOB_LOG" \
    || fail "the platform health job did not report the federation $fake_fed"
  echo "OK: the platform health job reports a federation that is down"
  kubectl delete namespace "$fake_fed" --wait=false
}

# run_job <cronjob> <job> <timeout-seconds> [--expect-failure] [NAME=VALUE...] — run a job from
# an eck CronJob in elastic-system, with the given environment of its first container, and wait
# for it to complete, or to fail with --expect-failure. Sets JOB_LOG to the log of its main
# container.
run_job() {
  local cronjob=$1 job=$2 timeout=$3 manifest pair condition=complete
  shift 3
  if [[ ${1:-} == --expect-failure ]]; then
    condition=failed
    shift
  fi
  # Without the owner reference: the CronJob would delete a finished test Job as soon as a
  # scheduled run passes its history limit, before its log is read.
  manifest=$(kubectl -n elastic-system create job --from="cronjob/$cronjob" "$job" \
    --dry-run=client -o yaml | yq 'del(.metadata.ownerReferences)')
  for pair in "$@"; do
    manifest=$(NAME="${pair%%=*}" VALUE="${pair#*=}" yq \
      '(.spec.template.spec.containers[0].env[] | select(.name == strenv(NAME))).value = strenv(VALUE)' \
      <<<"$manifest")
  done
  kubectl -n elastic-system apply -f - <<<"$manifest"
  if ! kubectl -n elastic-system wait --for=condition="$condition" "job/$job" --timeout="${timeout}s"; then
    kubectl -n elastic-system logs "job/$job" --all-containers >&2 || true
    fail "job $job did not end with $condition"
  fi
  JOB_LOG=$(kubectl -n elastic-system logs "job/$job")
  echo "$JOB_LOG"
}

# ilm_move <es-url> <index> <step pattern> <next step JSON> <curl-args...> — wait until the
# current ILM step of the index, as {"phase","action","name"}, matches the extended regular
# expression, then move it to the next step.
ilm_move() {
  local es=$1 index=$2 wait_for=$3 next=$4 current='' body
  shift 4
  for _ in $(seq 1 30); do
    if body=$(probe_curl elastic-system "$@" "$es/$index/_ilm/explain"); then
      current=$(yq -p json -o json -I0 \
        ".indices.\"$index\" | {\"phase\": .phase, \"action\": .action, \"name\": .step}" <<<"$body")
      grep -qE "$wait_for" <<<"$current" && break
    fi
    sleep 2
  done
  grep -qE "$wait_for" <<<"$current" || fail "$index is not at the ILM step $wait_for: $current"
  probe_curl elastic-system "$@" -X POST -H 'Content-Type: application/json' \
    -d "{\"current_step\":$current,\"next_step\":$next}" "$es/_ilm/move/$index" >/dev/null \
    || fail "cannot move $index to $next"
}

# take_snapshot <es-url> <curl-args...> — run the snapshot policy once, wait for success, and
# print the snapshot name.
take_snapshot() {
  local es=$1 snapshot
  shift
  snapshot=$(probe_curl elastic-system "$@" -X POST "$es/_slm/policy/daily-snapshots/_execute" \
    | sed -n 's/.*"snapshot_name":"\([^"]*\)".*/\1/p')
  [[ -n "$snapshot" ]] || fail "snapshot policy daily-snapshots did not start a snapshot"
  retry 30 5 "snapshot $snapshot did not succeed" \
    bash -c "kubectl -n elastic-system exec e2e-probe -- curl -fsS --max-time 15 $(printf '%q ' "$@") \
      '$es/_snapshot/mip-snapshots/$snapshot' | grep -q '\"state\":\"SUCCESS\"'"
  echo "$snapshot"
}

profile_haproxy() {
  step "Install cert-manager (the synced manifests contain cert-manager CRs)"
  kubectl apply --server-side -f \
    "https://github.com/cert-manager/cert-manager/releases/download/${CERT_MANAGER_VERSION}/cert-manager.yaml"
  wait_rollouts cert-manager 300s \
    deploy/cert-manager deploy/cert-manager-cainjector deploy/cert-manager-webhook

  # ACME account registration from an ephemeral CI cluster is best-effort
  # (shared runner egress IPs hit Let's Encrypt account rate limits), but
  # Argo's built-in health marks Ready=False ClusterIssuers Degraded, which
  # would block the Healthy wait below. CI-only: neutralize ClusterIssuer
  # health so ACME can never gate the profile. Their existence is still
  # asserted after the sync.
  step "CI-only: make ClusterIssuer health non-load-bearing"
  kubectl -n "$NS" patch configmap argocd-cm --type merge -p '{
    "data": {
      "resource.customizations.health.cert-manager.io_ClusterIssuer": "hs = {}\nhs.status = \"Healthy\"\nhs.message = \"e2e: ClusterIssuer health ignored (ACME is best-effort in CI)\"\nreturn hs\n"
    }
  }'

  step "Install MetalLB + production pool name with a CI /32"
  kubectl apply --server-side -f \
    "https://raw.githubusercontent.com/metallb/metallb/${METALLB_VERSION}/config/manifests/metallb-native.yaml"
  wait_rollouts metallb-system 300s deploy/controller daemonset/speaker
  # The admission webhook needs its cert injected before CRs apply cleanly.
  retry 12 10 "metallb webhook not admitting IPAddressPool" \
    kubectl apply -f "$REPO_ROOT/tests/e2e/kind/metallb-pool.yaml"

  step "Apply out-of-band haproxy RBAC (getting-started step 3)"
  kubectl create namespace ingress-nginx --dry-run=client -o yaml | kubectl apply -f -
  kubectl apply -f "$REPO_ROOT/base/mip-infrastructure/rbac/haproxy-public-rbac.yaml"

  step "Apply haproxy-public-ingress Application"
  render_and_rewrite "$REPO_ROOT/common/haproxy-ingress" "$WORKDIR/haproxy.yaml" 1
  kubectl apply -f "$WORKDIR/haproxy.yaml"
  # Healthy requires the LoadBalancer Service to get its IP from MetalLB, so
  # the pool shim is itself asserted by this wait.
  wait_app haproxy-public-ingress 600

  step "Verify controller, VIP and default certificate"
  kubectl -n ingress-nginx rollout status deploy/haproxy-public-controller --timeout=300s
  local lb_ip
  lb_ip=$(kubectl -n ingress-nginx get svc haproxy-public-controller \
            -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
  [[ "$lb_ip" == "148.187.143.44" ]] \
    || fail "LoadBalancer got '$lb_ip', expected the pinned 148.187.143.44"
  echo "OK: haproxy-public-controller holds the production VIP"
  kubectl -n ingress-nginx wait certificate/haproxy-public-default-tls \
    --for=condition=Ready --timeout=300s
  echo "OK: default certificate issued (self-signed issuer)"
  # ACME issuers must exist (synced); their Ready state is best-effort in CI.
  kubectl get clusterissuer letsencrypt-public letsencrypt-public-staging >/dev/null
  echo "OK: letsencrypt ClusterIssuers exist"

  step "Verify real ingress traffic against the echo backend"
  kubectl apply -f "$REPO_ROOT/common/haproxy-ingress/test-ingress.yaml"
  kubectl -n default rollout status deploy/test-haproxy-public --timeout=180s
  ensure_probe default
  # The production configmap enforces ssl-redirect, so :80 must answer with
  # a redirect — assert that production behavior instead of expecting content.
  retry 12 10 "haproxy :80 did not answer the ssl-redirect" \
    bash -c "kubectl -n default exec e2e-probe -- curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
      -H 'Host: test.example.com' http://haproxy-public-controller.ingress-nginx.svc:80/ \
      | grep -qE '^30[1278]$'"
  echo "OK: :80 redirects to https (ssl-redirect)"
  # Content assertion over https (-k: the default certificate is self-signed
  # for *.mip.chuv.cscs.ch); haproxy routes on the Host header.
  retry 12 10 "haproxy did not route test.example.com to the echo backend" \
    bash -c "kubectl -n default exec e2e-probe -- curl -fsSk --max-time 15 \
      -H 'Host: test.example.com' https://haproxy-public-controller.ingress-nginx.svc:443/ \
      | grep -q 'haproxy-public IngressClass Working'"
  echo "OK: Ingress -> backend content assertion passed (via https)"
  # Negative: an unknown Host must not reach the backend over https (on :80
  # it would just get the ssl-redirect). haproxy answers non-2xx -> curl -f fails.
  if probe_curl default -k -H 'Host: unknown.example.com' \
       "https://haproxy-public-controller.ingress-nginx.svc:443/" >/dev/null 2>&1; then
    fail "haproxy served an unknown Host (default backend leak?)"
  fi
  echo "OK: unknown Host is refused"
}

profile_datacatalog() {
  step "Create CI secrets (datacatalog)"
  bash "$REPO_ROOT/scripts/e2e/ci-secrets.sh" datacatalog

  step "Apply datacatalog Application"
  render_and_rewrite "$REPO_ROOT/tests/e2e/datacatalog" "$WORKDIR/datacatalog.yaml" 1
  kubectl apply -f "$WORKDIR/datacatalog.yaml"
  wait_app datacatalog 900

  step "Verify datacatalog workloads"
  local d
  for d in $(kubectl -n mip-common-datacatalog get deploy -o name); do
    kubectl -n mip-common-datacatalog rollout status "$d" --timeout=300s
  done
  assert_pvcs_bound mip-common-datacatalog

  step "Verify datacatalog service responses"
  ensure_probe mip-common-datacatalog
  assert_body mip-common-datacatalog "http://backend:8090/services/actuator/health" \
    '"status"[[:space:]]*:[[:space:]]*"UP"' "datacatalog backend actuator reports UP"
  assert_body mip-common-datacatalog "http://frontend:80/" \
    '<html|<!DOCTYPE|<!doctype' "datacatalog frontend serves the app"
}

# ---------------------------------- main --------------------------------------

step "e2e profile: $PROFILE (revision under test: $HEAD_SHA)"

step "Create kind cluster '$CLUSTER'"
ensure_kind_cluster

step "Start registry mirrors"
start_registry_mirrors

step "Apply Argo CD overlay"
install_argo_overlay

step "Wait for Argo CD HA workloads"
wait_argo_rollouts

step "Apply static AppProjects"
apply_static_appprojects

step "Apply kind StorageClass aliases"
kubectl apply -f "$REPO_ROOT/tests/e2e/kind/storageclasses.yaml"

case "$PROFILE" in
  exareme2)    profile_exareme2 ;;
  mip-stack)   profile_mip_stack ;;
  eck)         profile_eck ;;
  haproxy)     profile_haproxy ;;
  datacatalog) profile_datacatalog ;;
esac

step "All $PROFILE checks passed"
