# ECK Helm Chart for RKE2

This directory contains the ECK Helm chart. It targets managed RKE2 clusters where the Elastic Cloud on Kubernetes (ECK) operator already runs (Rancher installs it under `kube-system`); our resources are deployed in their own `elastic-system` namespace per platform policy. By default the chart provisions:

- A three-node Elasticsearch cluster plus Kibana.

Optional components (disabled by default):

- Filebeat and Metricbeat DaemonSets that forward cluster logs and metrics.
- The eck-notifier CronJob that sends Kibana alerts to Microsoft Teams.

## Prerequisites

- Helm 3 and `kubectl` available locally.
- RKE2 cluster with access to the `elastic-system` namespace.
- ECK operator running cluster-wide.
  > **Note regarding the ECK Operator**: This chart does **not** install the operator because doing so requires cluster-admin privileges that shouldn't be granted to this standard monitoring deployment. If your hosting provider (like Rancher) already provides it, you are good to go. Otherwise, you must install the `common/elastic-operator` chart and its privileged namespace manually or include it in your infrastructure overlays before deploying this monitoring stack.
- Default StorageClass compatible with the sample workloads (defaults assume `ceph-corbo-rbd-hdd-retain` for Elasticsearch data and Beat state; 50Gi per ES node).
- A ReadWriteMany storage class for the snapshot repository (default `ceph-corbo-cephfs-retain`, 500Gi), and a storage class for its copy (default `ceph-corbo-rbd-hdd-retain`, 500Gi). See [Retention and backups](#retention-and-backups).
- Kubernetes 1.30 or later: the copy job uses a native sidecar container, and the snapshot claims are guarded by an admission policy.
- The admission policy that refuses to delete the snapshot claims, applied after the first sync, when `elastic-system` exists. See [The repository volume](#the-repository-volume).

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-admission.yaml
  ```

- The RBAC of the platform health job, applied after the first sync. See [Platform alerts](#platform-alerts).

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml
  ```

- Optional, to copy from a CephFS snapshot of the repository: a VolumeSnapshotClass for the CephFS driver, and the Role of the copy job. Without them the repository is read-only during the copy. See [Copy of the repository](#copy-of-the-repository).

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml
  ```
- Namespace prepared for Beats hostPath mounts (needed only if Beats are enabled and Pod Security Admission is enforced). Argo-managed installs via `common/monitoring/eck-stack.yaml` apply these labels automatically. For direct Helm installs, prepare the namespace manually:

  ```bash
  kubectl create namespace elastic-system
  kubectl label namespace elastic-system \
    pod-security.kubernetes.io/enforce=privileged \
    pod-security.kubernetes.io/audit=privileged \
    pod-security.kubernetes.io/warn=privileged --overwrite
  ```

- Secret `eck-eck-notifier-secrets` with the Elasticsearch credentials and the Teams webhook, only with `alertNotifier.enabled=true` (see [Alert notifier configuration](#alert-notifier-configuration)).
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
- `platformHealth.*` – the Teams alert when a node or a federation is down.
- `alertNotifier.*` – turn the notifier on, and set its schedule, its state volume and its Secret. The state volume uses `ceph-corbo-cephfs` by default.

The storage class of the Elasticsearch data volumes cannot change in place. To change it, or to replace full disks, delete the Elasticsearch PVCs, and usually the Elasticsearch CR, so that ECK creates new volumes.

## Alert notifier configuration

The `alertNotifier` CronJob sends Kibana alerts to Microsoft Teams. Its schedule and credentials come from the values. A minimal override file:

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

The notifier reads Elasticsearch and posts to Teams with the credentials in this Secret:

```bash
kubectl create secret generic eck-eck-notifier-secrets \
  -n elastic-system \
  --from-literal=es-url=https://elasticsearch-sample-es-http.elastic-system.svc:9200 \
  --from-literal=es-user=elastic \
  --from-literal=es-pass="<elastic-password>" \
  --from-literal=teams-webhook="https://outlook.office.com/webhook/..."
```

When the `elastic` password changes, create the Secret again:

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

## Platform alerts

The CronJob `eck-platform-health` (`files/platform_health.py`) checks every 5 minutes that the platform is up:

| Problem | Seen as |
| --- | --- |
| A node is down | A node of the cluster is not Ready |
| A federation is down | No ready endpoint of the Service `exaflow-controller-service` in a namespace with the label `mip.namespace-type=federation`. The readiness probe of the controller is `/healthcheck`, which fails when the controller cannot reach its workers, local or remote |
| A remote node is down | A remote cluster that joined Submariner has no connected tunnel at the active gateway. Skipped where Submariner is not installed |
| Elasticsearch is down | ECK reports the health of the Elasticsearch resource as red or unknown. The lifecycle job keeps its Teams state in Elasticsearch, so it cannot report this itself |
| A lifecycle job does not run | No successful run of the CronJob `eck-lifecycle` for 3 hours, or of `eck-snapshot-copy` for 36 hours (`platformHealth.maxHoursWithoutSuccess`), or the CronJob is missing. Covers a job that fails, cannot reach Elasticsearch, or cannot start. A job that fails because of a problem it reports itself shows up here too |

A problem is reported when it has lasted 10 minutes (`platformHealth.graceMinutes`). Two cases are reported although nothing broke:

- A new federation namespace whose controller is not deployed yet. It stops when the controller is ready.
- A remote node that was shut down for good without `revoke-remote.sh`: its Submariner Endpoint stays. Remove the node as in [hybrid-federations.md](../../../docs/hybrid-federations.md#remove-a-remote-node).

With `alertNotifier.enabled` and `alertNotifier.teams.enabled`, the job sends the reported problems to the Teams webhook of the alert notifier: when the set of problems changes, once a day while they last, and once when they are resolved. Its log lists them in any case, and the job fails while there are problems.

The job reads only the Kubernetes API, so it also alerts when Elasticsearch is down. It keeps its state, when each problem was first seen and the last message sent, in the ConfigMap `eck-platform-health-state`. It needs the RBAC in [`eck-platform-health-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml), applied by hand: list nodes, namespaces, EndpointSlices and the Submariner Gateway and Endpoint objects, read the Elasticsearch resource and the two CronJobs, and write its own ConfigMap. Without it the job fails and sends nothing. The file names objects of the release `eck` with the default values; with other names, change them there too. A check that the RBAC does not cover is reported as failed, and the others still run. With `platformHealth.enabled` off, nothing reports an Elasticsearch that is down.

## Retention and backups

Logs and metrics are kept for one year: the last 30 days in Elasticsearch, where they can be searched, and all of them in daily snapshots.

| Part | Setting | Value |
| --- | --- | --- |
| ILM policies `filebeat` and `metricbeat` | `lifecycle.rollover`, `lifecycle.onlineDays` | A new index every day or at 10 GB per primary shard. Deleted 30 days after rollover, and only after a snapshot holds it |
| Snapshot policy `daily-snapshots` | `lifecycle.snapshots` | Every day at 01:30 UTC, indices `filebeat-*` and `metricbeat-*`. A snapshot is deleted after 365 days; at least 30 are kept |
| Snapshot repository `mip-snapshots` | `lifecycle.repositoryVolume` | The directory `mip-snapshots` on the volume `elasticsearch-snapshots`, 500Gi on `ceph-corbo-cephfs-retain` (ReadWriteMany). Every Elasticsearch node mounts the volume at `/usr/share/elasticsearch/snapshots` |
| Copy of the repository | `lifecycle.copy` | The volume `elasticsearch-snapshots-copy`, 500Gi on `ceph-corbo-rbd-hdd-retain`. Only the copy and stage CronJobs mount it. Daily at 04:30 UTC |
| Health checks | `lifecycle.health` | Every hour, by the CronJob `eck-lifecycle` |

An index leaves Elasticsearch 30 days after rollover. The snapshots that hold it stay for 365 days more, so every day of data can be restored for at least one year. The CronJobs run in UTC (`lifecycle.timeZone`).

### The lifecycle job

The CronJob `eck-lifecycle` (`files/lifecycle.py`) runs every hour. It writes the repository and the three policies through the Elasticsearch API when they are missing or differ from the values. Every difference counts, an added phase or setting too, so a policy changed by hand is written back at the next run. The Beats do not write their ILM policy (`setup.ilm.overwrite: false`).

Then it checks that backups work:

- the last snapshot did not fail, and the last successful one is less than 36 hours old;
- the last successful copy of the repository is less than 36 hours old;
- no index has waited more than 48 hours for a snapshot, and ILM shows no error;
- no Elasticsearch node uses more than 80% of its disk;
- the indicators `disk`, `ilm`, `slm` and `repository_integrity` of the Elasticsearch health report are green.

A failed check fails the job. Its log lists the problems: `kubectl -n elastic-system logs job/<job>`. Argo CD is not a reliable signal: it shows a CronJob as Degraded only when a run fails after an earlier run succeeded.

A failing or hanging copy job shows up through the copy check above. A lifecycle job that fails, cannot reach Elasticsearch, or cannot start at all, for example because its image cannot be pulled, is reported by the platform health job, which watches the CronJobs from the Kubernetes API ([Platform alerts](#platform-alerts)). With `platformHealth.enabled` off, nothing reports it.

With `alertNotifier.enabled` and `alertNotifier.teams.enabled`, the job sends the problems to the Teams webhook of the [alert notifier](#alert-notifier-configuration): when the set of problems changes, once a day while they last, and once when they are resolved. The last message sent is kept in the index `eck-lifecycle-state`. Each message is saved as pending before it is sent and confirmed after, so no message is lost when Teams or the state cannot be reached; at worst it comes twice. When that index cannot be read, as when Elasticsearch is down, the job sends nothing: the platform health job reports an Elasticsearch that is down ([Platform alerts](#platform-alerts)). It mounts only the webhook key of the notifier Secret.

### Users

The jobs log in as file-realm users, not as `elastic`. ECK creates them from the Secrets `eck-lifecycle-user` and `eck-snapshot-copy-user`; the chart generates their passwords once.

| User | Used by | Can |
| --- | --- | --- |
| `eck-lifecycle` | The lifecycle job | Write the repository, the snapshot policy and the ILM policies. Take snapshots (`create_snapshot`) and manage the indices `filebeat-*` and `metricbeat-*` (`manage`). Read the cluster health. Write the index `eck-lifecycle-state`, read `eck-snapshot-copy-state` |
| `eck-snapshot-copy` | The sidecar of the copy job | Read and write the repository settings, to make the repository read-only. Write its own index `eck-snapshot-copy-state`, for the time of the last successful copy |

ILM and SLM act with the privileges of the user who last wrote their policy. So `eck-lifecycle` needs `create_snapshot` for the scheduled snapshots of SLM, and `manage` for the rollover and delete of ILM.

Neither user can delete a repository or a snapshot, read documents, or manage users. Through its policies, `eck-lifecycle` can still delete Beats indices or shorten the retention: the snapshots and the copy protect against that. Elasticsearch has no privilege for one repository only, so `eck-snapshot-copy` can register other repositories too; the lifecycle job writes `mip-snapshots` back within an hour.

### The repository volume

The repository volume holds the only copy of older data in Elasticsearch. Helm and Argo CD never delete it (`helm.sh/resource-policy: keep`, `Prune=false,Delete=false`), and the storage class keeps the volume when the claim is deleted. When it gets full, increase `lifecycle.repositoryVolume.size`: the storage class allows expansion.

The admission policy in [`eck-snapshot-admission.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-admission.yaml) refuses every delete of the claims `elasticsearch-snapshots` and `elasticsearch-snapshots-copy`, the default names; with other claim names, change them there too. Without it, a deleted claim stays until the pods that mount it stop. Then Argo CD creates it again at once, with a new, empty volume, and Elasticsearch starts a new repository. To delete a claim on purpose, delete the binding `eck-snapshot-claims` first.

If a claim was deleted anyway, the old volume stays, Released. The copy keeps the snapshots of the old repository in its lineage: restore them as in [Restore from the copy](#restore-from-the-copy), with `LINEAGE` set.

To bind the old volume to the claim again (Elasticsearch is down meanwhile):

1. An Argo CD administrator pauses automated sync of `eck-stack`, of its parent Application `common-monitoring`, and of the ApplicationSet `mip-infrastructure`, which turn it on again for each other.
2. Delete the binding `eck-snapshot-claims`, then the new claim. The claim stays Terminating until no pod uses it: delete the Elasticsearch pods (repository claim) and any running copy or stage job (both claims). The pods cannot start again while the claim is being deleted.
3. Make the old volume available, and create the claim again bound to it. The pods then start with the old volume.

   ```bash
   kubectl get pv | grep elasticsearch-snapshots          # the old volume is Released
   kubectl patch pv <volume> --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
   # Create the claim as the chart renders it, with spec.volumeName: <volume>.
   kubectl -n elastic-system get pvc <claim>              # Bound to <volume>
   ```

4. Apply `eck-snapshot-admission.yaml` again, and turn automated sync on again.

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

Elasticsearch can change and delete everything in its repository, and so can anyone with the `elastic` password. The copy is out of their reach: it is on its own volume, and only the copy and stage CronJobs mount it. The pod of the copy job has two containers:

- `view` (`files/snapshot_view.py`), a sidecar, opens a view of the repository that does not change during the copy, and closes it after the copy. It logs in as `eck-snapshot-copy` and has a Kubernetes token. It mounts the copy read-only, only to lock it.
- `copy` (`files/snapshot_copy.py`) copies from that view. It has no credentials and no token, and uses no network.

Elastic supports two ways to back up a repository: copy an atomic snapshot of its file system, or stop all writes to it during the copy. A copy made while Elasticsearch writes may not be restorable. `lifecycle.copy.mode` chooses:

| Mode | View |
| --- | --- |
| `snapshot` | A VolumeSnapshot of the repository volume. On CephFS it appears read-only in the directory `.snap` of the mounted volume, and the copy reads it there. The repository is read-only only while the VolumeSnapshot is created, a few seconds, so it holds no half-written file. The VolumeSnapshot is deleted after the copy |
| `readonly` | The repository is read-only during the whole copy. Snapshots and deletions that start then fail; the copy runs after the daily snapshot |
| `auto` (default) | `snapshot` when the cluster can take one, `readonly` otherwise. The log of the `view` container says which |

`snapshot` needs a VolumeSnapshotClass for the CephFS driver (the default class, or `lifecycle.copy.volumeSnapshotClassName`) and the Role in [`eck-snapshot-copy-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml), applied by hand. Check with `kubectl get volumesnapshotclasses`.

First the sidecar locks the copy volume: one copy or stage job at a time. A second job stops before it touches the repository. Before it makes the repository read-only, the sidecar waits until no snapshot or deletion runs. If that fails, for example because the answer of Elasticsearch is lost, it ends its own lease at once. The repository settings then hold a lease: the Job that holds it (`eck_copy_lease_holder`) and until when (`eck_copy_lease_until`: the job deadline of 12 hours, at most 47, plus 10 minutes). A retry pod of the same Job takes the lease over; another Job stops. If the sidecar is killed before it ends the read-only state, the lifecycle job ends it when the lease is over. A read-only repository without a lease is a problem in the health checks. So is a lease longer than the copy deadline: the lifecycle job leaves it until it is over, or ends it at once if it is longer than 48 hours.

The copy has one directory per repository lineage, `mip-snapshots/<uuid>`, named after the uuid of the repository. In a repository only the `index-N` files have names that repeat. When the uuid changes (the repository volume was replaced or emptied), or an `index-N` has other content than in the copy (the volume was set back to an older state), the copy starts a new lineage: `<uuid>.2`, `<uuid>.3` and so on. The file `mip-snapshots/current` names the lineage in use. An old lineage is deleted as a whole when its newest file is 400 days old: its newest generations may still need older files.

Each copy run:

1. Stops at once if another copy run holds the lock `mip-snapshots/.lock`, a second guard next to the lock of the sidecar.
2. Deletes from the current lineage the files that are older than 400 days and that the repository no longer has, and old lineages whose newest file is older than 400 days. A file the repository still has is still needed by a snapshot there. A data file is written when its index is first snapshot, and the last snapshot that holds it normally expires 30 + 365 days later. The cleanup runs first, so a full copy volume can recover.
3. Copies the files that the copy does not have, and never overwrites a file. A snapshot deleted or changed in the repository therefore stays in the copy, with the older `index-N` generations that list it. Data files come first and generations last, so a run stopped at the deadline leaves no generation without its files; the next run continues. Each file is synced to disk before it gets its name.
4. Skips `index.latest`, the only file Elasticsearch rewrites, and the `tests-*` directories of a repository verification.
5. Fails when a directory or file cannot be read, or when a file in the copy has another size than in the repository. Elasticsearch never rewrites a file, so that means damage, in the copy or in the repository.
6. Leaves the time of the copy for the sidecar, which stores it in the index `eck-snapshot-copy-state` for the health check, after it has closed the view.

The copy container accepts a view only inside the repository mount: the repository directory, or the same directory in a CephFS snapshot under `.snap`. It mounts both read-only, so the sidecar, which writes the path of the view, cannot point the copy anywhere else.

On the copy volume, the jobs use only the directory `mip-snapshots`. The log of a run shows the files deleted and copied, the number of snapshots in the copy, the range of generations and the size: `kubectl -n elastic-system logs job/<job> -c copy`.

The copy is on the same Ceph cluster as Elasticsearch. It does not protect against the loss of that cluster, or against a Kubernetes administrator.

### Turning lifecycle off

`lifecycle.enabled: false` removes the CronJobs, the repository mount and the two users, but not what they wrote to Elasticsearch. The snapshot policy would then fail, and ILM would never delete, as `wait_for_snapshot` waits for a snapshot that no longer comes. So:

1. Turn `lifecycle.enabled` off, and wait until Argo CD has removed the CronJob `eck-lifecycle`: otherwise its next run writes everything back.
2. Remove what it wrote, with the `elastic` password. The ILM policies were written by `eck-lifecycle`, which no longer exists, so ILM fails on them until they are written again:

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_slm/policy/daily-snapshots"
   # Write the ILM policies filebeat and metricbeat again without wait_for_snapshot, or with
   # the delete phase you want, for example:
   curl -sk -u "elastic:$ES_PASS" -X PUT -H 'Content-Type: application/json' \
     "https://localhost:9200/_ilm/policy/filebeat" -d '{"policy": {"phases": {
       "hot": {"actions": {"rollover": {"max_age": "1d", "max_primary_shard_size": "10gb"}}},
       "delete": {"min_age": "30d", "actions": {"delete": {}}}}}}'
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_snapshot/mip-snapshots"
   ```

The volumes and the snapshots in them stay: the claims are kept, and the admission policy refuses to delete them.

### Restore from the copy

Elasticsearch never mounts the copy. For a restore, the suspended CronJob `eck-snapshot-stage` copies a lineage of the copy to the directory `restore-staging` next to the repository. Elasticsearch sees it at `/usr/share/elasticsearch/snapshots/restore-staging`, without a restart. Nothing is written to the repository or to the copy. The stage job takes the locks of the copy job, so it fails while a copy job runs: start it again later. A copy job that starts while the stage job runs fails the same way. The file `restore-staging.lineage` next to the directory names the lineage in it; to stage another lineage, clear the directory first.

The job takes its settings from the environment of its container: `ACTION` (`list`, `stage` or `clear`), `LINEAGE` (empty: the current one) and `MAX_GENERATION` (empty: all). To start it with settings:

```bash
stage() {  # stage <job name> NAME=VALUE...
  local manifest
  manifest=$(kubectl -n elastic-system create job --from=cronjob/eck-snapshot-stage "$1" --dry-run=client -o yaml)
  shift
  for pair in "$@"; do
    manifest=$(NAME=${pair%%=*} VALUE=${pair#*=} yq \
      '(.spec.template.spec.containers[0].env[] | select(.name == strenv(NAME))).value = strenv(VALUE)' <<<"$manifest")
  done
  kubectl -n elastic-system apply -f - <<<"$manifest"
}
```

1. List the lineages, and the generations of a lineage with the number of snapshots in each and the newest one:

   ```bash
   stage list-1 ACTION=list
   kubectl -n elastic-system logs -f job/list-1
   ```

   Elasticsearch reads the highest generation `index-N`. If snapshots were deleted in the repository, the newest generations no longer list them: pick the last generation from before the deletion.

2. Stage that lineage up to that generation. Do one restore at a time: a clear of another restore deletes the staging directory. With `MAX_GENERATION`, set `LINEAGE` too: a copy run can switch the current lineage between the two jobs. The job checks that the generation exists and that the copy fits on the repository volume; if it does not fit, increase `lifecycle.repositoryVolume.size`. A second run with another `MAX_GENERATION` removes the higher generations from the staging directory.

   ```bash
   stage stage-1 LINEAGE=<lineage> MAX_GENERATION=41
   kubectl -n elastic-system logs -f job/stage-1
   ```

3. When the stage job has ended, register the staged copy read-only and check it. The integrity check ends with `"result": "pass"`.

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X PUT -H 'Content-Type: application/json' \
     "https://localhost:9200/_snapshot/from-copy" -d '{
       "type": "fs",
       "settings": {"location": "/usr/share/elasticsearch/snapshots/restore-staging", "readonly": true}
     }'
   curl -sk -u "elastic:$ES_PASS" -X POST "https://localhost:9200/_snapshot/from-copy/_verify_integrity?pretty"
   curl -sk -u "elastic:$ES_PASS" "https://localhost:9200/_cat/snapshots/from-copy?v"
   ```

4. Restore as above, with `from-copy` in place of `mip-snapshots`.

5. Unregister the staged copy, then delete the staging directory:

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_snapshot/from-copy"
   stage clear-1 ACTION=clear
   ```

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
