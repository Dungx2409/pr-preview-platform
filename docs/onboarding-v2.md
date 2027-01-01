# Multi-App Onboarding Guide (Platform v2)

Onboard any monolith or multi-service application repository onto `pr-preview-platform` v2 using
the OCI Helm chart (`oci://ghcr.io/dungx2409/charts/app:2.0.0`), Sealed Secrets, and the 5
SHA-pinned reusable GitHub Actions workflows.

> For legacy v1 single-repo onboarding (`root values.yaml` + `demo-app/`), see
> [`onboarding.md`](onboarding.md).

---

## Published Chart & Reusable Workflows

| Artifact | Purpose | Trigger / Inputs |
|---|---|---|
| `.github/workflows/publish-chart.yml` | Validates (`helm lint`, `golden-check.sh`, `kubeconform -strict`), packages, and pushes `charts/app` to `oci://ghcr.io/<owner>/charts` | Tag `chart-v*` or `workflow_dispatch` |

> **Required One-Time GHCR Step (Chart Visibility):** GHCR marks newly pushed packages as
> **Private** by default. Immediately after pushing `chart-v2.0.0`, open
> `https://github.com/users/<owner>/packages/container/package/charts%2Fapp/settings` (or the org
> package settings) → **Danger Zone** → **Change package visibility** → **Public**. This allows
> anonymous pulls from cross-repo PR CI and Argo CD.
>
> **Private-Chart Alternative:** Keep the package Private only if you configure GHCR read
> credentials in Argo CD (`argocd` repository secret for `ghcr.io/<owner>/charts`) and grant
> caller CI jobs `permissions: { contents: read, packages: read }` (for same-owner repos,
> `reusable-manifest-check.yml` automatically authenticates to `ghcr.io` with `GITHUB_TOKEN`,
> falling back to anonymous pull when login is unavailable).

| Reusable Workflow | Purpose | Trigger / Inputs |
|---|---|---|
| `reusable-manifest-check.yml` | `gitleaks` (`8.27.2`), `yamllint` (`1.38.0`), pulls OCI `charts/app`, renders every overlay with `base.yaml`, validates with `kubeconform -summary -strict` | `chart_registry`, `chart_name`, `chart_version`, `values_dir`, `overlays`, `run_gitleaks` |
| `reusable-preview.yml` | Per-service diff vs merge-base, Buildx GHA cache, local Trivy (`CRITICAL,HIGH`, blocking) before push, 8-char tag `<prefix>-<pr>-<sha8>`, retags unchanged services via `basename(image)`, blocks forks | `values_file`, `ns_prefix`, `tailnet_name`, `preview_label` |
| `reusable-preview-cleanup.yml` | Deactivates GitHub Deployments for `<prefix>-pr-<pr>`, deletes GHCR tags using `basename(svc.image)` (never `svc.name`), updates PR comment | `values_file`, `ns_prefix`, `preview_label` |
| `reusable-build-promote-dev.yml` | Builds each service once, scans locally with Trivy before push, pushes `sha-<shortsha>`, resolves `@sha256:...` via `docker buildx imagetools inspect`, updates `dev.yaml` via `yq`, opens PR using `GITOPS_PR_TOKEN` | `base_values_file`, `dev_values_file`, `base_branch` + secret `GITOPS_PR_TOKEN` |
| `reusable-promote-env.yml` | Zero rebuild; verifies source `@sha256:...` digests in GHCR via `imagetools inspect`, executes inside `environment: <target_environment>`, updates target YAML via `yq`, opens Promotion PR with digest diff & commit changelog | `source_values_file`, `target_values_file`, `target_environment`, `base_branch`, `release_ref` + secret `GITOPS_PR_TOKEN` |

---

## 5-Step Onboarding Flow

### Step 1: Containerize Each Service (`Dockerfile` + `.dockerignore`)

- Use pinned multi-stage base images (`@sha256:...` recommended).
- Run as a non-root UID (e.g., `10001:10001`) compatible with `readOnlyRootFilesystem: true`.
- Expose an unauthenticated liveness endpoint (e.g., `/live` or `/healthz`) and readiness endpoint.
- Add `.dockerignore` excluding `.git`, `.env*`, tests, and local caches.

### Step 2: Add `deploy/values/*.yaml`

Create the standard values layout in the application repository:

