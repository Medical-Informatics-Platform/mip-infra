# ECK Helm Chart for RKE2

This directory contains the ECK Helm chart. It targets managed RKE2 clusters where the Elastic Cloud on Kubernetes (ECK) operator already runs (Rancher installs it under `kube-system`); our resources are deployed in their own `elastic-system` namespace per platform policy. By default the chart provisions:

- A three-node Elasticsearch cluster plus Kibana.
- Retention and backups: ILM and snapshot policies, a daily copy of the snapshots, and their health checks ([Retention and backups](#retention-and-backups)).
- A Teams alert when a node, a federation, Elasticsearch or a lifecycle job is down ([Platform alerts](#platform-alerts)).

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
- Kubernetes 1.30 or later, for the native sidecar of the copy job and the admission policies.
- Files applied by hand after the first sync, when `elastic-system` exists:
  - `eck-snapshot-admission.yaml`: refuses to delete the snapshot claims ([The repository volume](#the-repository-volume));
  - `eck-platform-health-rbac.yaml`: the RBAC of the platform health job ([Platform alerts](#platform-alerts));
  - `eck-snapshot-copy-rbac.yaml`, optional: lets the copy job use a CephFS snapshot, together with a VolumeSnapshotClass for the CephFS driver ([Copy of the repository](#copy-of-the-repository));
  - `eck-snapshot-export-rbac.yaml`, optional: the account of a server that pulls the copy off site ([Off-site copy](#off-site-copy)).

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-admission.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml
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
- `platformHealth.*` – the Teams alert when a node, a federation, Elasticsearch or a lifecycle job is down.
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

The CronJob `eck-platform-health` (`files/platform_health.py`) checks every 5 minutes that the platform is up.

| Problem | Seen as |
| --- | --- |
| A node is down | A node of the cluster is not Ready |
| A federation is down | In a namespace with the label `mip.namespace-type=federation`, the Service `exaflow-controller-service` has no ready endpoint. The readiness probe of the controller, `/healthcheck`, fails when the controller cannot reach its workers, local or remote |
| A remote node is down | A remote cluster that joined Submariner has no connected tunnel at the active gateway. Skipped where Submariner is not installed, and while no gateway runs and no cluster has joined |
| Elasticsearch is down | ECK reports the health of the Elasticsearch resource as red or unknown |
| A lifecycle job does not run | The CronJob `eck-lifecycle` has had no successful run for 3 hours, or `eck-snapshot-copy` for 36 hours (`platformHealth.maxHoursWithoutSuccess`), or the CronJob is missing. This covers a job that fails, cannot reach Elasticsearch, or cannot start |
| An off-site pull did not end | The export pod `eck-snapshot-export-0` has run one hour longer than its window (`lifecycle.copy.export.windowMinutes`). It keeps the copy volume mounted, so a copy or stage job on another node cannot start. See [Pull through Kubernetes](#pull-through-kubernetes) |

A problem is reported when it has lasted 10 minutes (`platformHealth.graceMinutes`). The job log lists it, and the job fails. With `alertNotifier.enabled` and `alertNotifier.teams.enabled`, it also goes to the Teams webhook of the alert notifier, as described for the [lifecycle job](#the-lifecycle-job).

Two reports are false alarms:

- a new federation whose controller is not deployed yet;
- a remote node that was shut down for good without `revoke-remote.sh`, as its Submariner Endpoint stays. Remove it as in [hybrid-federations.md](../../../docs/hybrid-federations.md#remove-a-remote-node).

The job reads only the Kubernetes API, so it works when Elasticsearch is down. Its state is the ConfigMap `eck-platform-health-state`. It needs the RBAC in [`eck-platform-health-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml), applied by hand. That file names the objects of the release `eck` with the default values; change them there if you change them in the values. A check that the RBAC does not cover is reported as failed, and the others still run. With `platformHealth.enabled` off, nothing reports an Elasticsearch that is down or a lifecycle job that does not run.

## Retention and backups

Logs and metrics are kept for one year: the last 30 days in Elasticsearch, where they can be searched, and all of them in daily snapshots.

| Part | Setting | Value |
| --- | --- | --- |
| ILM policies `filebeat` and `metricbeat` | `lifecycle.rollover`, `lifecycle.onlineDays` | A new index every day or at 10 GB per primary shard. Deleted 30 days after rollover, and only after a snapshot holds it |
| Snapshot policy `daily-snapshots` | `lifecycle.snapshots` | Every day at 01:30 UTC, indices `filebeat-*` and `metricbeat-*`. A snapshot is deleted after 365 days; at least 30 are kept |
| Snapshot repository `mip-snapshots` | `lifecycle.repositoryVolume` | The directory `mip-snapshots` on the volume `elasticsearch-snapshots`, 500Gi on `ceph-corbo-cephfs-retain` (ReadWriteMany). Every Elasticsearch node mounts it at `/usr/share/elasticsearch/snapshots` |
| Copy of the repository | `lifecycle.copy` | The volume `elasticsearch-snapshots-copy`, 500Gi on `ceph-corbo-rbd-hdd-retain`. Daily at 04:30 UTC |
| Health checks | `lifecycle.health` | Every hour, by the CronJob `eck-lifecycle` |

An index leaves Elasticsearch 30 days after rollover, and the snapshots that hold it stay for 365 days more. So every day of data can be restored for at least one year. The CronJobs run in UTC (`lifecycle.timeZone`).

All copies are on the same Ceph cluster. For a copy off site, see [Off-site copy](#off-site-copy).

### The lifecycle job

The CronJob `eck-lifecycle` (`files/lifecycle.py`) runs every hour. It writes the repository and the three policies through the Elasticsearch API when they are missing or differ from the values. Every difference counts, an added phase too, so a policy changed by hand is written back. The Beats do not write their ILM policy (`setup.ilm.overwrite: false`).

Then it checks that:

- the last snapshot did not fail, and the last successful one is less than 36 hours old;
- the last successful copy is less than 36 hours old;
- no index has waited more than 48 hours for a snapshot, and ILM shows no error;
- no Elasticsearch node uses more than 80% of its disk;
- the indicators `disk`, `ilm`, `slm` and `repository_integrity` of the Elasticsearch health report are green.

A failed check fails the job, and its log lists the problems: `kubectl -n elastic-system logs job/<job>`. Argo CD is no reliable signal: it shows a CronJob as Degraded only when a run fails after a successful one. The platform health job reports a lifecycle job that does not run ([Platform alerts](#platform-alerts)).

With `alertNotifier.enabled` and `alertNotifier.teams.enabled`, the problems go to the Teams webhook of the [alert notifier](#alert-notifier-configuration): when they change, once a day while they last, and once when they are resolved. The job mounts only the webhook key of the notifier Secret. It keeps the last message in the index `eck-lifecycle-state`. A message is saved as pending before it is sent and confirmed after. When Teams or the state cannot be reached, it is sent again at the next runs until it is confirmed, so it can come more than once. A problem that clears before its message gets through shows up only in the resolved message. When the state cannot be read, as when Elasticsearch is down, the job sends nothing, and the platform health job reports the outage.

### Users

The jobs log in as file-realm users, not as `elastic`. ECK creates them from the Secrets `eck-lifecycle-user` and `eck-snapshot-copy-user`; the chart generates their passwords once.

| User | Used by | Can |
| --- | --- | --- |
| `eck-lifecycle` | The lifecycle job | Write the repository, the snapshot policy and the ILM policies. Take snapshots (`create_snapshot`), manage the indices `filebeat-*` and `metricbeat-*` (`manage`), read the cluster health. Write the index `eck-lifecycle-state`, read `eck-snapshot-copy-state` |
| `eck-snapshot-copy` | The sidecar of the copy job | Read and write the repository settings, to make the repository read-only. Write the index `eck-snapshot-copy-state` |

ILM and SLM act with the privileges of the user who last wrote their policy: hence `create_snapshot` for the scheduled snapshots, and `manage` for rollover and delete.

Neither user can delete a repository or a snapshot, read documents, or manage users. Through its policies, `eck-lifecycle` can still delete Beats indices or shorten the retention; the snapshots and the copy protect against that. Elasticsearch has no privilege for a single repository, so `eck-snapshot-copy` can register other repositories too; the lifecycle job writes `mip-snapshots` back within an hour.

### The data volumes

Deleting the Argo CD Application `eck-stack` leaves Elasticsearch running: the resource has `argocd.argoproj.io/sync-options: Delete=false`. If the Elasticsearch resource is deleted, ECK keeps its data claims (`elasticsearch.volumeClaimDeletePolicy: DeleteOnScaledownOnly`), and a new resource of the same name starts on the same data. To remove the data, delete the claims `elasticsearch-data-*` by hand after the resource.

### The repository volume

The repository volume holds the only copy of older data in Elasticsearch. Helm and Argo CD never delete it (`helm.sh/resource-policy: keep`, `Prune=false,Delete=false`), and its storage class keeps the volume when the claim is deleted. When it gets full, increase `lifecycle.repositoryVolume.size`.

The admission policy in [`eck-snapshot-admission.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-admission.yaml) refuses every delete of the claims `elasticsearch-snapshots` and `elasticsearch-snapshots-copy`. These are the default names; change them there if you change them in the values. Without the policy, Argo CD creates a deleted claim again at once, with a new, empty volume, as soon as the pods that use it stop. To delete a claim on purpose, delete the binding `eck-snapshot-claims` first.

If a claim was deleted anyway, the old volume stays, Released. The copy keeps the snapshots of the old repository in an older lineage: restore them as in [Restore from the copy](#restore-from-the-copy), with `LINEAGE` set. To bind the old volume to the claim again, with Elasticsearch down meanwhile:

1. An Argo CD administrator pauses automated sync of `eck-stack`, of its parent Application `common-monitoring`, and of the ApplicationSet `mip-infrastructure`; each turns it on again for the other.
2. Stop the pulls of the off-site server, if there is one: a pull starts the export pod, which mounts the copy claim. Delete the binding `eck-snapshot-claims`, then the new claim. The claim stays Terminating until no pod uses it: delete the Elasticsearch pods (repository claim) and any running copy or stage job (both claims), and scale the StatefulSet `eck-snapshot-export` to 0 (copy claim).
3. Make the old volume available, and create the claim again bound to it:

   ```bash
   kubectl get pv | grep elasticsearch-snapshots          # the old volume is Released
   kubectl patch pv <volume> --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
   # Create the claim as the chart renders it, with spec.volumeName: <volume>.
   kubectl -n elastic-system get pvc <claim>              # Bound to <volume>
   ```

4. Apply `eck-snapshot-admission.yaml` again, turn automated sync on again, and start the pulls again.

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

- `view` (`files/snapshot_view.py`), a sidecar, opens a view of the repository that does not change during the copy, and closes it after. It logs in as `eck-snapshot-copy` and has a Kubernetes token. It mounts the copy read-only, only to lock it.
- `copy` (`files/snapshot_copy.py`) copies from that view. It has no credentials and no token, and uses no network. It accepts a view only inside its read-only repository mount, so the sidecar cannot point it anywhere else.

A copy made while Elasticsearch writes may not be restorable. Elastic supports two ways around that: copy an atomic snapshot of the file system, or stop all writes during the copy. `lifecycle.copy.mode` chooses:

| Mode | View |
| --- | --- |
| `snapshot` | A VolumeSnapshot of the repository volume, which CephFS shows read-only in the directory `.snap` of the mounted volume. The repository is read-only for the few seconds it takes to create, so it holds no half-written file. It is deleted after the copy |
| `readonly` | The repository is read-only during the whole copy. Snapshots and deletions that start then fail; the copy runs after the daily snapshot |
| `auto` (default) | `snapshot` when the cluster can take one, `readonly` otherwise. The log of the `view` container says which |

`snapshot` needs a VolumeSnapshotClass for the CephFS driver (the default class, or `lifecycle.copy.volumeSnapshotClassName`) and the Role in [`eck-snapshot-copy-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml), applied by hand. Check with `kubectl get volumesnapshotclasses`. [`eck-stack.yaml`](../eck-stack.yaml) sets `readonly`, as the cluster has no such class.

How the sidecar opens and closes the view:

- It locks the copy volume first: one copy or stage job at a time. A second job stops before it touches the repository.
- It waits until no snapshot or deletion runs, then makes the repository read-only under a lease in its settings: the Job that holds it (`eck_copy_lease_holder`) and until when (`eck_copy_lease_until`, the job deadline plus 10 minutes). A retry pod of the same Job takes the lease over.
- At the end, or at the job deadline of 12 hours (`lifecycle.copy.deadlineHours`, at most 47), it makes the repository writable again, then reports the time of a successful copy in the index `eck-snapshot-copy-state`.
- If it is killed first, the lifecycle job ends the read-only state when the lease is over. A read-only repository without a lease, or with a lease longer than the deadline, is a problem in the health checks.

The copy has one directory per repository lineage, `mip-snapshots/<uuid>`, named after the uuid of the repository. Only the `index-N` files of a repository have names that repeat. When the uuid changes (the repository volume was replaced or emptied), or an `index-N` has other content than in the copy (the volume was set back to an older state), the copy starts a new lineage: `<uuid>.2`, `<uuid>.3` and so on. The file `mip-snapshots/current` names the lineage in use.

Each copy run:

1. Stops if another copy run holds the lock `mip-snapshots/.lock`, a second guard next to the lock of the sidecar.
2. Deletes from the current lineage the files older than 400 days that the repository no longer has. A file the repository still has is needed by a snapshot there. A data file is written when its index is first snapshot, and the last snapshot that holds it normally expires 30 + 365 days later. An old lineage is deleted as a whole when its newest file is 400 days old. The cleanup runs first, so a full copy volume can recover.
3. Copies the files that the copy does not have, and never overwrites one. A snapshot deleted or changed in the repository therefore stays in the copy, with the older `index-N` generations that list it. Data files come first and generations last, so a run stopped at the deadline leaves no generation without its files; the next run continues. Each file is synced to disk before it gets its name.
4. Skips `index.latest`, the only file Elasticsearch rewrites, and the `tests-*` directories of repository checks.
5. Fails when a file or directory cannot be read, or when a file in the copy has another size than in the repository: Elasticsearch never rewrites a file, so that is damage.

On the copy volume, the jobs use only the directory `mip-snapshots`. The log of a run shows the files deleted and copied, the number of snapshots, the range of generations and the size: `kubectl -n elastic-system logs job/<job> -c copy`.

The copy is on the same Ceph cluster as Elasticsearch. It does not protect against the loss of that cluster, or against a Kubernetes administrator.

### Turning lifecycle off

`lifecycle.enabled: false` removes the CronJobs, the repository mount and the two users, but not what they wrote to Elasticsearch. The snapshot policy would then fail, and ILM would never delete, as `wait_for_snapshot` waits for a snapshot that no longer comes.

1. Turn `lifecycle.enabled` off, and wait until Argo CD has removed the CronJob `eck-lifecycle`. Otherwise its next run writes everything back.
2. With the `elastic` password, delete the snapshot policy, write the ILM policies again, and unregister the repository. ILM fails on the old policies, as their writer `eck-lifecycle` no longer exists.

   ```bash
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_slm/policy/daily-snapshots"
   # The ILM policies filebeat and metricbeat without wait_for_snapshot, for example:
   curl -sk -u "elastic:$ES_PASS" -X PUT -H 'Content-Type: application/json' \
     "https://localhost:9200/_ilm/policy/filebeat" -d '{"policy": {"phases": {
       "hot": {"actions": {"rollover": {"max_age": "1d", "max_primary_shard_size": "10gb"}}},
       "delete": {"min_age": "30d", "actions": {"delete": {}}}}}}'
   curl -sk -u "elastic:$ES_PASS" -X DELETE "https://localhost:9200/_snapshot/mip-snapshots"
   ```

The volumes and their snapshots stay: the claims are kept, and the admission policy refuses to delete them.

### Restore from the copy

Elasticsearch never mounts the copy. For a restore, the suspended CronJob `eck-snapshot-stage` copies a lineage of the copy to the directory `restore-staging` next to the repository, which Elasticsearch sees at `/usr/share/elasticsearch/snapshots/restore-staging` without a restart. Nothing is written to the repository or to the copy.

- The stage job takes the locks of the copy job: it fails while a copy job runs, and a copy job fails while it stages. Start it again later.
- The file `restore-staging.lineage` names the staged lineage. To stage another lineage, clear the directory first.
- Do one restore at a time: a clear deletes the staging directory of any restore.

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

1. List the lineages, and for a lineage its generations, each with its number of snapshots and the newest one:

   ```bash
   stage list-1 ACTION=list
   kubectl -n elastic-system logs -f job/list-1
   ```

   Elasticsearch reads the highest generation `index-N`. If snapshots were deleted in the repository, the newest generations no longer list them: pick the last generation from before the deletion.

2. Stage that lineage up to that generation. `MAX_GENERATION` needs `LINEAGE`, as a copy run can switch the current lineage between the two jobs. The job checks that the generation exists and that the copy fits on the repository volume; if not, increase `lifecycle.repositoryVolume.size`. A second run with another `MAX_GENERATION` removes the higher generations from the staging directory.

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

### Off-site copy

The backups do not follow the 3-2-1 rule: 3 copies, on 2 kinds of storage, 1 of them off site. There are three copies, in Elasticsearch, in the repository and in the copy, but all are on the same Ceph cluster at the same site. A loss of that Ceph cluster or of the site loses all of them. Make an off-site copy from a server outside the cluster, at another site, that pulls the copy volume on a schedule. The chart and [`eck-pull-copy.py`](../../../scripts/eck-pull-copy.py) provide such a pull ([below](#pull-through-kubernetes)); the server and its storage are yours. Guidelines:

- **Pull, do not push.** The server reads from the cluster, and the cluster has no credentials for the server. Then nobody with access to the cluster or to Elasticsearch can delete the off-site copy.
- **Pull the copy volume `elasticsearch-snapshots-copy`, not the repository.** Its files are only added, never changed, and each lineage can be restored on its own.
- **Read a fixed state.** A file list taken while the copy job writes can name a new generation without all of its files. The export pod below keeps the copy unchanged during a pull. At the Ceph level, pull from a snapshot of the volume.
- **Read only.** The account below can read the copy and nothing else. At the Ceph level, give the server a read-only client key, set up by the storage administrators. The RBD image of the volume:

  ```bash
  kubectl get pv "$(kubectl -n elastic-system get pvc elasticsearch-snapshots-copy -o jsonpath='{.spec.volumeName}')" \
    -o jsonpath='{.spec.csi.volumeAttributes.pool}/{.spec.csi.volumeAttributes.imageName}{"\n"}'
  ```

- **The server decides what a pull may change.** A pull adds files, and never changes one: the cluster can be compromised, and older recovery points exist only on the server. It deletes by the rule of the copy job: a file that the copy no longer has, and that is older than 400 days. So the server, too, keeps the logs for about one year. Storage that cannot overwrite or delete before a date (object lock) is better still.
- **Encrypt.** The logs can hold personal data. The export pod encrypts every file with a key that stays in the cluster and in your password manager ([Encryption](#encryption)), so the server holds no readable log. The transfer runs through the Kubernetes API, over TLS.
- **Watch it.** Alert when the last successful pull is older than two days.
- **Test a restore.** Now and then, restore a pulled lineage in an Elasticsearch outside the cluster, as in step 4 below.

Ceph RBD mirroring of the copy volume to a Ceph cluster at another site is another way. Its `rbd-mirror` daemon runs at the target and pulls. Keep snapshots of the mirrored image there, as a mirror also copies a deletion.

#### Pull through Kubernetes

The StatefulSet `eck-snapshot-export` has 0 replicas (`lifecycle.copy.export`). The server scales it to 1, and its pod `eck-snapshot-export-0` mounts the copy read-only. When a copy exists and the copy and stage jobs do not run, the pod takes their locks and becomes ready. While it is ready the copy does not change, and the copy and stage jobs fail if they start. After `lifecycle.copy.export.windowMinutes` (240) the pod releases the locks, also when the server never scales it back. It still keeps the copy volume mounted, which is ReadWriteOnce: the copy and stage jobs prefer the node of the pod, but on another node they cannot start. When a pull did not end, stop the pod; the platform health job reports it one hour after the window:

```bash
kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=0
```

The server uses the account `eck-snapshot-puller` of [`eck-snapshot-export-rbac.yaml`](../../../base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml). It can scale that StatefulSet to 0 or 1, read its pod, and run two commands in that pod: `list`, and `send` with the epoch that `list` printed. Two admission policies in the same file refuse any other command and any other number of replicas. The pod has no token and no network. It mounts the encryption key, which `list` and `send` never output. Whoever holds the token can still start windows back to back, and so delay the copy and stage jobs. The platform health job reports a copy job without success for 36 hours. If that happens, delete the RoleBinding `eck-snapshot-puller` and scale the StatefulSet to 0.

[`eck-pull-copy.py`](../../../scripts/eck-pull-copy.py) runs on the server, with Python 3.9 or later and kubectl 1.30 or later. The cluster can only add files to the target, never change one:

- A file of the target is never written again. A pull deletes a file only when the copy no longer has it and it is older than 400 days (`RETENTION_DAYS`; keep it equal to `lifecycle.copy.keepDays`), and only after the copy has not had it for 7 days: a copy run that stopped after its cleanup, before its new generation, has been completed by then. A pull with a problem deletes nothing. The journal names each deletion.
- Only the current lineage receives new files. The server keeps the current lineage in its own journal. It moves to another lineage only in a pull with `ACCEPT_LINEAGE` set to that lineage. The other lineages are closed: they keep their files and get no new ones.
- The list and the files come from one window. The pod ends a transfer that outlasts the window, and the pull fails.
- Files arrive in `<target>/.incoming`. Only regular files that the script asked for, with the listed size, are taken. They are linked into the target after the whole transfer: data files first, index-N generations after.

Each pull also checks that the copy in the cluster still holds what the target holds: the newest generation of each lineage that both have, and the content of their newest generations and of some random older files. The copy never rewrites a file. A difference means that someone changed the copy, or that one side is damaged.

A pull first finishes the pending journal of a pull that stopped (below). A pull that then finds a problem in the list or in the files changes nothing in the target. The next pulls fail too, until the cause is fixed. Otherwise a pull writes a journal, `<target>/.pulls/<time>-01.pending`, with the key, the current lineage, the size and sha256 of each file it adds, the files that may expire, and the files it deletes. It links the new files, deletes the old ones, then commits the journal as `<time>-01.json`. A pull that stops in between, for example on a full disk, leaves the pending journal. The next pull commits it with the files that arrived. The others stay in it as missing, and that pull fetches them, in any lineage, with the sha256 of the journal. A file that arrived with other content stops the pulls until you delete it. Only committed journals count.

A pull succeeds, and writes `.last-pull`, only when the copy has files of its current lineage, and that lineage has a generation (index-N) in the target. Otherwise it keeps what it took, and fails.

A damaged file in the target is fetched again once you delete it, in any lineage, if the copy in the cluster still has it. The pull takes it only with the sha256 that its journal names.

A new file in the current lineage cannot be checked against anything. If someone changed the cluster, a restore can leave out what the later pulls added: `view` builds a repository from the pulls up to a given time (step 4).

After a reinstall of the cluster, the new repository has a new uuid, so its lineage has a new name. The first pull reports the move and changes nothing. Check that the move is expected, then pull once with `ACCEPT_LINEAGE=<lineage>`. The old lineages stay, closed, with all their files. When a pull reports that the copy names a closed lineage as current, the new installation reuses a lineage name, for example after its repository was restored from an older state. Pull it into a new directory.

1. Apply the account, and check that the apply ends without an error. Without the admission policies, the account can run any command in the export pod, and so read the encryption key. Then check the policies: as the account, a scale to 2 and any other command in the pod must be denied, by `eck-snapshot-puller-scale` and `eck-snapshot-puller-exec`:

   ```bash
   kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml
   puller=system:serviceaccount:elastic-system:eck-snapshot-puller
   kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=2 --as "$puller"   # denied
   kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=1 --as "$puller"
   until kubectl -n elastic-system get pod eck-snapshot-export-0 >/dev/null 2>&1; do sleep 1; done
   kubectl -n elastic-system exec eck-snapshot-export-0 --container export --as "$puller" -- id  # denied
   kubectl -n elastic-system scale statefulset eck-snapshot-export --replicas=0 --as "$puller"
   ```

   If one of them is not denied, delete the RoleBinding `eck-snapshot-puller`, and do not give the token to the server. Then read the token and the CA of the cluster. Read the encryption key too, and store it in your password manager, never on the server ([Encryption](#encryption)):

   ```bash
   kubectl -n elastic-system get secret eck-snapshot-puller-token -o jsonpath='{.data.token}' | base64 -d > token
   kubectl -n elastic-system get secret eck-snapshot-puller-token -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt
   kubectl -n elastic-system get secret eck-snapshot-export-key -o jsonpath='{.data.key}' | base64 -d
   ```

2. On the server, make a kubeconfig with them, then delete the two files:

   ```bash
   export KUBECONFIG=/etc/eck-pull/kubeconfig
   kubectl config set-cluster mip --server https://<api server>:6443 --certificate-authority ca.crt --embed-certs
   kubectl config set-credentials eck-snapshot-puller --token "$(cat token)"
   kubectl config set-context eck-pull --cluster mip --user eck-snapshot-puller --namespace elastic-system
   kubectl config use-context eck-pull
   ```

3. Run [`eck-pull-copy.py`](../../../scripts/eck-pull-copy.py) every day, away from the copy job (04:30 UTC, `lifecycle.copy.schedule`), for example with cron. One pull runs at a time. A successful pull writes `<target>/.last-pull`, which also names the current lineage.

   ```text
   0 10 * * * KUBECONFIG=/etc/eck-pull/kubeconfig python3 /opt/eck-pull/eck-pull-copy.py /srv/eck-offsite
   ```

   To accept a move to another lineage, pull once by hand:

   ```bash
   KUBECONFIG=/etc/eck-pull/kubeconfig ACCEPT_LINEAGE=<lineage> python3 /opt/eck-pull/eck-pull-copy.py /srv/eck-offsite
   ```

4. Test a restore. `view` decrypts a lineage, and checks each file against its sha256 and its tag. It makes the directory only when every file is right and a generation is among them. Without a time, it takes the newest complete restore point: it leaves out newer pulls that miss files of a pull which stopped, and says so. It follows no link in the target: copy the target with links resolved (`rsync -L`). It asks for the key. The directory holds the logs in clear, so do this on a machine that you trust, not on the backup server, with the target copied there or mounted read-only. Only you can read the directory: run `view` as yourself, not as root, and Elasticsearch with your user id (`--user`). Then restore from that directory, read-only, in an Elasticsearch of the version `elasticsearch.version`. The integrity check runs only when `view`, Elasticsearch and the registration succeeded, and ends with `"result":"pass"`:

   ```bash
   python3 eck-pull-copy.py view /mnt/eck-offsite <lineage> "$HOME/eck-restore" &&
   docker run --detach --name eck-offsite-test --publish 127.0.0.1:9200:9200 \
     --user "$(id -u):0" \
     --env discovery.type=single-node --env xpack.security.enabled=false \
     --env node.store.allow_mmap=false --env path.repo=/repository \
     --volume "$HOME/eck-restore:/repository:ro" \
     docker.elastic.co/elasticsearch/elasticsearch:<version> &&
   timeout 180 sh -c 'until curl -fs localhost:9200 >/dev/null; do sleep 2; done' &&
   curl -fsS -X PUT localhost:9200/_snapshot/offsite -H 'Content-Type: application/json' \
     -d '{"type": "fs", "settings": {"location": "/repository", "readonly": true}}' &&
   curl -fsS -X POST "localhost:9200/_snapshot/offsite/_verify_integrity" | tail -c 200
   curl -fsS "localhost:9200/_cat/snapshots/offsite?v"
   ```

   Restore one day as in [Commands](#commands), at `http://localhost:9200` without a password, with `offsite` in place of `mip-snapshots`. Then remove the container and the directory:

   ```bash
   docker rm -f eck-offsite-test
   rm -r "$HOME/eck-restore"
   ```

   To leave out what later pulls added, give `view` the time of the last pull to keep, from the journal names in `/mnt/eck-offsite/.pulls`:

   ```bash
   python3 eck-pull-copy.py view /mnt/eck-offsite <lineage> "$HOME/eck-restore" 20261214T100000Z
   ```

The token does not expire. Keep it only on the server. To replace it, delete the Secret `eck-snapshot-puller-token`, apply the file again, and repeat steps 1 and 2.

#### Encryption

The export pod encrypts every file of the copy before it sends it: AES-256-CTR and an HMAC-SHA256 tag, in the format that [`snapshot_export.py`](files/snapshot_export.py) describes. The key is in the Secret `eck-snapshot-export-key` in `elastic-system`. The chart makes it at the first install, and never replaces or deletes it. The server holds only encrypted files. File names, sizes and the name of the current lineage are not encrypted.

Without the key, nobody can read the off-site copy. Keep it in your password manager (step 1), never on the server. Keep an old key when it changes.

A new installation of the cluster makes a new key. To pull it into the same directory, give it the old key after its first sync and before its first pull:

```bash
kubectl -n elastic-system create secret generic eck-snapshot-export-key --from-literal=key=<old key> \
  --dry-run=client -o yaml | kubectl apply -f -
```

A pull that sees another key in the cluster stops: the pulls in its directory need the old key. To change the key on purpose, pull into a new directory, and keep both keys.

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
