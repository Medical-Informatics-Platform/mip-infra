# RBAC layers

This page tells who can do what in the cluster and where each right is defined.
There are four layers.

| Layer | Limits | Defined in |
|---|---|---|
| 1 | What the Argo CD ServiceAccounts can do in Kubernetes | [`argo-setup/patches/`](../argo-setup/patches/) |
| 2 | What an Argo CD Application may sync, and to which namespaces | AppProjects in [`projects/`](../projects/) |
| 3 | What a person can do in the Argo CD UI, API and CLI | `argocd-rbac-cm` and the `roles` of each AppProject |
| 4 | What the workloads can do in Kubernetes | Files applied by hand in [`base/mip-infrastructure/`](../base/mip-infrastructure/) |

A sync succeeds only when Layer 1 and Layer 2 both allow it. Argo CD checks
Layer 2. Kubernetes checks Layer 1, so only Layer 1 limits what the ServiceAccount
token of the controller can do.

On this page *read* means get, list and watch. *Write* means create, update, patch
and delete.

## Layer 1: Argo CD ServiceAccounts

Argo CD runs in the namespace `argocd-mip-team`. The ClusterRoles of the upstream
installation are replaced with narrower ones.

`argo-setup/` is applied by hand. Argo CD does not sync it. A change takes effect
when the overlay is applied again, see
[Bumping Argo CD](../argo-setup/README.md#bumping-argo-cd).

### `argocd-application-controller`

This account does the syncs. Source:
[`patch-argocd-application-controller-clusterrole.yaml`](../argo-setup/patches/patch-argocd-application-controller-clusterrole.yaml).

| API group | Resources | Verbs |
|---|---|---|
| all | all | read |
| core | configmaps, namespaces, persistentvolumeclaims, secrets, serviceaccounts, services | write |
| core | pods | delete |
| `apps` | deployments, statefulsets, daemonsets, replicasets | write |
| `batch` | jobs, cronjobs | write |
| `networking.k8s.io` | ingresses, ingressclasses, networkpolicies | write |
| `gateway.networking.k8s.io` | gateways, gatewayclasses, referencegrants and the HTTP, gRPC, TLS, TCP and UDP routes | write |
| `cert-manager.io` | certificates, issuers, clusterissuers | write |
| `monitoring.coreos.com` | servicemonitors, prometheusrules | write |
| `argoproj.io` | applications, applicationsets, appprojects | write |
| `apiextensions.k8s.io` | customresourcedefinitions | write |
| `notebooks.mip.ebrains.eu` | notebookprofiles | write |
| `multicluster.x-k8s.io` | serviceexports | write |
| ECK groups (`*.k8s.elastic.co`) | elasticsearches, kibanas, beats, apmservers, enterprisesearches, agents, agentpolicies, elasticmapsservers, elasticsearchautoscalings | write |
| `projectcalico.org` | tiers | write |
| `projectcalico.org` | `tier.globalnetworkpolicies` named `remote-clusters.*` | write |
| Submariner support | `submariner.io` resources, Calico `ippools`, `nodes` and three OpenShift resources | see the file |

Not granted, on purpose:

- Roles, RoleBindings, ClusterRoles and ClusterRoleBindings. The controller cannot
  sync RBAC from any chart. RBAC is applied by hand (Layer 4).
- Admission webhook configurations.
- Create and update of pods.
- Write on Calico policies of the default tier. There is one exception, below.

Calico checks policy writes on the pseudo-resources `tier.networkpolicies` and
`tier.globalnetworkpolicies`. The resource name holds the tier: `remote-clusters.*`
means every policy of the tier `remote-clusters`.

One right of the controller is outside its ClusterRole. The Role
`argocd-mip-notebook-api-access` in the namespace `mip-notebooks-system` allows it to
write the Calico policy `mip-notebook-api-access` there. Update, patch and delete
are limited to this policy name. A create request has no name, so the controller
can create other default-tier Calico policies in this namespace. It cannot do so
in any other namespace. The Role is in
[`notebook-operator/rbac.yaml`](../base/mip-infrastructure/notebook-operator/rbac.yaml)
and is applied by hand.

### `argocd-server`

This account serves the UI and the API. Source:
[`patch-argocd-server-clusterrole.yaml`](../argo-setup/patches/patch-argocd-server-clusterrole.yaml).

| API group | Resources | Verbs |
|---|---|---|
| core | events, namespaces, configmaps, services, persistentvolumeclaims | read |
| core | pods, pods/log | read, delete, patch |
| `argoproj.io` | applications, applicationsets, appprojects, workflows | read, delete, patch |
| `apps` | deployments, replicasets, statefulsets, daemonsets | read, delete |
| `batch` | jobs | read, create, delete |
| `networking.k8s.io` | networkpolicies, ingresses, ingressclasses | read, delete, patch |
| `cert-manager.io` | clusterissuers | read |
| ECK groups | all | read |

It cannot read Secrets outside `argocd-mip-team`. The UI shows no manifest for
Secrets of other namespaces.

### Other components

- `argocd-applicationset-controller`: its ClusterRole has no rules. Every
  Application and ApplicationSet is in `argocd-mip-team`, and the Role in that
  namespace is enough. If `application.namespaces` is set one day, the ClusterRole
  needs rules again.
- The notifications controller, Dex, Redis and the repo server have no
  ClusterRole.

## Layer 2: AppProjects

Every Application belongs to one AppProject. The project lists the source
repositories, the destination namespaces and the kinds that may be synced.

*Workload set* in the table means: Application, Deployment, StatefulSet, DaemonSet,
Job, CronJob, Service, ConfigMap, Secret, PersistentVolumeClaim, ServiceAccount,
Pod, Ingress, NetworkPolicy and the Gateway API kinds.

| Project | Destination namespaces | Cluster-scoped kinds | Namespaced kinds |
|---|---|---|---|
| `mip-argo-project-infrastructure` | `argocd-mip-team` | Namespace, Application, ApplicationSet, AppProject | Application, ApplicationSet, AppProject |
| `mip-argo-project-common` | `mip-common-datacatalog`, `ingress-nginx`, `mip-notebooks-system`, `mip-athena` | Namespace, PersistentVolume, IngressClass, GatewayClass, ClusterIssuer | workload set, ServiceMonitor, PrometheusRule, Certificate, Issuer |
| `mip-argo-project-monitoring` | `elastic-system` | Namespace | workload set, every kind of the ECK groups |
| `mip-argo-project-federations` | `argocd-mip-team` | none | Application |
| `mip-argo-project-<federation>`, one for each federation | the namespace of the federation, `argocd-mip-team` | Namespace | workload set, ReplicaSet, ServiceExport, NotebookProfile |
| `mip-argo-project-security` | `federation-*`, `mip-common-*`, `mip-athena`, `mip-notebooks-system`, `argocd-mip-team` | Namespace, Calico Tier, Calico GlobalNetworkPolicy | NetworkPolicy of Kubernetes and of Calico |
| `mip-argo-project-submariner` | `submariner-operator` | CustomResourceDefinition, five `submariner.io` kinds | Deployment, DaemonSet, Service, ConfigMap, Secret, ServiceAccount, Role, RoleBinding, three `submariner.io` kinds |
| `default` | none | none | none |

Where the projects come from:

- [`projects/mip-infrastructure.yaml`](../projects/mip-infrastructure.yaml) is
  applied by hand at bootstrap.
- [`projects/static/`](../projects/static/) holds the fixed projects. The
  ApplicationSet `mip-argo-projects` syncs them.
- [`projects/templates/federation/`](../projects/templates/federation/) is a Helm
  chart. The ApplicationSet `mip-argo-projects-of-federations` renders it once for
  each federation directory.
- `default` is in
  [`base/argo-projects/argo-projects.yaml`](../base/argo-projects/argo-projects.yaml).
  It denies everything, so an Application without a project syncs nothing.

Blacklists:

- Every project except `mip-argo-project-submariner` blacklists ClusterRole,
  ClusterRoleBinding, the two admission webhook configurations and
  CustomResourceDefinition.
- The projects `common`, `federations`, `monitoring` and `security` also blacklist
  Role and RoleBinding. The pre-commit hook requires this for every file in
  `projects/static/`. A file can opt out with the comment `# rbac-lint: ignore`,
  and the submariner project does.

Where Layer 1 and Layer 2 differ, the narrower one decides:

- CustomResourceDefinition: Layer 1 allows the write, but only the submariner
  project allows the kind.
- Role and RoleBinding: the submariner project allows them, Layer 1 does not.
  They are not synced. They are in `submariner-rbac.yaml` (Layer 4).
- Pod: several projects list the kind, Layer 1 allows only delete.
- Calico NetworkPolicy: the security project allows it in all its namespaces,
  Layer 1 only in `mip-notebooks-system`.

## Layer 3: Argo CD users

The global policy is in `argocd-rbac-cm`
([`patch-argocd-rbac-cm.yaml`](../argo-setup/patches/patch-argocd-rbac-cm.yaml)).

| Role | Group | Rights |
|---|---|---|
| `role:platform-admin` | `argocd-admins` | everything |
| `role:platform-operator` | `argocd-operators` | get, sync and run actions on every Application; read logs; no exec |
| `role:readonly` | every other user who is logged in | read |

Each AppProject adds roles for its own Applications, under `roles`:

| Role | Projects | Group | Rights on the Applications of the project |
|---|---|---|---|
| `<name>-admin` | all | `argocd-admins` | get, create, update, delete, sync |
| `<name>-operator` | `common`, `monitoring`, `security` | `argocd-operators` | get, sync |
| `federation-developer` | `federations` and each federation project | `argocd-developers` | get, sync |

A federation project also accepts the groups `<federation>-admins` and
`<federation>-developers`.

The groups come from the `groups` claim of the single sign-on token. This
repository configures no single sign-on, and the group names are placeholders. The
built-in `admin` account is enabled, and these policies do not limit it.

## Layer 4: Workload RBAC, applied by hand

Argo CD cannot sync RBAC. The RBAC that workloads need is in the files below. A
cluster administrator applies them with `kubectl apply`, at installation and
after every change of a file. The commands are in
[getting-started.md](getting-started.md#3-apply-the-out-of-band-rbac).

| File | For | Contents |
|---|---|---|
| [`rbac/eck-beats-rbac.yaml`](../base/mip-infrastructure/rbac/eck-beats-rbac.yaml) | Filebeat and Metricbeat in `elastic-system` | ClusterRoles `eck-filebeat` and `eck-metricbeat` with their bindings |
| [`rbac/eck-snapshot-copy-rbac.yaml`](../base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml) | The snapshot copy job in `elastic-system` (optional) | Role `eck-snapshot-copy`: VolumeSnapshots in `elastic-system` only (get, list, create, delete). Admission policy `eck-snapshot-copy-volumesnapshots`: only its own VolumeSnapshots of the claim `elasticsearch-snapshots` |
| [`rbac/eck-platform-health-rbac.yaml`](../base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml) | The platform health job in `elastic-system` | ClusterRole `eck-platform-health`: list nodes, namespaces, EndpointSlices, Submariner Gateways and Endpoints. Role in `elastic-system`: get and patch the ConfigMap `eck-platform-health-state`, get the Elasticsearch `elasticsearch-sample`, the CronJobs `eck-lifecycle` and `eck-snapshot-copy`, and the pod `eck-snapshot-export-0` |
| [`rbac/eck-snapshot-export-rbac.yaml`](../base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml) | A server outside the cluster that pulls the copy of the snapshots (optional) | ServiceAccount `eck-snapshot-puller` with a token Secret. Role in `elastic-system`: scale and get the StatefulSet `eck-snapshot-export`, get and watch the pod `eck-snapshot-export-0`, exec in it. Admission policies `eck-snapshot-puller-exec`: only the commands `list` and `send` of the export, and `eck-snapshot-puller-scale`: only 0 or 1 replicas. The pod mounts the copy, read-only, and the encryption key, with no token and no network. `send` encrypts what it sends |
| [`rbac/eck-snapshot-admission.yaml`](../base/mip-infrastructure/rbac/eck-snapshot-admission.yaml) | The snapshot claims in `elastic-system` | Admission policy `eck-snapshot-claims`: refuses every delete of the claims `elasticsearch-snapshots` and `elasticsearch-snapshots-copy` |
| [`rbac/haproxy-public-rbac.yaml`](../base/mip-infrastructure/rbac/haproxy-public-rbac.yaml) | HAProxy ingress controller in `ingress-nginx` | ServiceAccount `haproxy-public`, a ClusterRole with its binding, a Role for leader election |
| [`rbac/submariner-rbac.yaml`](../base/mip-infrastructure/rbac/submariner-rbac.yaml) | Submariner operator, gateway, route agent and Lighthouse; the gateway route watchdog | The namespaces `submariner-operator` and `submariner-k8s-broker`, ClusterRoles, and Roles in both namespaces. The Role of the watchdog (`gateways`: get, `pods`: deletecollection) and an admission policy: it can delete only the route agent pod on its own node |
| [`rbac/submariner-remote-admission.yaml`](../base/mip-infrastructure/rbac/submariner-remote-admission.yaml) | The accounts `cluster-<id>` of remote clusters in `submariner-k8s-broker` | Role `submariner-remote-cluster` and four admission policies: a remote cluster can write only its own broker objects, only the subnets and the exports recorded at its enrollment, and no ServiceAccount can write an enrollment record |
| [`notebook-operator/rbac.yaml`](../base/mip-infrastructure/notebook-operator/rbac.yaml) | Notebook operator, spawn API and RBAC reconciler in `mip-notebooks-system`; the Argo CD controller | See below. The Role of the Argo CD controller is described in Layer 1 |

### Notebooks

Each federation runs a JupyterHub. The hub has no Kubernetes credential. A
notebook starts like this:

1. The hub asks the spawn API for a notebook. The spawn API checks the token of
   the hub with a TokenReview.
2. The spawn API creates a `Notebook` object and its token Secret in the
   namespace of the federation.
3. The notebook operator creates the pod and the volume claim. No other account
   creates notebook pods.

The three accounts are in `mip-notebooks-system`:

| Account | Rights | Where |
|---|---|---|
| `mip-notebook-spawn-api` | Notebook: get, create, delete. Secret: create | each federation namespace |
| | TokenReview: create | cluster |
| `mip-notebook-operator` | Pod and PersistentVolumeClaim: create, read. Notebook and NotebookProfile: read. Notebook status: update | each federation namespace |
| `mip-notebook-rbac-manager` | RoleBinding: create, list; update and delete of the two bindings above. `bind` on the two ClusterRoles above. ConfigMap: create; update and delete of `mip-notebooks-ca`. Namespace: get, list | cluster |
| | Its state ConfigMap, list and delete of pods, read of CertificateRequests | `mip-notebooks-system` |

`mip-notebook-rbac-manager` is the reconciler. It runs as a CronJob that Argo CD
syncs from `common/notebook-operator`. A federation namespace is a namespace with
a name `federation-*` and the label `mip.namespace-type=federation`. In each of
them the reconciler:

- binds the ClusterRoles `mip-notebook-spawn-api` and `mip-notebook-operator` with
  a RoleBinding,
- copies the certificate authority of the spawn API to the ConfigMap
  `mip-notebooks-ca`.

It removes both from every other namespace. It also keeps the list of namespaces
the operator watches, and restarts the operator when the list changes. A new
federation needs no RBAC step. Argo CD sets the label through the ApplicationSet
`federation-network-policies`.

RBAC cannot limit a create by name. Three admission policies
(ValidatingAdmissionPolicy) set the limits instead:

| Policy | Limit |
|---|---|
| `mip-notebook-rbac-manager` | The reconciler writes only the two RoleBindings, only in federation namespaces, with the fixed ClusterRole and account |
| `mip-notebook-rbac-manager-configmaps` | The reconciler writes only `mip-notebooks-ca` with the one key `ca.crt` in federation namespaces, and its own state ConfigMap |
| `mip-jupyterhub-secrets` | The spawn API creates only the Opaque Secret `<notebook>-<uid>-token` that is owned by a Notebook named `jupyter-*` |

The policies use `failurePolicy: Fail`. If a policy does not compile, the API
server denies every request that the policy matches, from every user, until the
policy is fixed or its binding is deleted.

The design is described in
[notebooks.md](notebooks.md).

## Checks

| Check | Verifies | Runs |
|---|---|---|
| [`.githooks/pre-commit`](../.githooks/pre-commit) | Every project in `projects/static/` blacklists Role and RoleBinding | At commit, after `git config core.hooksPath .githooks` |
| [`scripts/kind-argo-test.sh`](../scripts/kind-argo-test.sh) | Applies `argo-setup` on a kind cluster and tests the rights on this page: the ClusterRoles, the `default` project, the notebook reconciler, the Submariner route watchdog and the admission policies | In CI on pull requests that touch these files. Also locally, see [testing.md](testing.md) |
| [`scripts/check-upstream-argo-clusterroles.sh`](../scripts/check-upstream-argo-clusterroles.sh) | The upstream ClusterRoles of Argo CD are the same as the reviewed copy in `argo-setup/upstream-snapshot/`. Our ClusterRoles replace the upstream ones, so without this check a new upstream rule would be lost silently | In CI on pull requests that touch the ClusterRoles, and weekly |

## When you change something

- Argo CD must sync a new kind: add the write rule to the ClusterRole of the
  controller and add the kind to the whitelist of the AppProject, in the same pull
  request. Then apply `argo-setup` again.
- A chart contains RBAC: the sync fails. Turn the RBAC off in the chart values
  if the chart has a value for it, put the RBAC in a file under
  `base/mip-infrastructure/` and apply the file by hand.
- A new fixed AppProject: add the file under `projects/static/`, add the project
  to the list in `base/argo-projects/argo-projects.yaml`, and blacklist Role and
  RoleBinding.
- A new Argo CD version: follow
  [Bumping Argo CD](../argo-setup/README.md#bumping-argo-cd). If upstream changed
  its ClusterRoles, the ClusterRole check fails until the change is reviewed and
  the copy in `argo-setup/upstream-snapshot/` is updated.

## Known gaps

- No single sign-on is configured. The built-in `admin` account is enabled, and
  the Layer 3 policies do not limit it.
- The controller can write CustomResourceDefinitions (Layer 1), but only the
  submariner project needs it.
- The controller can create other default-tier Calico policies in
  `mip-notebooks-system`.
- `mip-argo-project-common` has `mip-notebooks-system` as a destination. A
  workload that git defines for this namespace can run with a notebook account.
  This is accepted: the repository is trusted.
- Parts of Layer 4 are copied from upstream charts, for example the Submariner
  RBAC. Nothing checks that they still match the chart version in use.
