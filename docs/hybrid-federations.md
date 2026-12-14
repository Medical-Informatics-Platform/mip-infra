# Hybrid federations

A hybrid federation runs its controller, its aggregation server and the MIP stack on the
central cluster. Its Exareme2 (exaflow) workers run on remote nodes, one single-node MicroK8s
cluster per site. Submariner connects the clusters.

A local federation runs everything on the central cluster. Local federations are in
`deployments/local/`, hybrid federations in `deployments/hybrid/`.

## Layout

```
central cluster (RKE2)                          remote node (MicroK8s)
  federation-z namespace                          federation-z namespace
    exaflow-controller  ---- gRPC 5672 ---->        exaflow-localworker
    exaflow-aggregation <--- gRPC 50051 ---         (site data)
    mip-stack
  submariner-operator: gateway (LoadBalancer)  <== IPsec / NAT-T ==  submariner-operator: gateway
  submariner-k8s-broker: broker (API server)   <-- TCP 6443 -------  operator, Lighthouse agent
```

- The remote node opens the tunnel. The central gateway answers at its LoadBalancer address
  on UDP 4500 (NAT-T) and UDP 4490 (NAT discovery). A remote node exchanges IPsec with this
  address only.
- The clusters route each other's pod and service networks. Network policies decide which
  flows pass.
- Lighthouse publishes each exported Service as
  `<service>.<namespace>.svc.clusterset.local` in every cluster.

## Central cluster

Argo CD manages everything except the enrollment objects and the files in
`base/mip-infrastructure/rbac/`. A cluster administrator applies those files by hand.

| Part | Path | Purpose |
| --- | --- | --- |
| Operator | `common/submariner/` | The Submariner operator chart and its Application. The operator also installs the broker CRDs. The broker is the namespace `submariner-k8s-broker` |
| RBAC applied by hand | `base/mip-infrastructure/rbac/submariner-rbac.yaml` | The namespaces, the roles that the Argo CD project may not create, the admission policy of the route watchdog |
| Broker accounts and policies | `base/mip-infrastructure/rbac/submariner-remote-admission.yaml` | The Role of the remote clusters and four admission policies |
| Broker credentials | `common/submariner/operator/broker-credentials.yaml` | The broker account of the central operator. Kubernetes writes its token Secret |
| IPsec PSK | Secret `submariner-ipsec-psk` in `submariner-operator` | Created once by hand. Never in git |
| Enrollment scripts | `deployments/hybrid/federations/federation-Z/enrollment/` | `enroll-remote.sh`, `verify-enrollment.sh`, `revoke-remote.sh`, `check-central.sh` |
| Federation | `deployments/hybrid/federations/federation-Z/mip-infrastructure/` | Exareme2 and the MIP stack in `federation-z`. The ApplicationSets find the directory. `federation-z.yaml` is a wrapper Application for a bootstrap by hand only |
| Worker discovery | `.../customizations/exareme2-values.yaml` | `controller.workers_dns`: the local worker Service and the clusterset name of the remote workers |
| Remote flows | `.../submariner-policies/` | NetworkPolicies per component and port, and the ServiceExport of the aggregation server |
| Remote networks | `.../remote-networks.yaml` | The pod and service network of each remote node. Input of the Calico policy of the federation |
| Remote-clusters tier | `common/security/remote-clusters/`, `common/security/remote-networks/` | The Calico tier, and the chart of the policy of each federation |

Two prerequisites belong to the installation of the cluster, not to this repository. Check
both after a node is redeployed:

- One worker node has the label `submariner.io/gateway=true`. The gateway runs there, and
  MetalLB announces the gateway address from it. If the label is missing, run
  `kubectl label node <worker> submariner.io/gateway=true` and tell the provider.
- The Calico API server serves `projectcalico.org/v3`
  (`kubectl get apiservice v3.projectcalico.org`). The operator, the route agents and the
  Calico tier need it. When it does not work, the operator log shows
  `stale GroupVersion discovery: projectcalico.org/v3`. One known cause: the account
  `calico-apiserver` cannot list ConfigMaps in the whole cluster.

Run `enrollment/check-central.sh` before every join and after every change. It only reads,
and sends server-side dry runs. It checks the gateway and its routing, the watchdogs, Calico,
the broker and its credentials, cluster DNS, the exports, the admission policies, every
enrollment and the network policies.

## Remote nodes

Argo CD does not manage remote nodes. Follow the runbook:
[`remote-node/README.md`](../deployments/hybrid/federations/federation-Z/remote-node/README.md).

