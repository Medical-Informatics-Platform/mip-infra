# ECK Helm Chart for RKE2

This directory contains the ECK Helm chart. It targets managed RKE2 clusters where the Elastic Cloud on Kubernetes (ECK) operator already runs (Rancher installs it under `kube-system`); our resources are deployed in their own `elastic-system` namespace per platform policy. By default the chart provisions:

- A three-node Elasticsearch cluster plus Kibana.

Optional components (disabled by default):

- Filebeat and Metricbeat DaemonSets that forward cluster logs and metrics.
- The eck-notifier CronJob that pushes Kibana alert summaries to Microsoft Teams and Cisco Webex.

## Prerequisites

- Helm 3 and `kubectl` available locally.
- RKE2 cluster with access to the `elastic-system` namespace.
- ECK operator running cluster-wide.
  > **Note regarding the ECK Operator**: This chart does **not** install the operator because doing so requires cluster-admin privileges that shouldn't be granted to this standard monitoring deployment. If your hosting provider (like Rancher) already provides it, you are good to go. Otherwise, you must install the `common/elastic-operator` chart and its privileged namespace manually or include it in your infrastructure overlays before deploying this monitoring stack.
- Default StorageClass compatible with the sample workloads (defaults assume `ceph-corbo-rbd-hdd-retain` for Elasticsearch data and Beat state; 50Gi per ES node).
- A ReadWriteMany storage class for the snapshot repository (default `ceph-corbo-cephfs-retain`, 500Gi), and a storage class for its copy (default `ceph-corbo-rbd-hdd-retain`, 500Gi). See [Retention and backups](#retention-and-backups).
- Kubernetes 1.29 or later: the snapshot copy job uses a native sidecar container.
- Optional, for a copy from a CephFS snapshot of the repository: a VolumeSnapshotClass for the CephFS driver, and the Role of the copy job:

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml
  ```

  Without them, the repository is read-only during the copy. See [Copy of the repository](#copy-of-the-repository).
- Namespace prepared for Beats hostPath mounts (needed only if Beats are enabled and Pod Security Admission is enforced). Argo-managed installs via `common/monitoring/eck-stack.yaml` apply these labels automatically. For direct Helm installs, prepare the namespace manually:

  ```bash
  kubectl create namespace elastic-system
  kubectl label namespace elastic-system \
    pod-security.kubernetes.io/enforce=privileged \
    pod-security.kubernetes.io/audit=privileged \
    pod-security.kubernetes.io/warn=privileged --overwrite
  ```

- Secret `eck-eck-notifier-secrets` populated with Elasticsearch credentials plus Teams/Webex settings (required only if `alertNotifier.enabled=true`, see [Alert notifier configuration](#alert-notifier-configuration)).
- When Beats are enabled, apply the manual RBAC manifest (the chart does not template Beat RBAC resources):

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-beats-rbac.yaml
  ```

## Install / upgrade

```bash
helm upgrade --install eck . \
  --namespace elastic-system \
  --create-namespace \
  --skip-crds \
  --wait \
  --timeout 15m
```

> Helm 4 uses server-side apply by default. Because the ECK operator also mutates the CRs, add `--server-side=false` (or configure the same in Argo CD) for conflict-free upgrades.

Supply overrides through `--set`/`-f my-values.yaml` as usual.

## Customising values

All knobs live in `values.yaml`. Common overrides:

- `elasticsearch.*` – adjust resources, replica count, or the StorageClass. Default data volume is `50Gi` on `ceph-corbo-rbd-hdd-retain` (block storage; avoid CephFS for ES data).
- `kibana.ingress.*` – enable ingress, set hosts/TLS, or keep using port-forward.
- `observability.filebeat.*` / `observability.metricbeat.*` – enable and tune the DaemonSets. Filebeat keeps only namespaces whose name contains `federation`. Metricbeat scrapes node/system/apiserver plus federation pod metrics every 60s. Both use Generic Ephemeral Volumes for their `data` mounts by default (`ceph-corbo-rbd-hdd-retain` at 2Gi). Their retention is set by `lifecycle.*`, see [Retention and backups](#retention-and-backups).
- `lifecycle.*` – how long data stays searchable, the snapshot schedule and retention, the health checks, the snapshot repository volume and its copy.
- `alertNotifier.*` – enable notifier mode, then change the Cron schedule, PVC behaviour, secret names/keys, or Teams/Webex delivery. Note: the notifier PVC default `storageClassName` is `ceph-corbo-cephfs`.

Changing Elasticsearch `storageClassName` or replacing full disks requires deleting the Elasticsearch PVCs (and typically the Elasticsearch CR) so ECK can recreate volumes — volumeClaimTemplate storage class is immutable.

## Alert notifier configuration

The chart bundles the `alertNotifier` CronJob so Kibana alerts arrive in Microsoft Teams or Cisco Webex. Adjust the schedule, outputs, and credentials through values. A minimal override file could look like:

```yaml
# alert-notifier-values.yaml
alertNotifier:
  image:
    repository: registry.example.com/eck-notifier
    tag: latest
  schedule: "*/5 * * * *"
  es:
    index: ".internal.alerts-observability.logs.alerts-default-*"
    skipVerify: true
  teams:
    enabled: true
  webex:
    enabled: true
    roomId: ""          # leave empty to pull from the secret
    personEmail: ""
    tokenKey: webexBotToken
    roomIdKey: webexRoomId
  secret:
    create: false
    name: eck-eck-notifier-secrets

kibana:
  ingress:
    enabled: true
    hosts:
      - host: localhost
        path: /
        pathType: Prefix
  http:
    tls:
      selfSignedCertificate:
        disabled: true
  config:
    xpack.security.secureCookies: false
```

Deploy (or upgrade) the chart from the repository root:

```bash
helm upgrade --install eck common/monitoring/eck -f alert-notifier-values.yaml \
  --namespace elastic-system --create-namespace
```

### Secret

Populate the notifier secret so the CronJob can talk to Elasticsearch and your chat tools:

```bash
kubectl create secret generic eck-eck-notifier-secrets \
  -n elastic-system \
  --from-literal=es-url=https://elasticsearch-sample-es-http.elastic-system.svc:9200 \
  --from-literal=es-user=elastic \
  --from-literal=es-pass="<elastic-password>" \
  --from-literal=teams-webhook="https://outlook.office.com/webhook/..." \
  --from-literal=webexBotToken="<webex-bot-token>" \
  --from-literal=webexRoomId="Y2lzY29zcGFyazovL3VzL1JPT00v..."
```

If you prefer direct Webex messages, leave `webexRoomId` empty and set `alertNotifier.webex.personEmail` instead. Whenever Elasticsearch rotates the `elastic` password, regenerate the secret:

```bash
ES_PASS=$(kubectl get secret elasticsearch-sample-es-elastic-user \
  -n elastic-system \
  -o go-template='{{printf "%s" (index .data "elastic")}}' | base64 -d)

kubectl create secret generic eck-eck-notifier-secrets \
  -n elastic-system \
  --from-literal=es-url=https://elasticsearch-sample-es-http.elastic-system.svc:9200 \
  --from-literal=es-user=elastic \
  --from-literal=es-pass="$ES_PASS" \
  --from-literal=teams-webhook="https://outlook.office.com/webhook/..." \
  --from-literal=webexBotToken="<webex-bot-token>" \
  --from-literal=webexRoomId="Y2lzY29zcGFyazovL3VzL1JPT00v..." \
  --dry-run=client -o yaml | kubectl apply -f -
```

### Persistent state

The CronJob persists alert hashes under `/var/lib/eck-notifier/state.json` (PVC) so it only posts deltas. Override `alertNotifier.state.persistence.*` if you already have a claim or disable persistence for ephemeral deployments.

## Verifying the deployment

```bash
kubectl get elasticsearch -n elastic-system
kubectl get kibana -n elastic-system
# Optional (when enabled)
kubectl get beats.beat.k8s.elastic.co -n elastic-system
kubectl get cronjob eck-eck-notifier -n elastic-system
```

Fetch the autogenerated `elastic` password:

```bash
kubectl get secret elasticsearch-sample-es-elastic-user \
  -n elastic-system \
  -o go-template='{{printf "%s" (index .data "elastic")}}' | base64 -d; echo
```

## Accessing Kibana

Port-forward the service when you only need temporary access:

```bash
kubectl port-forward -n elastic-system svc/kibana-sample-kb-http 5601:5601
```

Then browse to `https://localhost:5601` (accept the self-signed cert warning) and log in with `elastic` plus the password above. To expose Kibana permanently, enable `kibana.ingress.enabled` and provide hosts/TLS values.

## Observability notes

Filebeat autodiscovers pods via hints and forwards container logs **only** for namespaces whose name contains `federation`. Metricbeat scrapes node/system/apiserver metrics cluster-wide and pod metrics only for those federation namespaces (60s period). They are disabled by default in `values.yaml` and enabled via `observability.*` in `common/monitoring/eck-stack.yaml`.

## Retention and backups

Logs and metrics are kept for one year: the last 30 days in Elasticsearch, where they can be searched, and all of them in daily snapshots.

| Part | Setting | Value |
| --- | --- | --- |
| ILM policies `filebeat` and `metricbeat` | `lifecycle.rollover`, `lifecycle.onlineDays` | A new index every day or at 10 GB per primary shard. Deleted 30 days after rollover, and only after a snapshot holds it |
| Snapshot policy `daily-snapshots` | `lifecycle.snapshots` | Every day at 01:30 UTC, indices `filebeat-*` and `metricbeat-*`. A snapshot is deleted after 365 days; at least 30 are kept |
| Snapshot repository `mip-snapshots` | `lifecycle.repositoryVolume` | The directory `mip-snapshots` on the volume `elasticsearch-snapshots`, 500Gi on `ceph-corbo-cephfs-retain` (ReadWriteMany). Every Elasticsearch node mounts the volume at `/usr/share/elasticsearch/snapshots` |
| Copy of the repository | `lifecycle.copy` | The directory `mip-snapshots` on the volume `elasticsearch-snapshots-copy`, 500Gi on `ceph-corbo-rbd-hdd-retain`. Only the CronJob `eck-snapshot-copy` mounts it. Daily at 04:30 UTC |
| Health checks | `lifecycle.health` | Every 6 hours, by the CronJob `eck-lifecycle` |

An index leaves Elasticsearch 30 days after rollover, but the snapshots that hold it stay for 365 days more. So every day of data can be restored for at least one year.

### The lifecycle job

The CronJob `eck-lifecycle` (`files/lifecycle.py`) runs every 6 hours. It writes the repository and the three policies through the Elasticsearch API when they are missing or differ from the values. Any difference counts, also an added phase or setting, so a policy changed by hand is written back at the next run. The Beats do not write their ILM policy (`setup.ilm.overwrite: false`).

Then it checks that backups work:

- the last snapshot did not fail, and the last successful one is less than 36 hours old;
- no index has waited more than 48 hours for a snapshot, and ILM shows no error;
- no Elasticsearch node uses more than 80% of its disk;
- the indicators `disk`, `ilm`, `slm` and `repository_integrity` of the Elasticsearch health report are green.

A failed check fails the job, and Argo CD shows the CronJob as Degraded. With `alertNotifier.enabled`, the job also sends the problems to the Teams and Webex targets of the [alert notifier](#alert-notifier-configuration). It mounts only those keys of the notifier Secret. The log shows the problems: `kubectl -n elastic-system logs job/<job>`.

The job, and the sidecar of the copy job, log in as the file-realm user `eck-lifecycle`, not as `elastic`. ECK creates the user from the Secret `eck-lifecycle-user`; the chart generates its password once. Its role can write the repository, the snapshot policy and the ILM policies, take snapshots, and read the cluster health and the ILM state of the Beats indices. SLM takes the scheduled snapshots with the privileges of the user that wrote the policy, so this user. It cannot delete a repository or a snapshot, read documents, or manage users. With the snapshot policy it could still shorten the retention: the copy protects against that.

### The repository volume

The repository volume holds the only copy of older data in Elasticsearch. Helm and Argo CD never delete it (`helm.sh/resource-policy: keep`, `Prune=false,Delete=false`), and the storage class keeps the volume when the claim is deleted. When it gets full, increase `lifecycle.repositoryVolume.size`: the storage class allows expansion.

If the claim was deleted, a new claim gets a new, empty volume. To use the old volume again, make it available and bind the claim to it:

```bash
kubectl get pv | grep elasticsearch-snapshots          # the old volume is Released
kubectl patch pv <volume> --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
# Then set spec.volumeName: <volume> in the claim, or create the claim with it.
```

### Commands

Through a port-forward to `elasticsearch-sample-es-http` and with the `elastic` password ([Verifying the deployment](#verifying-the-deployment)):

```bash
# Snapshots, newest last
curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_cat/snapshots/mip-snapshots?v&s=end_epoch"

# State of the policies
curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_slm/stats?pretty"
curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/filebeat-*,metricbeat-*/_ilm/explain?only_errors=true&pretty"

# Take a snapshot now
curl -sk -u "elastic:$ES_PASS" -X POST "https://localhost:9200/_slm/policy/daily-snapshots/_execute"
```

To search old data, restore its indices from a snapshot under a new name, and delete them when done. The restore drops the ILM policy of the indices (`ignore_index_settings`); otherwise ILM would delete them again after the next snapshot.

```bash
# Indices in one snapshot
curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_snapshot/mip-snapshots/<snapshot>?pretty" | grep '"indices"' -A40

# Restore the backing indices of one day as restored-<name>
curl -sk -u "elastic:$ES_PASS" -X POST -H 'Content-Type: application/json' \
  "https://localhost:9200/_snapshot/mip-snapshots/<snapshot>/_restore" -d '{
    "indices": ".ds-filebeat-*-2026.03.14-*",
    "include_global_state": false,
    "ignore_index_settings": ["index.lifecycle.name"],
    "rename_pattern": "(.+)",
    "rename_replacement": "restored-$1"
  }'

# Delete them when done. Elasticsearch deletes indices by full name only, so list them first.
# Restored backing indices are hidden, hence expand_wildcards=all.
curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_cat/indices/restored-*?h=index&expand_wildcards=all"
curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/<index>,<index>"
```

The restored indices need free disk space in Elasticsearch, about as much as they had when they were online.

### Copy of the repository

Elasticsearch can change and delete everything in its repository, and so can anyone with the `elastic` password. The copy is out of their reach: it is on its own volume, and only the CronJob `eck-snapshot-copy` mounts it. The pod has two containers:

- `view` (`files/snapshot_view.py`), a sidecar, gives a view of the repository that does not change during the copy, and ends it after the copy. It has the credentials of `eck-lifecycle` and a Kubernetes token. It does not mount the copy.
- `copy` (`files/snapshot_copy.py`) copies from that view. It has no credentials and no token, and uses no network.

Elastic supports two ways to back up a repository: copy an atomic snapshot of its file system, or stop all writes to it during the copy. A copy made while Elasticsearch writes may not be restorable. `lifecycle.copy.mode` chooses:

| Mode | View |
| --- | --- |
| `snapshot` | A VolumeSnapshot of the repository volume. On CephFS the snapshot appears read-only in the directory `.snap` of the mounted volume, and the copy reads it from there. Elasticsearch is not affected. The VolumeSnapshot is deleted after the copy |
| `readonly` | The repository is registered read-only during the copy, so snapshots and deletions that start then fail. The copy runs after the daily snapshot. The sidecar waits until no snapshot or deletion runs, and registers the repository writable again at the end |
| `auto` (default) | `snapshot` when the cluster can take one, `readonly` otherwise. The log of the `view` container says which |

`snapshot` needs a VolumeSnapshotClass for the CephFS driver (by default the class marked as default; or set `lifecycle.copy.volumeSnapshotClassName`) and the Role in [`eck-snapshot-copy-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml), applied by hand. Check with `kubectl get volumesnapshotclasses`.

In `readonly` mode, the repository settings also hold the time until when the copy may keep it read-only (`eck_copy_lease_until`): the job deadline, 12 hours. If the sidecar is killed before it ends the read-only state, the lifecycle job ends it after that time. A read-only repository without that setting, or with a longer one, is a problem in the health checks.

Each copy run:

1. Deletes from the copy the files that are older than 400 days and that the repository no longer has. A file the repository still has is still needed by a snapshot there. A data file is written when its index is first snapshot, and the last snapshot that holds it normally expires 30 + 365 days later. The cleanup runs first, so a full copy volume can recover.
2. Copies the files the copy does not have, and never overwrites a file. A snapshot deleted or changed in the repository therefore stays in the copy, with the older metadata generations `index-N` that list it. Data files are copied first and the `index-N` generations last, so a run stopped at the deadline leaves no generation without its files. The next run continues.
3. Does not copy `index.latest`, the only file Elasticsearch rewrites, or the `tests-*` directories of a repository verification.

Both jobs read and write only the directory `mip-snapshots` on each volume. The log of a run shows the files deleted and copied, the number of snapshots in the copy, the range of generations and the size: `kubectl -n elastic-system logs job/<job> -c copy`.

The copy is on the same Ceph cluster as Elasticsearch. It does not protect against the loss of that cluster, or against a Kubernetes administrator.

### Restore from the copy

The copy is never mounted by Elasticsearch. To restore from it, copy it to a staging volume that Elasticsearch mounts, and register that as a read-only repository. Nothing is written to the repository or to the copy.

1. Set `lifecycle.restore.enabled: true` in the values of `common/monitoring/eck-stack.yaml`. The chart creates the volume `elasticsearch-snapshots-restore` (500Gi on `ceph-corbo-cephfs`; as large as the copy), and every Elasticsearch node mounts it at `/usr/share/elasticsearch/snapshots-restore`. The nodes restart one by one.

2. Copy the copy to the staging volume:

   ```bash
   kubectl -n elastic-system create job --from=cronjob/eck-snapshot-stage stage-1
   kubectl -n elastic-system logs -f job/stage-1
   ```

   Elasticsearch reads the highest generation `index-N`. If snapshots were deleted in the repository, that generation no longer lists them. Then pick the generation from before the deletion (the logs of earlier copy runs show the range of each day) and stage again with it. The job removes the higher generations from the staging volume:

   ```bash
   kubectl -n elastic-system create job --from=cronjob/eck-snapshot-stage stage-2 --dry-run=client -o yaml \
     | yq '(.spec.template.spec.containers[0].env[] | select(.name == "MAX_GENERATION")).value = "41"' \
     | kubectl apply -f -
   ```

3. Register the staged copy read-only, after the stage job has ended, and check it:

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X PUT -H 'Content-Type: application/json' \
     "https://localhost:9200/_snapshot/from-copy" -d '{
       "type": "fs",
       "settings": {"location": "/usr/share/elasticsearch/snapshots-restore/mip-snapshots", "readonly": true}
     }'
   curl -sk -u "elastic:$ES_PASS" -X POST "https://localhost:9200/_snapshot/from-copy/_verify_integrity?pretty"
   curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_cat/snapshots/from-copy?v"
   ```

   The integrity check ends with `"result": "pass"`.

4. Restore as above, with `from-copy` in place of `mip-snapshots`.

5. Remove the staging repository and the volume:

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_snapshot/from-copy"
   ```

   Then set `lifecycle.restore.enabled: false`. The nodes restart without the volume, and Argo CD deletes the claim; its storage class deletes the volume.

## Stack version upgrades

Keep Elasticsearch, Kibana, Filebeat, and Metricbeat on the same version. Do **not** jump from early 8.x straight to 9.x in one change.

The stack stays on `8.19.x`. Renovate proposes minor and patch updates only. Move to `9.x` by hand, in this order:

1. Land and verify the stack on the latest `8.19.x` (cluster green, Argo Healthy).
2. Upgrade the **external** ECK operator in `kube-system` (Rancher / `mip-tds-observability`) from `2.x` to `3.4.x`. This chart does not manage the operator (`operator.enabled: false`). ECK 2.x cannot manage Stack 9.
3. Only then bump the four stack `version` fields in `values.yaml` to the target `9.x` release (for example `9.4.4`).

## Uninstalling

```bash
helm uninstall eck -n elastic-system
```

This removes Elasticsearch/Kibana/Beats/notifier workloads but leaves the upstream ECK CRDs installed (so existing CRs keep working). Delete `crds/eck-crds.yaml` manually if you also want the CRDs gone after uninstalling.
