# Notebooks

This page tells how a notebook server is started on the platform, which
components take part, and what each of them is allowed to do.

## Overview

Each federation runs a JupyterHub, here called the hub. A user who logs in gets a
notebook server: one pod with a home volume, in the namespace of the federation.

Two rules decide the design:

- Users reach the hub, so the hub holds no Kubernetes credential.
- A notebook pod runs user code, so it has no ServiceAccount token and no
  internet access.

The hub does not talk to the Kubernetes API. It asks the spawn API for a
notebook. The spawn API creates a `Notebook` object, and the notebook operator
creates the pod from it.

```text
federation-<name>                      mip-notebooks-system

  hub ──── HTTPS, port 8443 ────────▶  spawn API    creates the Notebook and its token Secret
   │                                   operator     creates the pod and the volume claim
   │ port 8888                         reconciler   binds the two accounts in each federation
   ▼
  notebook pod
```

## Components

| Component | Namespace | Defined in | Applied by |
|---|---|---|---|
| Hub | each federation | `mip` chart, with `jupyterhub.spawner: operator-api` in [`mip-stack/values.yaml`](../deployments/shared-apps/mip-stack/values.yaml) | Argo CD |
| `NotebookProfile`: image, resources and home volume of the notebook pods | each federation | `mip` chart | Argo CD |
| Spawn API, two replicas | `mip-notebooks-system` | [`spawn-api.yaml`](../common/notebook-operator/manifests/spawn-api.yaml) | Argo CD |
| Notebook operator | `mip-notebooks-system` | [`deployment.yaml`](../common/notebook-operator/manifests/deployment.yaml) | Argo CD |
| Reconciler, a CronJob that runs every five minutes | `mip-notebooks-system` | [`rbac-manager-cronjob.yaml`](../common/notebook-operator/manifests/rbac-manager-cronjob.yaml), [`reconcile.sh`](../common/notebook-operator/manifests/reconcile.sh) | Argo CD |
| Certificate authority of the spawn API | `mip-notebooks-system` | [`notebooks-ca.yaml`](../common/notebook-operator/manifests/notebooks-ca.yaml) | Argo CD, issued by cert-manager |
| Network policies | both | [`common/security/`](../common/security/) | Argo CD |
| Accounts, RBAC and admission policies | cluster | [`notebook-operator/rbac.yaml`](../base/mip-infrastructure/notebook-operator/rbac.yaml) | by hand |
| The CRDs `Notebook` and `NotebookProfile` | cluster | `mip` repository, at the release tag | by hand |

The spawn API and the operator are the same image, `hbpmip/mip-notebook-operator`.
The spawn API runs it with `--mode=spawn-api`.

