# Operations

Day-2 tasks: feature-branch development, adding federations, adding clusters, adding shared apps, customising values.

## Feature-branch workflow

To deploy a feature branch alongside `main` without disturbing it:

### 1. Install the pre-commit hook

The hook prevents accidentally committing `main` revisions while on a feature branch (and runs the AppProject RBAC lint).

```bash
cp .githooks/pre-commit .git/hooks/
chmod +x .git/hooks/pre-commit
```

### 2. Point the ApplicationSet at your branch

If your changes need [`base/mip-infrastructure/mip-infrastructure.yaml`](../base/mip-infrastructure/mip-infrastructure.yaml) to track your branch, edit:

- `spec.generators[*].git.revision`
- `spec.template.spec.source.targetRevision`

Change `main` → `<your-branch>`. The pre-commit hook blocks the commit if you forget.

### 3. Deploy your branch

Same flow as the main bootstrap, but scoped to your branch name:

```bash
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
SAFE_BRANCH_NAME=$(echo "$CURRENT_BRANCH" | sed 's/[^a-zA-Z0-9]/-/g')

# Refresh the AppProject generators from your branch
kubectl apply -f base/argo-projects/argo-projects.yaml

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

### 4. Tear down

```bash
argocd app delete "${SAFE_BRANCH_NAME}-infra-clusterset" --yes
argocd app delete "${SAFE_BRANCH_NAME}-argo-projects"    --yes
```

## Adding a federation

### Local federation (everything on this cluster)

1. Create a new directory under `deployments/local/federations/`, e.g.`federation-B/` in the correct repository.
2. Copy `kustomization.yaml` and `customizations/` from an existing federation (the `federation-A` skeleton is a good starting point).
3. Update `namePrefix` in `kustomization.yaml` to your federation name.
4. Adjust per-federation values in `customizations/`.
5. Commit and push to the branch the ApplicationSet tracks. The `mip-infrastructure` ApplicationSet auto-discovers the new directory and creates the wrapper Application; `argo-projects` ApplicationSet creates the matching `mip-argo-project-federation-<name>` AppProject.
6. Provision the per-federation secrets — see [getting-started.md §6](getting-started.md#6-provision-required-secrets).
7. Notebooks need no RBAC step: within five minutes the `mip-notebook-rbac-manager` CronJob binds the notebook operator and the spawn API in the new namespace and adds it to the operator's watch list. Check with `kubectl -n federation-<name> get rolebinding mip-notebook-operator mip-notebook-spawn-api`.

### Hybrid federation (controller here, workers on remote nodes)

1. Create `deployments/hybrid/federations/<federation>/mip-infrastructure/` from `federation-Z`: the kustomization, the `customizations/`, `network-policies.yaml` and `submariner-policies/` (worker DNS entries, one `ipBlock` per remote node, ServiceExports).
2. Copy `deployments/hybrid/federations/<federation>/remote-node/` as the procedure handed to each remote site.
3. Commit and push. Both ApplicationSets discover `deployments/hybrid/federations/*/mip-infrastructure`.
4. Provision the per-federation secrets as for a local federation.
5. Join each remote node — see [hybrid-federations.md](hybrid-federations.md).
6. Notebook RBAC follows the namespace label as for a local federation (step 7 above).

## The notebook spawn API

The hubs hold no Kubernetes credential: they ask the spawn API in `mip-notebooks-system`
(`common/notebook-operator/manifests/spawn-api.yaml`) for notebooks, and the notebook operator
builds the pods. The reconciler copies the spawn API's CA into every federation as ConfigMap
`mip-notebooks-ca`. Design: [notebooks-without-kubernetes-credentials.md](notebooks-without-kubernetes-credentials.md).

1. Check the spawn API: `kubectl -n mip-notebooks-system get deploy mip-notebook-spawn-api certificate mip-notebook-spawn-api`
   and `kubectl -n federation-<x> get configmap mip-notebooks-ca`.
2. Spawn a notebook. The hub's token is projected with the audience `mip-notebook-operator`, so
   the API server refuses it; only the spawn API accepts it.
3. Confirm the hub holds no Kubernetes rights:
   `kubectl -n federation-<x> auth can-i create notebooks.notebooks.mip.ebrains.eu --as=system:serviceaccount:federation-<x>:jupyterhub`
   and `kubectl -n federation-<x> auth can-i create secrets --as=system:serviceaccount:federation-<x>:jupyterhub`
   both answer `no`.

## Upgrading Exaflow to 1.4.0 in place

Because `exareme2` does not enable automatic Argo CD pruning, syncing from Exaflow 1.2.1 to 1.4.0 leaves the removed `exaflow-globalworker` StatefulSet and Service running in each federation namespace (where the pod still matches the 1.4.0 `app: exaflow-worker` discovery Service and keeps the Application `OutOfSync`). After syncing 1.4.0, remove the obsolete workload and Service in every federation namespace:

```bash
kubectl -n federation-<name> delete --ignore-not-found \
  statefulset/exaflow-globalworker svc/exaflow-globalworker
```

Deleting the StatefulSet leaves its `csv-data-exaflow-globalworker-*` PVCs intact; inspect or back up any retained data before removing those PVCs manually.

## Adding a remote node to a hybrid federation

See [hybrid-federations.md](hybrid-federations.md#adding-a-remote-node) and the step-by-step runbook in `deployments/hybrid/federations/<federation>/remote-node/README.md`.

## Customising applications per federation

Each federation patches the shared app templates from `deployments/shared-apps/`. To override values:

1. Edit `deployments/local/federations/<fed>/customizations/<app>-values.yaml`.
2. If you need structural overrides, modify the matching kustomize patch(e.g. `exareme2-kustomize.yaml`).

Argo CD detects the change on the next sync.

## Adding a shared application

To make a new application available to every federation:

1. Add the app under `deployments/shared-apps/<my-app>/` (manifests or Helm chart + values).
2. Reference it from each federation's `kustomization.yaml` that should pull it in.
3. Verify the destination AppProject permits the resource kinds your app needs by reviewing the relevant manifests under [`../projects/static/`](../projects/static/) or [`../projects/templates/federation/`](../projects/templates/federation/).

## Bumping Argo CD

See [argo-setup/README.md](../argo-setup/README.md#bumping-argo-cd).

## Dependency updates (Renovate + Dependabot)

Two bots keep dependencies current, split by ecosystem. Nothing is automerged — every PR needs human review.

### Renovate — everything except GitHub Actions

The [Mend Renovate GitHub App](https://github.com/apps/renovate) opens PRs on its recurring schedule (roughly hourly), configured in [`renovate.json5`](../renovate.json5) at the repo root. The Dependency Dashboard issue on GitHub lists every tracked dependency and pending update.

- **External app charts** (exareme2, mip-stack, datacatalog): bumps the `targetRevision` commit SHA and its `# <version>` comment together, resolved from the upstream repo's tags. The shared-apps baselines and the per-federation overrides under `deployments/hybrid/federations/**` get separate PRs; the exareme2 chart SHA and `exaflow_images.version` move in one PR.
- **Argo CD upstream** (`argo-setup/patches/kustomization.yaml`): bump PRs automatically trigger the ClusterRole drift check and the kind smoke test — follow [argo-setup/README.md](../argo-setup/README.md#bumping-argo-cd) before merging.
- **Submariner charts**, the **ECK/Elastic stack** (annotated `version:`/`tag:` keys in `common/monitoring/eck/values.yaml`, grouped into one PR), and the **HAProxy ingress controller image**.
- **yq/kustomize CI binaries**: version and SHA256 checksum are bumped together (checksum resolved from the GitHub release assets).

Deliberately ignored: `bitnami/kubectl` in the submariner copy-secret hook (the hook is scheduled for removal).

### Dependabot — GitHub Actions only

[`.github/dependabot.yml`](../.github/dependabot.yml) updates action versions **monthly**, grouped into a single PR, keeping the SHA-pinned-with-`# vX.Y.Z`-comment style. Renovate's github-actions manager is disabled so the two bots never open duplicate PRs.
