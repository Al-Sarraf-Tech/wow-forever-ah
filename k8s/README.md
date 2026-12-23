# wow-forever-ah on K3s (Amarillo + Nobara over Tailscale)

Kubernetes manifests for running the `wow-forever-ah` server on a small
[K3s](https://docs.k3s.io/) cluster whose nodes talk to each other over
Tailscale.

| Node | Role | Tailscale IP |
| --- | --- | --- |
| Amarillo | K3s server (control plane + worker), holds the SQLite data | `<AMARILLO_TAILSCALE_IP>` |
| Nobara | K3s agent (worker) | `<NOBARA_TAILSCALE_IP>` |

The existing Docker deployment on Amarillo (host port `8765`) is left alone.
The Kubernetes Service uses NodePort `30765`, so both can run side by side.

## Files

| File | Purpose |
| --- | --- |
| `namespace.yaml` | Namespace `wow-forever-ah` |
| `pvc.yaml` | 2Gi `ReadWriteOnce` claim on the K3s `local-path` StorageClass for `/data` (SQLite) |
| `deployment.yaml` | 1 replica, `Recreate` strategy, non-root (uid 10001), read-only root fs, probes on `/health`, optional `envFrom` Secret `wow-forever-ah-secrets`, requests/limits |
| `service.yaml` | `NodePort`: Service port `8765` -> container `8765`, `nodePort: 30765` |
| `kustomization.yaml` | Ties the above together |

## 1. Preflight (read-only)

On each node:

```bash
tailscale ip -4                 # this node's Tailscale IPv4
sudo -n true && echo NOPASSWD   # passwordless sudo available?
sudo firewall-cmd --state       # firewalld? (Fedora/Nobara)
ss -lntup | grep -E ':(6443|8472|10250)\b'   # K3s ports should be free
```

Check the two nodes can reach each other: `tailscale ping <OTHER_TAILSCALE_IP>`.

## 2. Install the K3s server on Amarillo

```bash
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="server \
  --disable traefik \
  --flannel-iface=tailscale0 \
  --node-ip=<AMARILLO_TAILSCALE_IP> \
  --advertise-address=<AMARILLO_TAILSCALE_IP> \
  --tls-san=<AMARILLO_TAILSCALE_IP> \
  --write-kubeconfig-mode=644 \
  --kubelet-arg=fail-swap-on=false" sudo sh -
```

Notes:

- `--disable traefik`: K3s' built-in ingress would otherwise grab ports 80/443.
- `--flannel-iface=tailscale0` plus `--node-ip`: pod traffic between nodes is
  encapsulated over Tailscale instead of the LAN.
- `--kubelet-arg=fail-swap-on=false`: only needed if the node has swap enabled
  (kubelet refuses to start otherwise).
- K3s uses its own embedded containerd, separate from Docker, so existing
  Docker containers are not touched.

Check it came up:

```bash
sudo systemctl status k3s --no-pager
kubectl get nodes -o wide
```

### Firewall

Only needed if a host firewall filters `tailscale0`:

```bash
# firewalld, when tailscale0 is in a zone that does not already allow the tailnet
sudo firewall-cmd --permanent --zone=<ZONE_OF_tailscale0> --add-port=6443/tcp
sudo firewall-cmd --permanent --zone=<ZONE_OF_tailscale0> --add-port=8472/udp
sudo firewall-cmd --permanent --zone=<ZONE_OF_tailscale0> --add-port=10250/tcp
sudo firewall-cmd --reload

# ufw
sudo ufw allow in on tailscale0 to any port 6443 proto tcp
sudo ufw allow in on tailscale0 to any port 8472 proto udp
sudo ufw allow in on tailscale0 to any port 10250 proto tcp
```

## 3. Join Nobara as a worker

Read the node token on Amarillo and copy it to Nobara **without printing it**:

```bash
# on Amarillo: write to a root-only file
sudo install -m 600 /var/lib/rancher/k3s/server/node-token /root/k3s-node-token
# copy it over Tailscale (or any private channel), then delete the copy
```

On Nobara:

```bash
curl -sfL https://get.k3s.io | \
  K3S_URL="https://<AMARILLO_TAILSCALE_IP>:6443" \
  K3S_TOKEN_FILE=/root/k3s-node-token \
  INSTALL_K3S_EXEC="agent \
    --flannel-iface=tailscale0 \
    --node-ip=<NOBARA_TAILSCALE_IP> \
    --kubelet-arg=fail-swap-on=false" sudo sh -
sudo rm -f /root/k3s-node-token
```

(`K3S_TOKEN=<K3S_TOKEN>` also works, but a token file keeps the secret out of
shell history.)

Verify both nodes are `Ready`:

```bash
kubectl get nodes -o wide
```

## 4. Build and import the image

The Deployment uses the local image `wow-forever-ah:local` with
`imagePullPolicy: Never`. Build it from the repo root and import it into K3s'
containerd on **every node that may run the pod**:

```bash
docker build -f server/Dockerfile -t wow-forever-ah:local .
docker save wow-forever-ah:local | sudo k3s ctr images import -
```

On a worker node without Docker, copy the tarball over and run
`sudo k3s ctr images import wow-forever-ah.tar`.

## 5. Pin the data node

`local-path` volumes live on one node's disk, so the pod is pinned with
`nodeSelector: wow-forever-ah/data: "true"`. Label the node that should hold
the SQLite database (Amarillo):

```bash
kubectl label node <AMARILLO_NODE_NAME> wow-forever-ah/data=true
```

## 6. (Optional) Secrets

Create the Secret from your local `.env` without putting it in git:

```bash
kubectl -n wow-forever-ah create secret generic wow-forever-ah-secrets \
  --from-env-file=.env
```

The Secret is optional; without it the server runs with open ingest, same as
Docker with no `.env`.

## 7. Deploy

```bash
kubectl apply -k k8s/
kubectl -n wow-forever-ah rollout status deploy/wow-forever-ah
kubectl -n wow-forever-ah get pods,svc,pvc -o wide
```

Open the dashboard at `http://<AMARILLO_TAILSCALE_IP>:30765/` (or the Nobara
Tailscale IP; NodePorts are served on every node).

## Updating

After rebuilding the image and re-importing it:

```bash
kubectl -n wow-forever-ah rollout restart deploy/wow-forever-ah
```

## Removing

```bash
kubectl delete -k k8s/          # removes the app (PVC deletion also deletes data)
sudo /usr/local/bin/k3s-uninstall.sh         # on the server
sudo /usr/local/bin/k3s-agent-uninstall.sh   # on each worker
```
