# Network policies

This directory isolates the namespaces of the cluster. Every federation namespace and every common namespace gets a default deny with explicit allows. A Calico tier confines the traffic of the remote nodes of hybrid federations.

| Path | Content |
| --- | --- |
| `netpol.yaml` | The ApplicationSets and Applications that deploy the charts below |
| `federation/` | Chart for federation namespaces |
| `common-templates/` | Chart for common namespaces |
| `remote-clusters/` | Calico tier `remote-clusters` and its end-of-tier policy |
| `remote-networks/` | Chart for the policy of one hybrid federation in that tier |
| `diagram.svg` | Overview |

![Network policies](diagram.svg)

## Federation namespaces

The ApplicationSet `federation-network-policies` finds every federation (`deployments/local/federations/*`, `deployments/hybrid/federations/*/mip-infrastructure`) and applies the chart `federation/` to its namespace.

| Direction | Allowed |
| --- | --- |
| Ingress | the same namespace; the Argo CD namespace `argocd-mip-team` |
| Egress | the same namespace; DNS in `kube-system` (UDP and TCP 53); HTTP (80) and HTTPS (443) anywhere |

**Notebook pods** (`component: singleuser-server`) are not covered by these rules. They have their own rules in `federation/templates/notebook-network-policy.yaml`:

- Ingress: from the hub, on port 8888.
- Egress: to the hub API (8081), to `platform-backend` (8080), to DNS, and to the Jupyter AI proxy in `mip-athena` (`allow-notebook-to-codex-llm`).
- No external HTTP or HTTPS. `%pip install` and other downloads fail. DNS still resolves outside names.

A notebook runs user code and the shared examples, and it can get the platform token of its user. It must not be able to send the token out, so it has no internet access. A NetworkPolicy can only add access. This is why the notebook pods are left out of the namespace-wide rules: a rule on top of them could not take the internet away.

The namespace-wide rules open every other pod to the whole namespace. A policy on an Exaflow pod cannot keep the notebooks out. Only the egress rules of the notebooks do that: a notebook reaches neither Exaflow, nor the database of the backend, nor another notebook. To check, run this in a notebook terminal. It must time out. It must not fail on name resolution.

```bash
curl -m 5 http://exaflow-controller-service:5000/healthcheck
```

## Common namespaces

The ApplicationSet `common-network-policies` (`netpol.yaml`) applies the chart `common-templates/` to each listed namespace: `mip-common-datacatalog`, `mip-athena` (Jupyter AI proxy) and `mip-notebooks-system` (notebook operator and spawn API).

| Direction | Allowed |
| --- | --- |
| Ingress | the same namespace; Argo CD; federations, only where enabled (below) |
| Egress | the same namespace; DNS; HTTP and HTTPS |

Some namespaces need more, in `common-templates/templates/common-network-policies.yaml`:

- `mip-athena`: only the notebook pods of the federations can connect, and only `athena-proxy` reaches the inference server (`athenaProxy.upstream` in `common-templates/values.yaml`).
- `mip-notebooks-system`: the operator, the RBAC reconciler and the spawn API reach the API server. The hub pods of the federations reach the spawn API on port 8443. The namespace has no HTTP or HTTPS egress (`networkPolicy.noExternalEgress`).

### Federation access to common namespaces

Federations reach common namespaces only where `federationAccess` in `common-templates/values.yaml` allows it. It is set per federation type, read from the namespace label `mip.federation-type`. It is off for both types. For example, to let local federations reach the data catalog:

```yaml
federationAccess:
  local:
    enabled: true
    allowedCommonNamespaces:
      - mip-common-datacatalog
  hybrid:
    enabled: false
    allowedCommonNamespaces: []
```

### API server egress

Three components in `mip-notebooks-system` talk to the Kubernetes API: the notebook operator, the RBAC reconciler and the spawn API. The hubs of the federations do not.

- The Calico policy `mip-notebook-api-access` lets these three reach the API server through the Service `default/kubernetes`, and nothing else. Calico follows the endpoints of the Service, so git holds no control-plane address.
- The hub pods reach only the spawn API, on port 8443. They hold no Kubernetes credential.
- Argo CD can write default-tier Calico policies only in this namespace. The Role for it is in `base/mip-infrastructure/notebook-operator/rbac.yaml` and is applied by hand.

How the notebooks work: [notebooks.md](../../docs/notebooks.md).

## Remote clusters (Submariner)

Hybrid federations get the same default deny as local ones. The flows they need with their remote nodes are allowed per component and port in the `submariner-policies/` of the federation, with one `ipBlock` for each remote pod network. Design: [docs/hybrid-federations.md](../../docs/hybrid-federations.md).