| Script | Purpose |
| --- | --- |
| `reset-node.sh` | Cleans a node that has a failed or partial installation |
| `preflight.sh` | Checks before the installation, before the join, and on a joined node (`--stage health`) |
| `setup-tools.sh` | Base packages, and `subctl` at the Submariner version |
| `setup-microk8s.sh` | MicroK8s with the networks and RBAC of the node, the Calico API server, the route watchdog, the IPsec firewall, the gateway label |
| `join-submariner.sh` | Installs the Submariner operator chart with the enrolled identity |
| `deploy-worker.sh` | The exaflow worker, its Service, its ServiceExport and its NetworkPolicy |

The broker address is in the values file of each node, `remote-node/submariner-values*.yaml`.
Credential files and cluster IDs are never committed.

The node installs the operator chart with Helm, not with `subctl join`. `subctl join` needs a
`broker-info.subm` file and a PSK in the `Submariner` resource, and this setup has neither.
`subctl` is installed at the same version for `show`, `diagnose` and `uninstall`.

## Credentials of a remote node

Enrollment gives the node a cluster ID and three values. Each value has its own encoding. A
wrong CA gives `x509` errors, and a wrong PSK gives a tunnel that never authenticates.

| Value | Source on the central cluster | Given to the chart as |
| --- | --- | --- |
| Token | `kubectl create token cluster-<id>` (bound, with an expiry) | plain text |
| CA | ConfigMap `kube-root-ca.crt` | base64 |
| PSK | `.data.psk` of the Secret `submariner-ipsec-psk` | base64, exactly as stored |

The central gateway reads the PSK from the mounted Secret and encodes it in base64. A remote
node uses the Helm value as it is. So both sides use the stored base64 string.

The cluster ID is chosen at enrollment, by default `rn-<8 hex characters>`. It is the
Submariner cluster ID of the node and the identifier of its worker. Keep the mapping from
cluster ID to site in the internal tracking system.

## Broker accounts and admission policies

Two kinds of accounts write to the broker namespace `submariner-k8s-broker`:

- `submariner-operator/submariner-broker-client`, used only by the central operator. Its Role
  can read Secrets in the broker namespace, because the broker secret syncer of the operator
  needs it. Keep no Secret in that namespace. `check-central.sh` fails if one appears.
- `cluster-<id>`, one for each remote node, created by `enroll-remote.sh`. Its Role
  `submariner-remote-cluster` has no access to Secrets or ServiceAccounts. Four admission
  policies limit it:

| Policy | Rule |
| --- | --- |
| `submariner-remote-cluster-ownership` | The account writes only objects with its own cluster ID: Cluster and Endpoint by `spec.cluster_id` and name, EndpointSlice and per-cluster ServiceImport by label, aggregated ServiceImport by its entry in `status.clusters`. A new aggregated ServiceImport is named `<service>-<namespace>`, and a clusterset IP names its allocator. Only the last exporting cluster can delete an aggregated ServiceImport |
| `submariner-remote-cluster-subnets` | The subnets of an Endpoint are within the networks of the enrollment record |
| `submariner-remote-cluster-exports` | Lighthouse objects publish only the Services of the enrollment record |
| `submariner-remote-cluster-records` | No ServiceAccount writes an enrollment record. People do, with the enrollment scripts |

The enrollment record is the ConfigMap `cluster-<id>` in the broker namespace. It holds
`subnets` and `exports`. `exports` is a comma-separated list of `<namespace>/<service>`. By
default a node can export the worker Service of its federation. A record without `exports`
allows no export. To change the exports:

```bash
kubectl -n submariner-k8s-broker patch configmap cluster-<id> --type merge \
  -p '{"data":{"exports":"<namespace>/<service>,<namespace>/<service>"}}'
./verify-enrollment.sh CLUSTER_ID=<id> IMPERSONATE=true
```

Remove an export from the record only after the node has withdrawn it. If you remove it
first, the broker refuses the update of the node that takes it out of the shared import, and
you must remove the node from that import by hand.

`revoke-remote.sh` deletes the account, which makes all its tokens invalid, and the broker
objects of the node.

Whoever has the token of a node and the PSK can act as that node, within its enrolled subnets
and exports. The network policies limit what such a node can reach.

## Network policies

A hybrid federation namespace gets the same default deny as a local one.
`submariner-policies/network-policy.yaml` allows two flows with the remote nodes, per
component:

| Flow | On the central cluster | Port |
| --- | --- | --- |
| Controller to the remote workers (gRPC tasks) | egress from `app=exaflow-controller` | TCP 5672 |
| Remote workers to the aggregation server | ingress to `app=exaflow-aggregation-server` | TCP 50051 |

Remote nodes reach nothing else. The HTTP API of the controller (TCP 5000) has no
authentication and starts computations. It is closed, and the controller is not exported.

The rules list pod networks only. The controller connects to the pod addresses of the remote
workers, because the worker Service is headless. Remote pods keep their own source address
towards central Services.

The Calico tier `remote-clusters` (order 500) is checked before every Kubernetes
NetworkPolicy. So it also protects namespaces that have no policies of their own.

