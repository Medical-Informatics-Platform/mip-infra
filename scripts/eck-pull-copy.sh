#!/usr/bin/env bash
# scripts/eck-pull-copy.sh
#
# Pulls the copy of the Elasticsearch snapshots to a directory on a server outside the cluster
# (common/monitoring/eck/README.md, "Off-site copy"). Run it on that server, on a schedule,
# with a kubeconfig that holds the token of the account eck-snapshot-puller
# (base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml).
#
# Usage: KUBECONFIG=<puller kubeconfig> scripts/eck-pull-copy.sh <target directory>
#
# - Starts the export pod, waits until it holds the copy unchanged, and stops it at the end,
#   also on failure.
# - Copies only the files that the target does not have with the same size, and the file
#   `current`. It never deletes a file in the target: apply your own retention there.
# - Checks the sizes after the transfer, and writes <target>/.last-pull on success. Alert when
#   that file is older than two days.
#
# Needs bash, kubectl 1.30 or later, GNU find, sort, comm and tar (a Linux server).
set -euo pipefail

TARGET=${1:?usage: eck-pull-copy.sh <target directory>}
NAMESPACE=${NAMESPACE:-elastic-system}
STATEFULSET=${STATEFULSET:-eck-snapshot-export}
# How long to wait for the pod; it waits for a running copy or stage job to end.
WAIT_MINUTES=${WAIT_MINUTES:-60}
POD=${STATEFULSET}-0
EXPORT=(python /etc/lifecycle/snapshot_export.py)

k() { kubectl --namespace "$NAMESPACE" "$@"; }

mkdir -p "$TARGET"
work=$(mktemp -d)
stop() {
  if k scale statefulset "$STATEFULSET" --replicas=0 >/dev/null; then
    k wait pod "$POD" --for=delete --timeout=120s >/dev/null 2>&1 || true
  else
    echo "WARNING: could not scale $STATEFULSET to 0" >&2
  fi
  rm -rf "$work"
}
trap stop EXIT

# A fresh pod: one left by a run that did not end, or still stopping, holds no locks.
k scale statefulset "$STATEFULSET" --replicas=0 >/dev/null
k wait pod "$POD" --for=delete --timeout=120s >/dev/null 2>&1 || true
k scale statefulset "$STATEFULSET" --replicas=1 >/dev/null
deadline=$((SECONDS + WAIT_MINUTES * 60))
until k get pod "$POD" >/dev/null 2>&1; do
  [ "$SECONDS" -lt "$deadline" ] || { echo "The pod $POD was not created" >&2; exit 1; }
  sleep 5
done
k wait pod "$POD" --for=condition=Ready --timeout="$((deadline - SECONDS))s" >/dev/null

# "<size>\t<path>" of every file, in the copy and in the target.
k exec "$POD" -- "${EXPORT[@]}" list | LC_ALL=C sort >"$work/remote"
(cd "$TARGET" && find . -type f ! -name .last-pull -printf '%s\t%P\n') | LC_ALL=C sort >"$work/local"

# Missing or of another size, plus `current`, which changes when a new lineage starts.
{
  LC_ALL=C comm -23 "$work/remote" "$work/local" | cut -f2-
  if grep -q $'\tcurrent$' "$work/remote"; then echo current; fi
} | LC_ALL=C sort -u >"$work/wanted"

count=$(wc -l <"$work/wanted")
echo "Files to pull: $count"
if [ "$count" -gt 0 ]; then
  k exec -i "$POD" -- "${EXPORT[@]}" send <"$work/wanted" |
    tar --extract --file - --directory "$TARGET" --no-same-owner --no-same-permissions
fi

# Every file of the copy must now be in the target with its size.
(cd "$TARGET" && find . -type f ! -name .last-pull -printf '%s\t%P\n') | LC_ALL=C sort >"$work/local"
missing=$(LC_ALL=C comm -23 "$work/remote" "$work/local" | wc -l)
if [ "$missing" -gt 0 ]; then
  echo "PROBLEM: $missing files are missing or have another size in $TARGET" >&2
  LC_ALL=C comm -23 "$work/remote" "$work/local" | head -20 >&2
  exit 1
fi
date -u +%Y-%m-%dT%H:%M:%SZ >"$TARGET/.last-pull"
echo "OK: $(wc -l <"$work/remote") files in $TARGET"