```text
deploy/values/
├── base.yaml      # Shared services[] definitions (name, image, port, buildDir, probes, paths)
├── preview.yaml   # Ephemeral PostgreSQL, Tailscale ingress, emptyDir uploads
├── dev.yaml       # Pinned @sha256:... digests + gitSha (auto-PR from main)
├── staging.yaml   # Pinned @sha256:... digests + gitSha (manual promote from dev)
└── prod.yaml      # Pinned @sha256:... digests + gitSha (manual sync + Required Reviewer)
```

> **Helm List Replacement Note:** Helm replaces arrays rather than merging items by `name`.
> Keep the full `services[]` entries (at minimum `name`, `image`, `port`, `digest`) in each
> persistent overlay (`dev.yaml`, `staging.yaml`, `prod.yaml`) so `yq` updates only `.digest`
> in place without dropping fields.

### Step 3: Seal Per-Environment Secrets with `kubeseal`

Ensure Sealed Secrets (`0.29.0`) is installed via `platform/bootstrap/install-sealed-secrets.sh`
and its master sealing key is backed up offline (never committed to Git).

Seal each environment's secret directly into `deploy/secrets/{dev,staging,prod}/sealed-secret.yaml`:

```bash
kubectl create secret generic <app>-<env>-secrets \
  --namespace <prefix>-<env> \
  --from-env-file=.env.<env> \
  --dry-run=client -o yaml \
| kubeseal --controller-namespace kube-system --format yaml \
  > deploy/secrets/<env>/sealed-secret.yaml
yq -i '.metadata.annotations["argocd.argoproj.io/sync-wave"] = "-2"' deploy/secrets/<env>/sealed-secret.yaml
```

> **Why `sync-wave: "-2"` is mandatory:** `charts/app` v2 runs Knex/DB migration Jobs at sync wave
> `"-1"` mounting `secrets.existingSecretName`. Without `argocd.argoproj.io/sync-wave: "-2"`,
> Argo CD submits the `SealedSecret` at wave `"0"` and deadlocks first-time `dev`, `staging`, and
> `prod` bootstrap waiting for the migration Job to read a Secret that has not been created yet.

Set `secrets.existingSecretName: <app>-<env>-secrets` in the overlay and enable
`useExistingSecret: true` only on services that require credentials (never on public frontend
containers). Note that `deploy/secrets/<env>/` is applied directly by Argo CD as a separate
source alongside Helm `deploy/values/`.

### Step 4: Add Thin `.github/workflows/*.yml` Callers

Pin every caller to the **exact 40-char commit SHA** of `pr-preview-platform` (never `@main`):

- **PR CI (`ci.yml`):** call `reusable-manifest-check.yml@<sha>` with `chart_version: "2.0.0"` and caller job permissions `contents: read` + `packages: read`.
- **PR Preview (`preview.yml`):** call `reusable-preview.yml@<sha>` on `pull_request` (`opened`, `synchronize`, `reopened`, `labeled`).
- **PR Cleanup (`preview-closed.yml`):** call `reusable-preview-cleanup.yml@<sha>` on `pull_request` (`closed`, `unlabeled`).
- **Dev Promotion (`cd-dev.yml`):** on push to `main`, call `reusable-build-promote-dev.yml@<sha>` passing `secrets.GITOPS_PR_TOKEN`.
- **Stage/Prod Promotion (`cd-promote.yml`):** on `workflow_dispatch` or `v*.*.*` tag, call `reusable-promote-env.yml@<sha>` passing `secrets.GITOPS_PR_TOKEN`.

Configure in the app repository settings:

1. Add fine-grained PAT secret `GITOPS_PR_TOKEN` (`contents: write`, `pull-requests: write`) so
   automated GitOps PRs trigger required PR checks.
2. Create GitHub Environments `staging` and `production`; enable **Required Reviewers** on
   `production`.
3. Create the PR trigger label (default: `preview`).

### Step 5: Register `projects/<app>.yaml`

Copy [`projects/_template.yaml.example`](../projects/_template.yaml.example) to
`projects/<app>.yaml`, set a unique `namespacePrefix` (no overlap with existing projects),
configure enabled environments (`prod.autoSync` stays `false`), and validate before opening a PR:

```bash
make check-projects
```

Once merged, Argo CD's `projects` ApplicationSet creates isolated `<app>-nonprod` and
`<app>-prod` `AppProject`s, the preview `ApplicationSet`, and per-environment `Application`s.

---

## Rollback

To roll back `dev`, `staging`, or `prod`, run `git revert` on the Promotion PR on `main` (which
restores the previous verified `@sha256:...` digests in `deploy/values/<env>.yaml`) and sync the
corresponding Argo CD `Application`.
