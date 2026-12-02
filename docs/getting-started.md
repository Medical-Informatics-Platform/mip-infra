# Getting Started

End-to-end install of the MIP infrastructure on an empty KaaS cluster. Follow the steps in order — the bootstrap is staged on purpose (see [architecture.md](architecture.md#bootstrap-order)).

## Prerequisites

- A Kubernetes cluster with **≥ 3 schedulable worker nodes** (Argo CD HA uses hard anti-affinity for its 3 redis replicas).
- `kubectl` ≥ v1.33 configured for that cluster.
- `kustomize` (standalone or `kubectl kustomize`).
- `argocd` CLI (recommended).
- Network access to the cluster API and to GitHub. If you are off-network, see [remote-access.md](remote-access.md).
- An SSH deploy key for the `mip-infra` repo (Argo CD will use it).

Prepare this repository:

```
# Clone the repository 
git clone https://github.com/Medical-Informatics-Platform/mip-infra.git
cd mip-infra

# Checkout the desired branch (main for production, or your feature branch)
git checkout main
```

## 1. Install Argo CD

The HA overlay lives in [`argo-setup/`](../argo-setup/). Run the steps in
[`argo-setup/README.md` § Bootstrap](../argo-setup/README.md#bootstrap) -
they cover hostname rewrite, namespace creation, `kustomize build … |
kubectl apply --server-side`, rollout wait, and bootstrap admin-password
rotation. From off-cluster you'll need a tunnel + `/etc/hosts` mapping for
the final `argocd login` step — see [remote-access.md](remote-access.md).

When `kubectl -n argocd-mip-team rollout status deploy/argocd-server`
returns successfully and you've rotated the admin password, come back here.

## 2. Register repositories with Argo CD

Register this repository in Argo CD. If your deployment values live in the
private `mip-deployments` repository, register that too.

```bash
# Public repo used for infrastructure manifests
argocd repo add https://github.com/Medical-Informatics-Platform/mip-infra.git \
  --name mip-infra

# Optional private repo used for per-federation deployment values
# If you don't have a key yet, generate one and add the public key as a read-only deploy key.
# ssh-keygen -t ed25519 -f ./argocd-remote-key -C "argocd deploy key" -N ""
# less argocd-remote-key.pub
# https://github.com/Medical-Informatics-Platform/mip-deployments/settings/keys

argocd repo add git@github.com:Medical-Informatics-Platform/mip-deployments.git \
  --ssh-private-key-path ./argocd-remote-key \
  --name mip-deployments
```

## 3. Apply out-of-band RBAC

Some workloads (HAProxy ingress, Submariner, ECK beats) use cluster-scoped RBAC
that is applied once, outside Argo CD:

```bash
kubectl apply -f base/mip-infrastructure/rbac/haproxy-public-rbac.yaml
kubectl apply -f base/mip-infrastructure/rbac/submariner-rbac.yaml
kubectl apply -f base/mip-infrastructure/rbac/submariner-remote-admission.yaml
kubectl apply -f base/mip-infrastructure/rbac/eck-beats-rbac.yaml
kubectl apply -f https://raw.githubusercontent.com/Medical-Informatics-Platform/mip/refs/tags/9.3.0/operator/config/crd/bases/notebooks.mip.ebrains.eu_notebooks.yaml
kubectl apply -f https://raw.githubusercontent.com/Medical-Informatics-Platform/mip/refs/tags/9.3.0/operator/config/crd/bases/notebooks.mip.ebrains.eu_notebookprofiles.yaml
kubectl apply -f base/mip-infrastructure/notebook-operator/rbac.yaml
```

For the notebooks:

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

`submariner-rbac.yaml` also creates the `submariner-operator` and
`submariner-k8s-broker` namespaces and the RBAC of the PostSync hook that
copies the broker credentials for the local operator.
`submariner-remote-admission.yaml` holds the Role and the admission policies
for the per-remote broker accounts that remote nodes use
(see [hybrid-federations.md](hybrid-federations.md)).

## 4. Bootstrap the AppProjects

Two-step bootstrap. The order matters: nothing else can sync until
`mip-argo-project-infrastructure` exists.

```bash
# Bootstrap AppProject
kubectl apply -f projects/mip-infrastructure.yaml

# ApplicationSet that creates every other AppProject
kubectl apply -f base/argo-projects/argo-projects.yaml

# Verify — should show all static projects + per-fed projects
kubectl get appprojects -n argocd-mip-team
kubectl get applicationsets -n argocd-mip-team
```

## 5. Deploy the infrastructure ApplicationSet

This discovers every federation under `deployments/local/federations/` and
creates a wrapper Application for each.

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

## 6. Provision required secrets

MIP workloads expect the secrets listed below to exist **before** their Applications sync. If they don't, the workload pods will hang in`ContainerCreating` until you create them.

| Secret                 | Namespace                | Purpose                                   |
| ---------------------- | ------------------------ | ----------------------------------------- |
| `keycloak-credentials` | `mip-common-datacatalog` | EBRAINS Keycloak tenant credentials       |
| `keycloak-credentials` | `federation-<X>`         | Same, repeated per federation namespace   |
| `mip-secret`           | `federation-<X>`         | Per-federation DB admin/user/password set |
| `jupyterhub-crypt`     | `federation-<X>`         | JupyterHub `crypt-key`, per federation    |
| `exaflow-rabbitmq`     | `federation-<X>`         | RabbitMQ of the federation: keys `username`, `password` and `url`. Needed from MIP 9.3.0 and Exaflow 1.3.0 |
| `codex-llm`            | `mip-athena`             | Optional. Key `base-url`: the Jupyter AI (Codex) inference server URL ending in `/v1`, read only by `athena-proxy`; without it Codex is off |

The `mip-secret` schema (one per federation):

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: mip-secret
  namespace: federation-<X>
type: Opaque
stringData:
  platform-backend-db.DB_ADMIN_USER:     <unique-per-fed>
  platform-backend-db.DB_ADMIN_PASSWORD: <unique-per-fed>
  platform-backend-db.PLATFORM_DB_USER:     <unique-per-fed>
  platform-backend-db.PLATFORM_DB_PASSWORD: <unique-per-fed>
```

### Generate them safely

[`scripts/gen_secrets.sh`](../scripts/gen_secrets.sh) interactively creates all required secrets for every `federation-*` namespace plus `mip-common-datacatalog`. The values are generated: 24 alphanumeric characters, or 48 hexadecimal characters for the RabbitMQ password, which must be safe in a URL. Nothing is logged.

```bash
# from the repository root
chmod +x scripts/gen_secrets.sh
./scripts/gen_secrets.sh
```

Requires `bash`, `kubectl`, RBAC to create secrets, and a `kubectl` context pointing at the right cluster.

## 7. Verify

```bash
kubectl get appprojects -n argocd-mip-team        # all projects present
argocd app list                                   # workload Apps appearing
argocd app list | grep -E "(mip-argo-project-|argo-project-)"
kubectl get appprojects -n argocd-mip-team -w     # watch dynamic projects appear
```

A healthy cluster shows every Application as `Synced` + `Healthy`.

## Known transient hiccups

- **Apps hang waiting for secrets** → re-check [step 6](#6-provision-required-secrets), then resync.

For other failure modes see [troubleshooting.md](troubleshooting.md).
