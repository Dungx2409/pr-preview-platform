# `cloudflared` (Cloudflare Tunnel Connector)

Hardened two-replica Cloudflare Tunnel deployment for exposing selected environments
(for example, public staging or production) without opening router ports or leaking
cluster credentials.

## 1. Prerequisites

- Bitnami Sealed Secrets controller installed in `kube-system`
  (see `platform/bootstrap/install-sealed-secrets.sh`) and `kubeseal` (`0.29.0`) locally.
- A remotely managed Cloudflare Tunnel created in Cloudflare Zero Trust Dashboard.

## 2. Create the SealedSecret (`cloudflared-tunnel-token`)

Never commit a plaintext tunnel token to Git. Seal it directly against the cluster's
Sealed Secrets controller and commit only the resulting `SealedSecret` manifest (or apply
it out-of-band):

```bash
kubectl apply -f platform/cloudflared/namespace.yaml

# Read token from stdin/env so it is not stored in shell history
read -rsp "Cloudflare Tunnel Token: " CF_TUNNEL_TOKEN && echo

kubectl create secret generic cloudflared-tunnel-token \
  --namespace=cloudflared \
  --from-literal=token="${CF_TUNNEL_TOKEN}" \
  --dry-run=client -o yaml \
| kubeseal \
    --controller-name=sealed-secrets-controller \
    --controller-namespace=kube-system \
    --format yaml \
> platform/cloudflared/sealed-secret-tunnel-token.yaml

unset CF_TUNNEL_TOKEN
kubectl apply -f platform/cloudflared/sealed-secret-tunnel-token.yaml
```

## 3. Deploy `cloudflared`

```bash
kubectl apply -f platform/cloudflared/namespace.yaml
kubectl apply -f platform/cloudflared/networkpolicy.yaml
kubectl apply -f platform/cloudflared/deployment.yaml
kubectl rollout status deployment/cloudflared -n cloudflared --timeout=120s
```

## 4. Tunnel Public Hostname Routing Rules

In Cloudflare Zero Trust (**Networks → Tunnels → Public Hostname**), order path-specific
rules before the catch-all rule so API and upload traffic reaches the backend service and
everything else reaches the frontend service:

| Priority | Public Hostname | Path | Service URL |
| --- | --- | --- | --- |
| 1 | `<env>.<domain>` | `/api/*` | `http://<release>-backend.<namespace>.svc.cluster.local:80` |
| 2 | `<env>.<domain>` | `/uploads/*` | `http://<release>-backend.<namespace>.svc.cluster.local:80` |
| 3 | `<env>.<domain>` | `/*` | `http://<release>-frontend.<namespace>.svc.cluster.local:80` |

Replace `<env>.<domain>`, `<release>`, and `<namespace>` with the target environment's
values (for example, `prod.example.com`, `auction-web`, `auction-prod`).

## 5. Matching `charts/app` v2 `NetworkPolicy` Contract

Application namespaces using `charts/app` v2 must explicitly allow ingress from the
`cloudflared` pods:

```yaml
networkPolicy:
  enabled: true
  ingressControllers:
    - namespace: cloudflared
      podSelector:
        matchLabels:
          app.kubernetes.io/name: cloudflared
```
