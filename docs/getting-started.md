# Getting started

Install the MIP infrastructure on an empty cluster. Follow the steps in order: the bootstrap is staged on purpose ([architecture.md](architecture.md#bootstrap-order)).

## Prerequisites

- A Kubernetes cluster with at least 3 schedulable worker nodes. Argo CD HA spreads its 3 Redis replicas with hard anti-affinity.
- `kubectl` 1.33 or later, configured for the cluster.
- `kustomize`, standalone or `kubectl kustomize`.
- The `argocd` CLI (recommended).
- Network access to the cluster API and to GitHub. Off the network, see [remote-access.md](remote-access.md).
- An SSH deploy key for the private `mip-deployments` repository, if you use it.

```bash
git clone https://github.com/Medical-Informatics-Platform/mip-infra.git
cd mip-infra
git checkout main   # or your feature branch
```

## 1. Install Argo CD

Follow [`argo-setup/README.md`, Bootstrap](../argo-setup/README.md#bootstrap): it rewrites the host name, creates the namespace, applies the HA overlay, waits for the rollout and rotates the admin password. From outside the cluster network, `argocd login` needs a tunnel and an `/etc/hosts` entry ([remote-access.md](remote-access.md)).

Continue when `kubectl -n argocd-mip-team rollout status deploy/argocd-server` succeeds and the admin password is rotated.

## 2. Register the repositories

This repository is public; Argo CD reads it over HTTPS. If the deployment values live in the private `mip-deployments` repository, register it too, with its deploy key.

```bash
argocd repo add https://github.com/Medical-Informatics-Platform/mip-infra.git \
  --name mip-infra

# Optional. Create a key and add its public part as a read-only deploy key of mip-deployments:
#   ssh-keygen -t ed25519 -f ./argocd-remote-key -C "argocd deploy key" -N ""
#   https://github.com/Medical-Informatics-Platform/mip-deployments/settings/keys
argocd repo add git@github.com:Medical-Informatics-Platform/mip-deployments.git \
  --ssh-private-key-path ./argocd-remote-key \
  --name mip-deployments
```

## 3. Apply the out-of-band RBAC

Argo CD may not create cluster-scoped RBAC or admission policies ([rbac-layers.md](rbac-layers.md)). Apply them once, by hand:

```bash
kubectl apply -f base/mip-infrastructure/rbac/haproxy-public-rbac.yaml
kubectl apply -f base/mip-infrastructure/rbac/submariner-rbac.yaml
kubectl apply -f base/mip-infrastructure/rbac/submariner-remote-admission.yaml
kubectl apply -f base/mip-infrastructure/rbac/eck-beats-rbac.yaml
kubectl apply -f https://raw.githubusercontent.com/Medical-Informatics-Platform/mip/refs/tags/9.3.2/operator/config/crd/bases/notebooks.mip.ebrains.eu_notebooks.yaml
kubectl apply -f https://raw.githubusercontent.com/Medical-Informatics-Platform/mip/refs/tags/9.3.2/operator/config/crd/bases/notebooks.mip.ebrains.eu_notebookprofiles.yaml
kubectl apply -f base/mip-infrastructure/notebook-operator/rbac.yaml
```

Notebooks:

- The two CRDs come from the `mip` release tag that
  `deployments/shared-apps/mip-stack/mip-stack.yaml` pins. When the release changes, change
  the CRDs together with the image tag in `common/notebook-operator/manifests/deployment.yaml`
  and `spawn-api.yaml`.
- `rbac.yaml` creates the namespace `mip-notebooks-system`, the accounts and ClusterRoles of
  the operator, the spawn API and the reconciler, and the admission policies that limit the
  reconciler and the spawn API. It names no federation. It also holds the Role that lets
  `argocd-application-controller` write the Calico policy `mip-notebook-api-access` in
  `mip-notebooks-system`.
- The reconciler CronJob binds the ClusterRoles of the operator and the spawn API in every
  namespace that is named `federation-*` and has the label `mip.namespace-type=federation`.
  This takes at most five minutes. The operator pod waits in `CreateContainerConfigError`
  until the first run.
- How the parts work together: [notebooks.md](notebooks.md).

Submariner:

- `submariner-rbac.yaml` creates the namespaces `submariner-operator` and `submariner-k8s-broker` and binds the broker Role to the operator's broker account.
- `submariner-remote-admission.yaml` holds the Role and the admission policies of the remote nodes' broker accounts ([hybrid-federations.md](hybrid-federations.md)).
- Create the IPsec PSK before the first sync of `submariner-operator` ([common/submariner/README.md](../common/submariner/README.md), Install, step 2).

ECK, after the first sync of `eck-stack`, when the namespace `elastic-system` exists
([common/monitoring/eck/README.md](../common/monitoring/eck/README.md#retention-and-backups)):

- `eck-snapshot-admission.yaml` refuses to delete the claims of the snapshot repository and of
  its copy. Argo CD would create a deleted claim again with an empty volume.
- `eck-platform-health-rbac.yaml` lets the platform health job read nodes, federations, the
  Submariner tunnels, Elasticsearch and the lifecycle CronJobs, for the Teams alert when one of
  them is down.
- `eck-snapshot-copy-rbac.yaml`, optional, lets the copy job take a VolumeSnapshot of the
  repository volume. Without it, the repository is read-only during the copy.
- `eck-snapshot-export-rbac.yaml`, optional, is the account of a server outside the cluster
  that pulls the copy off site, and two admission policies that limit it to the two commands
  of the export and to one export pod. It can read the copy and nothing else.

  ```bash
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-admission.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml
  kubectl apply -f base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml
  ```

## 4. Bootstrap the AppProjects

Nothing else syncs until the project `mip-argo-project-infrastructure` exists:

```bash
kubectl apply -f projects/mip-infrastructure.yaml          # the bootstrap AppProject
kubectl apply -f base/argo-projects/argo-projects.yaml     # the ApplicationSet that creates every other AppProject
kubectl get appprojects -n argocd-mip-team                 # static projects and one per federation
kubectl get applicationsets -n argocd-mip-team
```

## 5. Deploy the infrastructure ApplicationSet

The ApplicationSet finds the federations (local and hybrid) and the common applications, and creates one Application for each:

```bash
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
SAFE_BRANCH_NAME=$(echo "$CURRENT_BRANCH" | sed 's/[^a-zA-Z0-9]/-/g')

argocd app create "${SAFE_BRANCH_NAME}-infra-clusterset" \
  --repo https://github.com/Medical-Informatics-Platform/mip-infra.git \
  --path base/mip-infrastructure \
  --revision "$CURRENT_BRANCH" \
  --project mip-argo-project-infrastructure \
  --dest-server https://kubernetes.default.svc \
  --dest-namespace argocd-mip-team

argocd app sync "${SAFE_BRANCH_NAME}-infra-clusterset"
argocd app get  "${SAFE_BRANCH_NAME}-infra-clusterset"
```

## 6. Create the secrets

Create these Secrets before their Applications sync; otherwise the pods wait in `ContainerCreating`.

| Secret | Namespace | Content |
| --- | --- | --- |
| `keycloak-credentials` | `mip-common-datacatalog` and every `federation-<x>` | EBRAINS Keycloak tenant credentials |
| `mip-secret` | `federation-<x>` | Database users and passwords of the federation |
| `jupyterhub-crypt` | `federation-<x>` | JupyterHub `crypt-key` |
| `exaflow-rabbitmq` | `federation-<x>` | RabbitMQ of the federation: keys `username`, `password` and `url` |
| `codex-llm` | `mip-athena` | Optional. Key `base-url`: the Jupyter AI (Codex) inference server URL ending in `/v1`, read only by `athena-proxy`. Without it Codex is off. |

`mip-secret`, one per federation, with values unique to the federation:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: mip-secret
  namespace: federation-<x>
type: Opaque
stringData:
  platform-backend-db.DB_ADMIN_USER: <value>
  platform-backend-db.DB_ADMIN_PASSWORD: <value>
  platform-backend-db.PLATFORM_DB_USER: <value>
  platform-backend-db.PLATFORM_DB_PASSWORD: <value>
```

[`scripts/gen_secrets.sh`](../scripts/gen_secrets.sh) creates them for every `federation-*` namespace and for `mip-common-datacatalog`, and prints no secret. It asks for the Keycloak client credentials, and the optional Codex URL. It generates the other values: 24 random characters, or 48 hexadecimal characters for the RabbitMQ password, which must be safe in a URL. It skips existing Secrets. `--force` replaces them, except `exaflow-rabbitmq`: RabbitMQ keeps its first password in its volume. It needs `kubectl` with the right context and the right to create Secrets:

```bash
./scripts/gen_secrets.sh
```

## 7. Check

```bash
kubectl get appprojects -n argocd-mip-team   # all projects present
argocd app list                              # every Application Synced and Healthy
```

An Application that waits for a Secret syncs once you create it (step 6). Other problems: [troubleshooting.md](troubleshooting.md).