- Each hybrid federation has one policy in the tier, `remote-clusters.<namespace>`. The chart
  `common/security/remote-networks` builds it from the `remote-networks.yaml` of the
  federation. The policy passes the two flows above to the NetworkPolicies of the federation.
  It denies every other flow from or to the remote networks of the federation, in every
  namespace.
- The policy matches the namespace by the label `kubernetes.io/metadata.name`, which only the
  API server sets. A remote node never reaches another federation. A node that serves two
  federations needs a separate address range for each.
- The last policy of the tier, `remote-clusters.pass-other-traffic`, passes all other traffic
  to the next tier.
- The ApplicationSet `federation-remote-networks` creates one Application for each file,
  `netpol-<namespace>-remote`. It reads the same repository as `federation-network-policies`,
  so a federation is defined in one place.
- `remote-networks.yaml` decides deny rules for every pod of the cluster. Review a change to
  it like a change to a policy.
- The chart refuses a file without the `remoteNodes` list. It also refuses a network that is
  wider than `/16`, outside the private ranges (RFC 1918), or overlapping a private network of
  this cluster (`centralNetworks`: the pod and service networks). A refused file leaves its
  Application in error, and the last synced policy stays in place.
- So no remote network can cover the public addresses of this cluster, such as the API server
  and the nodes. This holds only while they are public. If a node or the API server gets a
  private address, add it to `centralNetworks`. `check-central.sh` fails until you do.
- When a file is removed, its policy stays on the cluster until you delete it.

`scripts/check-remote-cidrs.sh` runs in CI. It checks that the node values files,
`remote-networks.yaml` and the NetworkPolicies agree, that no network overlaps another, and
that the chart refuses bad input. `check-central.sh` checks the policies on the cluster.

Remote pods can reach the Service address of the Kubernetes API. That traffic ends on the
host, where no workload policy applies. Only authentication protects it.

## Add a remote node

1. In the repository:
   - add the pod network of the node as an `ipBlock` to every rule of
     `submariner-policies/network-policy.yaml`,
   - add an entry with its pod and service network to `remote-networks.yaml`,
   - add its values file `remote-node/submariner-values-<node>.yaml`.

   CI checks that the three agree.
2. Merge, and let Argo CD sync the policies of the federation.
3. Follow the runbook: enroll, set up, join, deploy the worker.

Give every node its own networks. All remote workers of a federation export the same Service
name, so one clusterset name covers them all. Record the cluster ID and the expiry of the
token.

## Remove a remote node

1. Remove the worker and Submariner on the node, or reset the node.
2. On the central cluster, run `revoke-remote.sh CLUSTER_ID=<id>`. It also deletes the
   Submariner Endpoint of the node. Until then, the platform health job reports the node as
   down to Teams (`common/monitoring/eck/README.md`, "Platform alerts"). Check that the copy on
   the central cluster is gone:

   ```bash
   kubectl -n submariner-operator get endpoints.submariner.io -l submariner-io/clusterID=<id>
   ```

3. Remove the entry of the node from `remote-networks.yaml`, and its `ipBlock`s from
   `submariner-policies/network-policy.yaml`.

## Check a join

1. Tunnel: `subctl show connections` shows `connected` on both sides, and
   `subctl show gateways` on the node shows `active`.
2. Routing and DNS: the smoke test of the runbook exports an nginx Service from the node and
   fetches it from the central cluster. The enrollment record of the node must list the test
   Service during the test.
3. Federation: the worker is ready, `kubectl -n federation-z get serviceimport` lists
   `exareme2-test-workers-service`, and `/datasets_locations` of the controller lists the
   remote datasets.

`preflight.sh --stage health` checks the side of the node.

## Versions and upgrades

| Component | Pin | Updated by |
| --- | --- | --- |
| Submariner chart, central | `common/submariner/operator/kustomization.yaml` | Renovate, group `submariner` |
| Submariner chart and `subctl`, remote | `SUBMARINER_VERSION` in `setup-tools.sh`, `join-submariner.sh`, `preflight.sh` | Renovate, same group |
| MicroK8s | `MICROK8S_CHANNEL` in `setup-microk8s.sh` | By hand, close to the Kubernetes minor version of the central cluster |
| Exaflow worker image | `remote-node/exaflow-worker/statefulset.yaml` | Renovate. Keep it equal to `exaflow_images.version` in `deployments/shared-apps/exareme2/values.yaml` |
| Remote tokens | Expiry recorded at enrollment | By hand: enroll and join again before the expiry |

The pinned Submariner version is 0.25.0. Upgrade the central cluster and all nodes in one
maintenance window:

1. Apply the changes to the RBAC that is applied by hand.
2. Let Argo CD sync the central chart. The operator updates the CRDs and restarts its
   components. The tunnels are down for about a minute.