The parts that are applied by hand are listed in
[getting-started.md](getting-started.md#3-apply-the-out-of-band-rbac).

## How a notebook starts

1. The user starts a server in the hub. The hub sends a `PUT` request to the
   spawn API.
2. The hub signs the request with a ServiceAccount token for the audience
   `mip-notebook-operator`. The token is valid for one hour and the kubelet
   renews it. The Kubernetes API server does not accept a token with this
   audience, so the token is useful only at the spawn API.
3. The spawn API checks the token with a TokenReview. It accepts only the account
   `jupyterhub` of the namespace named in the request, and only if the namespace
   name starts with `federation-`.
4. The spawn API creates the `Notebook`, and then the Secret
   `<notebook>-<uid>-token` that holds the hub API token of this server.
5. The operator creates the home volume claim if it does not exist, and the pod.
   Image, resources and volume come from the `NotebookProfile`. The hub cannot
   change the profile.
6. The hub asks the spawn API for the status until it is `Running`. Then it
   proxies the user to the pod on port 8888.

To stop a server the hub sends `DELETE`. The `Notebook` is deleted, and
Kubernetes removes the pod and the Secret with it. The home volume claim stays.

If the federation namespace has a bound volume claim `notebook-examples`, the
operator mounts it read-only in new notebooks, at `~/work/.mip-examples`.

The spawn API has three requests:

| Request | Result |
|---|---|
| `PUT /v1/namespaces/<namespace>/servers/<name>` | Creates the `Notebook` and its token Secret |
| `GET /v1/namespaces/<namespace>/servers/<name>` | Returns the phase, the URL and the last message |
| `DELETE /v1/namespaces/<namespace>/servers/<name>` | Deletes the `Notebook` |

The operator, the requests and the hub spawner are described in the `mip`
repository:
[documentation/notebook-operator.md](https://github.com/Medical-Informatics-Platform/mip/blob/HEAD/documentation/notebook-operator.md).

## TLS between the hub and the spawn API

- cert-manager issues a private certificate authority, valid for ten years, and
  from it the serving certificate of the spawn API. The serving certificate is
  valid for one year and is renewed 30 days before it ends. The spawn API loads
  the new one without a restart.
- The reconciler copies the public certificate of the authority to the ConfigMap
  `mip-notebooks-ca` in each federation. It reads the certificate from the status
  of a CertificateRequest, never from a Secret.
- The hub mounts the ConfigMap and verifies the Service name of the spawn API.
  In the hub pod the token and the certificate are in
  `/var/run/secrets/mip-notebook-operator/`.
- The objects of the authority are named `notebook-api-proxy-*`. Do not rename
  them. A new name creates a new authority.

## Rights

| Component | Rights in Kubernetes |
|---|---|
| Hub | None. No token is mounted at the standard path |
| Notebook pod | None. No token is mounted |
| Spawn API | In federation namespaces: get, create and delete of `Notebook`, create of Secret. In the cluster: create of TokenReview. An admission policy limits the Secret to the token Secret of a `Notebook` |
| Operator | In federation namespaces: create and read of pods and volume claims, read of `Notebook` and `NotebookProfile`. No Secrets |
| Reconciler | The two RoleBindings and the ConfigMap `mip-notebooks-ca` in federation namespaces. Two admission policies allow nothing else |

The exact rules and the admission policies are in
[rbac-layers.md](rbac-layers.md#notebooks).

The spawn API and the operator have separate accounts for a reason. An account
that creates pods can read every Secret of the namespace, because a pod can mount
it. The operator creates pods, so it has no port that a hub can reach. The spawn
API has such a port, so it cannot create pods and cannot read Secrets.

The audit log of the API server shows the spawn API as the creator of a
`Notebook`. The annotation `notebooks.mip.ebrains.eu/requested-by` on the
`Notebook` names the hub account that asked for it.

## The reconciler

A federation namespace is a namespace with a name `federation-*` and the label
`mip.namespace-type=federation`. Argo CD sets the label through the ApplicationSet
`federation-network-policies`.

On every run the reconciler:

1. Creates the RoleBindings `mip-notebook-operator` and `mip-notebook-spawn-api`
   in each federation namespace.
2. Writes the ConfigMap `mip-notebooks-ca` in each federation namespace.
3. Removes its RoleBindings and ConfigMaps from every other namespace.
4. Writes the list of federation namespaces to the ConfigMap
   `mip-notebook-operator-watch`. The operator reads the list at start. When the
   list changes, the reconciler deletes the operator pod and the Deployment
   starts a new one.

What follows from this:

- A new federation needs no notebook step. It works within five minutes.
- On a new cluster the operator pod waits in `CreateContainerConfigError` until
  the first run has written the list.

## Network

| From | To | Port | Policy |
|---|---|---|---|
| Hub | Spawn API | 8443 | `allow-jupyterhub-to-spawn-api` in the federation, `mip-notebook-spawn-api` in `mip-notebooks-system` |
| Spawn API, operator, reconciler | Kubernetes API server | the port of the Service `default/kubernetes` | Calico policy `mip-notebook-api-access` |
| Hub | Notebook pod | 8888 | `allow-notebook-within-namespace` |
| Notebook pod | Hub API | 8081 | `allow-notebook-within-namespace` |
| Notebook pod | `platform-backend` | 8080 | `allow-notebook-within-namespace` |
| Notebook pod | DNS | 53 | `allow-notebook-within-namespace` |
| Notebook pod | `athena-proxy` in `mip-athena`, the Jupyter AI proxy | 8080 | `allow-notebook-to-codex-llm` |

- The spawn API accepts connections only from hub pods of federation namespaces.
- `mip-notebook-api-access` denies everything else that the three pods send. They
  reach the API server and nothing more, not even DNS.
- A notebook pod has no internet access. `%pip install` and other downloads fail.
  It reaches neither Exaflow nor the database of the backend.
- The hub has no rule for the API server.

The policies are in
[`common/security/`](../common/security/README.md).

## Versions

These belong to one MIP release and are changed together:

- the `mip` chart revision in
  [`mip-stack.yaml`](../deployments/shared-apps/mip-stack/mip-stack.yaml),
- the CRDs, applied by hand from the same release tag,
- the image of the operator and the spawn API, in `deployment.yaml` and
  `spawn-api.yaml`,
- the hub and notebook images, in `mip-stack/values.yaml`.

The images are pinned by digest.

## Operation

The Argo CD Application `mip-notebook-operator` does not prune. An object that is
removed from git stays in the cluster until it is deleted by hand.

The commands to check a running setup are in
[operations.md](operations.md#the-notebook-spawn-api).

| Symptom | Cause |
|---|---|
| The operator pod stays in `CreateContainerConfigError` | The ConfigMap `mip-notebook-operator-watch` does not exist yet. The reconciler writes it on its first run |
| The reconciler logs `no Ready certificate request from issuer notebook-api-proxy-ca` | cert-manager has not issued the certificate. `mip-notebooks-ca` is not written, and the hubs cannot verify the spawn API |
| The reconciler logs `no federation namespace bound` | No namespace has both the name `federation-*` and the label. The operator exits when its list is empty |
| The spawn API answers 401 | The token is not accepted for the audience `mip-notebook-operator` |
| The spawn API answers 403 | The caller is not the `jupyterhub` account of the namespace in the request, or the namespace is not named `federation-*` |
| The spawn API answers 429 | The rate limit of this namespace is reached |
| `%pip install` fails in a notebook | Intended. Notebook pods have no internet access |

The spawn API logs every denied request with the namespace, the reason and the
user name: `kubectl -n mip-notebooks-system logs deploy/mip-notebook-spawn-api`.

## If a component is compromised

| Component | What the attacker can do |
|---|---|
| Hub | Start and stop notebooks of its own federation. Its token works only at the spawn API |
| Spawn API | Start and stop notebooks in the federations, and create the token Secrets that the admission policy allows. It cannot create pods or read Secrets |
| Operator | Create pods in the federations, and so read their Secrets. No hub can connect to it |
| Notebook pod | Call the hub API, the backend API and the Jupyter AI proxy. It can get the platform token of its user from the hub, and this is why it has no internet access |

## Known gaps

- The log pipeline keeps only namespaces with `federation` in the name. The log
  of the spawn API is not collected.