The Calico tier `remote-clusters` adds a guard for the whole cluster. Calico checks it (order 500) before every Kubernetes NetworkPolicy. It needs Calico 3.29 or later (`kubectl get tiers.projectcalico.org` lists `default`).

- `remote-networks/` builds one policy for each hybrid federation, `remote-clusters.<namespace>`. It passes two flows to the NetworkPolicies of the federation: remote workers to the aggregation server, and the controller to the remote workers. It denies every other flow from or to the remote networks of the federation, in every namespace. The namespace is matched by `kubernetes.io/metadata.name`. The HTTP API of the controller is closed to remote networks, and other federations are closed like any other namespace.
- The last policy of the tier, `remote-clusters.pass-other-traffic`, passes all other traffic to the Kubernetes NetworkPolicies.
- The Deny rules apply to every pod. So the chart refuses a file without the `remoteNodes` list, a network wider than `/16`, a network outside the private ranges (`privateRanges`, RFC 1918), and a network that overlaps a private network of this cluster (`centralNetworks`: the pod and service networks).
- The public addresses of this cluster, also the API server and the nodes, need no list: no remote network can cover them. This holds only while they are public. If a node or the API server gets a private address, add it to `centralNetworks`. `check-central.sh` fails until you do.
- A refused file leaves its Application in error, and the last synced policy stays in place.
- The ApplicationSet `federation-remote-networks` reads `deployments/hybrid/federations/*/mip-infrastructure/remote-networks.yaml`, from the same repository as `federation-network-policies`. The namespace is the directory name. Nothing under `common/` names a federation or a network.
- The Application `netpol-remote-clusters` syncs the tier, and `netpol-<namespace>-remote` syncs the policy of each federation. Both are in the project `mip-argo-project-security`, which allows `Tier` and `GlobalNetworkPolicy`. The Argo CD application controller can write only policies named `remote-clusters.*` in this tier.

To add a remote node, put its pod network into the `submariner-policies/network-policy.yaml` of the federation, and its pod and service network into the `remote-networks.yaml` of the federation. Nothing under `common/` changes, not even for a new hybrid federation. `scripts/check-remote-cidrs.sh` (CI, needs `yq` and `helm`) checks that:

- both files agree with the `submariner-values*.yaml` of the node;
- no network overlaps another one or a network of this cluster;
- `centralNetworks` covers the private networks of this cluster, and the chart refuses an overlapping network, a public network and a file without `remoteNodes`;
- the rendered policy passes the networks to the namespace of the federation only.

## Add a namespace

- Federation: create its directory, `deployments/local/federations/<name>/` or `deployments/hybrid/federations/<name>/mip-infrastructure/`. The ApplicationSet applies the policies.
- Common namespace: add it to the list of the `common-network-policies` ApplicationSet in `netpol.yaml`, and to `federationAccess` if federations need it.

## Deployment

The `mip-infrastructure` ApplicationSet deploys this directory. The ApplicationSets in `netpol.yaml` create one Application per namespace. List them with `argocd app list | grep netpol-`. To deploy by hand: `kubectl apply -f common/security/netpol.yaml`.

The policy Applications do not prune. A policy removed from git stays on the cluster until you delete it.

## Troubleshooting

1. List the policies of the namespace: `kubectl -n <namespace> get networkpolicies`.
2. Check the labels of a federation namespace: `kubectl get namespace <namespace> --show-labels`. The policies of the common namespaces select federations by `mip.namespace-type` and `mip.federation-type`. The network-policy Applications set both.
3. Test DNS from the namespace: `kubectl -n <namespace> run test-dns --image=busybox --rm -it -- nslookup kubernetes.default`.

## Known limits

- **Notebook examples are reviewed code.** `notebook-examples-sync` (`deployments/shared-apps/mip-stack/notebook-examples`, one per federation) serves only the mip-examples commit pinned in `EXAMPLES_REVISION`. mip-examples takes changes only through reviewed pull requests, and Renovate moves the pin through a pull request here. Review the compare link of that pull request like code: the examples run in the notebooks of the users, next to their platform token. The sync pod uses the 80/443 egress of the federation, has no ServiceAccount token, and mounts only the examples volume, which notebooks mount read-only.
- **The worker isolation policies match no pod.** `federation/templates/exareme-network-policy.yaml` still selects the old labels `app: exareme2-*`. To enable it again, it needs correct selectors and complete rules: controller to worker 5672, worker to aggregation server 50051, worker to controller 5000, worker DNS. It also needs the `excludedSelector` parameter in `netpol.yaml`, and it changes local federations as well.