3. Upgrade every remote node with the runbook (Operations, "Upgrade Submariner").
4. Run `check-central.sh` after the central sync and after the last node.

Check the release notes for a new libreswan major version. In that case the two ends refuse
each other's IPsec child SAs, and the tunnels stay `connecting` until the node runs the same
version.

A new apply of the CoreDNS chart, at an RKE2 upgrade or restart, removes the
`clusterset.local` forward from the cluster CoreDNS. Clusterset names then stop resolving.
`check-central.sh` detects it, and this command writes the forward again:

```bash
kubectl -n submariner-operator rollout restart deploy/submariner-operator
```

The roles applied by hand grant these verbs on purpose. Do not remove them:

- operator: `list` on `servicecidrs`, to find the service network; `list` and `watch` on
  `brokers`, because it caches Broker objects in all namespaces;
- every component: ConfigMaps in `submariner-operator` (Role `submariner-component-config`);
- gateway: `list` and `watch` on Secrets in `submariner-operator`, because its certificate
  requestor starts in every mode.

The chart also gives the operator write access to NetworkPolicies. The operator does not use
it, so the role applied by hand leaves it out.

## Known gaps

- **Health check of the controller.** The controller resolves all `workers_dns` names
  together, also in its health check. If one name does not resolve, for example because a
  remote node is down, the controller restarts until it resolves. Add a clusterset name only
  after its remote workers are exported and ready. Remove it together with the last node.
- **No hub and spoke.** Submariner connects every gateway to every other gateway. Each remote
  node has a host firewall that allows IPsec only with the central gateway address
  (`setup-microk8s.sh`, and UFW in the hardening playbook). The NetworkPolicy of the worker
  admits only the central networks.
- **Policy routing on the gateway node.** The route agent installs the rule
  `from all lookup 150` and the table-150 routes once, and does not repair them. A
  systemd-networkd restart can remove them, by its cleanup of foreign routes or by a DHCP
  renewal. Every connection then shows `error` while the tunnels stay up. A networkd drop-in
  prevents the first cause. Watchdogs repair both: the DaemonSet
  `submariner-gateway-route-watchdog` on the central cluster, and the service
  `submariner-route-watchdog` on remote nodes. Recovery takes about two minutes.
- **Leftover Lighthouse export records.** The Lighthouse agent treats every ServiceImport in
  its namespace with its cluster ID as an export record. A leftover record can publish an
  address that the Service does not have. `check-central.sh` reports such records. To fix:
  delete the leftover records, then the agent pod
  (`kubectl -n submariner-operator delete pod -l app=submariner-lighthouse-agent`). To export
  the Service again, delete its ServiceExport and let Argo CD create it again. Do not apply
  the file by hand at the same time.
- **Enrollment records as policy parameters.** An account without its own record passes the
  subnet and export policies, when other records exist. The scripts keep the record while the
  account can write, and `check-central.sh` reports an account without one. Before
  Kubernetes 1.38 the API server stops reading the records for good, without an error, once
  no bound policy uses them. Change the subnet and export policies only with `kubectl apply`,
  and always keep at least one of their bindings. `verify-enrollment.sh` shows the condition.
- **Exaflow interfaces without authentication.** The network decides who reaches them. The
  aggregation server accepts any caller from the remote networks of the federation. A node
  that knows the request identifier of a computation can add to it, lower the number of
  expected workers, or remove it. A node learns the identifiers of the computations it takes
  part in. Without an identifier in the request, the controller generates sequential ones. So
  requests must carry an identifier that cannot be guessed, such as a UUID.
- **Namespace labels.** The network-policy ApplicationSets manage the labels `name`,
  `mip.namespace-type` and `mip.federation-type` of each namespace. The notebook RBAC
  reconciler relies on `mip.namespace-type: federation`.

## Host hardening of remote nodes

The setup playbook of the linux-server-management repository hardens the hosts: inventory
group `remote-nodes`, `inventories/mip/group_vars/remote-nodes/vars.yml`. The group provides
what this design needs:

- outgoing TCP 6443 to the broker API;
- UDP 500, 4500 and 4490 with the central gateway address only;
- traffic on `cali+`, `vxlan.calico` and `vx-submariner`, and forwarding between them and the
  uplink;
- host traffic into the tunnel towards the central pod and service networks, for the health
  check of the gateway;
- IP forwarding and loose reverse-path filtering;
- the kernel modules `vxlan`, `esp4`, `xfrm_user`, `ip_set`, `nf_tables` and `squashfs`;
- the networkd drop-in and the route watchdog of the runbook;
- snap refreshes and automatic reboots in the same night window.

Incoming UDP 4500 and 4490 stay closed, because the node opens the tunnel. Open UDP 4800
between nodes, and the metrics ports 8080 and 8081, only when a remote cluster gets a second
node or is monitored.
