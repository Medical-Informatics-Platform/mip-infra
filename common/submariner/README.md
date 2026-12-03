# Submariner (central cluster)

This directory deploys the Submariner operator on the central cluster. Submariner connects the
central cluster to the remote nodes of hybrid federations.

The central cluster also hosts the broker. The broker is the namespace
`submariner-k8s-broker`, where the clusters publish their endpoints and exports. The broker
needs no chart: the operator installs the broker CRDs.

- Design: [docs/hybrid-federations.md](../../docs/hybrid-federations.md)
- Remote nodes: [remote-node runbook](../../deployments/hybrid/federations/federation-Z/remote-node/README.md)

| Path | Content |
| --- | --- |
| `submariner.yaml` | Argo CD Application `submariner-operator` |
| `operator/` | The operator chart, rendered by Kustomize with `values.yaml`; the broker account of the operator; the DaemonSets of the gateway node |
| `base/mip-infrastructure/rbac/submariner-rbac.yaml` | Namespaces and RBAC, applied by hand, because the Argo CD project may not create them |

## Prerequisites

- Calico with VXLAN, and the Calico API server (`projectcalico.org/v3`). The route agent
  creates IP pools through it.
- Pod and service networks that no other cluster of the clusterset uses.
- MetalLB, or another LoadBalancer, for the gateway address.
- Network:
  - TCP 6443 from every remote node to the API server;
  - UDP 4500 and 4490 from every remote node to the gateway address;
  - UDP 4800 between the nodes of a cluster that has several nodes.
- `subctl` at the deployed version, for `show`, `diagnose` and `uninstall`.

## Install

1. Apply the RBAC (see [getting started](../../docs/getting-started.md), step 3):

   ```bash
   kubectl apply -f base/mip-infrastructure/rbac/submariner-rbac.yaml
   ```

2. Create the IPsec PSK once, in `submariner-operator` only. All clusters of the clusterset
   share it. It is never stored in git.

   ```bash
   kubectl -n submariner-operator create secret generic submariner-ipsec-psk \
     --from-literal=psk="$(openssl rand -base64 64 | tr -d '\n')"
   ```

   A new PSK re-keys the clusterset: every remote node must then be enrolled and joined again.
3. Let Argo CD sync the Application `submariner-operator`. By hand:
   `argocd app sync submariner-operator`.

The operator reaches the broker with its own account,
`submariner-operator/submariner-broker-client` (`operator/broker-credentials.yaml`).
Kubernetes writes the token of the account and the cluster CA into the Secret
`submariner-broker-client-token`, and `submariner.brokerK8sSecret` points to it. The token does
not expire. To rotate it, delete the Secret. Argo CD creates it again, and Kubernetes issues a
new token.

The Role of this account can read Secrets in the broker namespace, so keep no Secret there.
Remote nodes never get this token. Each remote node has its own `cluster-<id>` account.

## Configuration

`operator/values.yaml`:

- `submariner.clusterId`: the ID of this cluster in the clusterset.
- `submariner.clusterCidr`: the pod network. Leave `submariner.serviceCidr` empty; the operator
  finds it.
- `submariner.brokerK8sSecret` and `ipsec.pskSecret`: the Secrets with the broker credentials
  and the PSK. The operator mounts them as files. Leave `broker.token`, `broker.ca` and
  `ipsec.psk` empty.
- Globalnet is off, because the networks of all clusters differ.

Settings that the chart does not offer are Kustomize patches in `operator/kustomization.yaml`,
for example the gateway address below.

## Gateway node

The gateway runs on the node with the label `submariner.io/gateway=true`, and MetalLB
announces the gateway address from it. The label belongs to the node configuration of the
provider. After a node is redeployed, check it with `subctl show gateways` or
`check-central.sh`. If the label is missing, run
`kubectl label node <worker> submariner.io/gateway=true` and tell the provider.

The operator owns the LoadBalancer Service `submariner-gateway` (UDP 4500 and 4490) and
replaces its spec on every reconcile. So the address is pinned with the annotation
`metallb.io/loadBalancerIPs`, in `spec.loadBalancerServiceAnnotations` of the `Submariner`
resource. Remote nodes exchange IPsec only with this address. It is set in three places.
Change them together:

- `operator/kustomization.yaml`
- `deployments/hybrid/federations/federation-Z/remote-node/central.env`
- the `remote-nodes` group of the hardening inventory

On the gateway node, the route agent installs the rule `from all lookup 150` and the table-150
routes to the remote networks once. If they disappear, the health-check pings of the gateway
fail: every connection shows `error` while the tunnels stay up, and Lighthouse stops answering
for the remote clusters. The central nodes cannot be reached over SSH, so two DaemonSets on the
gateway node handle this:

- `submariner-gateway-node-config` (`operator/gateway-node-networkd.yaml`) writes the networkd
  drop-in `/etc/systemd/networkd.conf.d/10-submariner-foreign-routes.conf`
  (`ManageForeignRoutes=no`, `ManageForeignRoutingPolicyRules=no`). With it, a networkd
  restart keeps the routes. The pod mounts only that directory. It has no network, no API
  access and no capabilities, and it restarts nothing. The file takes effect at the next
  networkd start.
- `submariner-gateway-route-watchdog` (`operator/gateway-route-watchdog.yaml`) repairs the
  other losses. Every minute it reads the Gateway object of its node. When the gateway is
  active and a connection is in `error` in two checks in a row, it deletes the route agent pod
  on that node. The new pod installs the rule and the routes again. Restarts are at least 15
  minutes apart. While a restart does not clear the errors, the interval doubles, up to 4
  hours. Log: `kubectl -n submariner-operator logs ds/submariner-gateway-route-watchdog`.

The watchdog:

- does not use the host network, so Calico policy and the remote-clusters tier apply to it;
- opens no port;
- runs as non-root, without capabilities, on a read-only root filesystem;
- uses a token that is valid for one hour;
- has a liveness probe: the container restarts when the loop has not run for 5 minutes.

Its Role allows `get` on Gateway objects and `deletecollection` on pods. The admission policy
`submariner-gateway-route-watchdog` limits the deletes to the route agent pod on its own node.
Both are in `submariner-rbac.yaml`; apply them before the sync. The image `alpine/kubectl` is
pinned by digest and must stay within the version skew of kubectl to the API server. Change
the tag and the digest together.

To repair by hand, restart the route agent on the gateway node and look at the table:

```bash
kubectl -n submariner-operator delete pod -l app=submariner-routeagent \
  --field-selector spec.nodeName=$(kubectl get nodes -l submariner.io/gateway=true -o jsonpath='{.items[0].metadata.name}')
kubectl -n submariner-operator exec ds/submariner-gateway -- sh -c 'ip rule show | grep 150; ip route show table 150'
```

## Check

`deployments/hybrid/federations/federation-Z/enrollment/check-central.sh` checks the central
side and everything that the remote nodes depend on. Quick checks:

```bash
kubectl -n submariner-operator get pods
subctl show connections
subctl show gateways
kubectl -n submariner-k8s-broker get clusters.submariner.io,endpoints.submariner.io   # registered clusters
```

The smoke test of the remote-node runbook checks routing and clusterset DNS from end to end.

## Delete

The Application in `submariner.yaml` has no `resources-finalizer.argocd.argoproj.io`. A
cascading delete would remove the operator together with the `Submariner` resource. The
cleanup of that resource needs the operator, so the deletion would hang. Deleting the
Application removes only the Application object, and the parent Application can create it
again.

To uninstall Submariner:

1. Delete the `Submariner` resource and wait until its cleanup ends.
2. Remove the operator.
3. Remove the broker namespace, if needed.

The Application syncs with `prune: false`. A manifest removed from git stays on the cluster
until you delete it.

## Troubleshooting

- Tunnel, DNS and credential problems: the troubleshooting section of the remote-node runbook.
- Argo CD problems, such as Applications stuck on finalizers:
  [docs/troubleshooting.md](../../docs/troubleshooting.md).
