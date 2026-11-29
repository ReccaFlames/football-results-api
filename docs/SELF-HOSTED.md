# Home server plan (k3s)

Plan for running a [private instance](PRIVATE.md) on a home server: a single-node k3s cluster that
also hosts the operator's other experiments. Decided 2026-11-27 in
[ADR 0011](adr/0011-home-server-runs-single-node-k3s-with-flux.md); tracked as roadmap item 22.
The Compose path in [DEPLOYMENT.md](DEPLOYMENT.md) (Oracle VM, Caddy) stays valid for other
deployments; the provider rules there and in [PRIVATE.md](PRIVATE.md) apply here unchanged.

Nothing is published by this plan: no PyPI release, no MCP Registry entry, no `v*` tag. Only
container images go to GHCR, because the cluster pulls them from there.

## Decisions

| Area | Decision |
| --- | --- |
| Instance | One private instance (`FOOTBALL_RESULTS_ANONYMOUS_ACCESS=false`), full `config/competitions.yaml`. No demo instance for now |
| Hardware | Home PC: Intel Celeron (amd64), 8 GB RAM, 128 GB disk, behind the home router |
| OS | Ubuntu Server 26.04 LTS, headless, no full-disk encryption; unattended-upgrades, `ufw` deny inbound |
| Cluster | k3s, single node, pinned version; bundled Traefik, CoreDNS, local-path storage, network policies |
| Host setup | Ansible playbook in the private `homelab` repository, run from the Mac |
| Admin access | Tailscale only: SSH and the kube API on the host's tailnet address; admin UIs through the Tailscale Kubernetes operator |
| Public access | Cloudflare Tunnel (`cloudflared` in the cluster) to Traefik; no router port forwarding. Domain with Cloudflare DNS (free plan) |
| Hostnames | One public subdomain per experiment, this one `football.<domain>`; admin tools never public |
| Delivery | Public GitHub repository; CI builds `api` and `web` images to public GHCR on every green push to `main`; Flux (GitOps) pulls them |
| Manifests | This repository: Kustomize base in `deploy/k8s/` (no secrets). `homelab` repository: cluster, platform, per-app overlays, secrets |
| Secrets | SOPS with age in the `homelab` repository; the age key only on the server and in the operator's password manager |
| Database | CloudNativePG operator, one instance |
| Backups | Deferred (decided 2026-11-29): this is a test instance and the operator accepts data loss. No Barman Cloud plugin, object store, or restic for now; see [Later](#later) |
| Monitoring | kube-prometheus-stack without Alertmanager; the repository's Grafana dashboard and alert rules (Telegram); external uptime check |
| Isolation | Per experiment: namespace, default-deny NetworkPolicy, Pod Security `restricted`, ResourceQuota and LimitRange |
| Environments | Production only. Compose on the Mac stays the development and integration-test setup |
| Data | Start empty; the scheduler fills current seasons, past seasons are imported with the admin refresh job |
| Out of scope | Demo instance, publishing (item 15), multi-node, log aggregation |

## Architecture

```text
                    Internet                                   Tailnet (admin only)
                       │                                              │
             Cloudflare edge (TLS, DNS)                      Mac: ssh, kubectl, flux,
                       │ tunnel (outbound only)               Grafana in the browser
┌──────────────────────┼───────────────────── home server ────────────┼──────────────────┐
│ Ubuntu 26.04 · ufw (deny inbound) · tailscaled · k3s                │                  │
│                      ▼                                              ▼                  │
│  cloudflared ──▶ Traefik (kube-system) ──┬─▶ web  ──▶ api    Tailscale operator ─▶ Grafana
│   (ns cloudflared)                       └─▶ api                                       │
│                                                                                        │
│  ns football: api · scheduler · web · toolbox · CNPG cluster `football-db` · PVC keys │
│  ns flux-system · cnpg-system · monitoring · tailscale · (later: one ns per experiment) │
└────────────────────────────────────────────────────────────────────────────────────────┘
                         No off-site backups for now (deferred)
```

### Routes

Traefik replaces Caddy and carries the same path routes (an `Ingress` or `IngressRoute` in
`deploy/k8s/`):

| Path on `football.<domain>` | Service |
| --- | --- |
| `/`, `/request-access`, `/static/*`, `/favicon.ico` | `web:8001` |
| Everything else | `api:8000` |

Keep Traefik access logs off: they would hold client IPs outside the retention promised on
`/privacy`.

### Client addresses and trusted proxies

```text
visitor ─▶ Cloudflare edge ─▶ cloudflared pod ─▶ Traefik pod ─┬─▶ api
                                                              └─▶ web pod ─▶ api
```

Cloudflare puts the visitor's address in `X-Forwarded-For`. All three in-cluster hops have pod
addresses in the k3s cluster CIDR, so:

- `FOOTBALL_RESULTS_TRUSTED_PROXIES=10.42.0.0/16` (k3s default `--cluster-cidr`; check it in the
  k3s config). The API then picks the rightmost untrusted address: the visitor.
- Traefik must keep incoming forwarded headers from cloudflared: set
  `entryPoints.web.forwardedHeaders.trustedIPs` to the same range through a `HelmChartConfig`.
- **Verify** after the first deploy, from outside the home network: two different clients get
  separate rate-limit counters (`RateLimit` headers), and `POST /request-access` counts per
  visitor, not per pod.

## Resource budget

Planning numbers for 8 GB RAM; set them as requests and limits, then measure with Grafana and adjust.

| Component | Memory (limit) |
| --- | --- |
| Ubuntu, tailscaled, k3s server, containerd, CoreDNS, Traefik, metrics-server | ~1.3 GB |
| Flux (source, kustomize, helm, notification, image reflector and automation) | ~0.4 GB |
| cloudflared, Tailscale operator and proxy | ~0.2 GB |
| CloudNativePG operator + `football-db` (one instance, `shared_buffers` 256 MB) | ~1.1 GB |
| `api` 384 Mi, `scheduler` 256 Mi, `web` 128 Mi, `toolbox` 128 Mi | ~0.9 GB |
| Prometheus (retention 15 d, `retentionSize` 8 GB), Grafana, node-exporter, kube-state-metrics, operator | ~1.5 GB |
| **Headroom for experiments** | **~2.5 GB** |

Disk (128 GB): about 15 GB OS, 20 GB container images (kubelet image GC thresholds), 10 GB
PostgreSQL with local WAL, 8 GB Prometheus, the rest for experiments. Set the `football` namespace
quota around 1 CPU / 2 GiB requests and 3 GiB limits.

## Phases

Each phase ends in a state you can check. Roadmap item 22 tracks them as sub-tasks.

### 0. GitHub and images (this repository)

1. Create the public repository and push `main`:
   `gh repo create ReccaFlames/football-results-api --public --source . --push`. Confirm the first
   CI run is green. Protect `main` (require the CI check). Do not push a `v*` tag: it runs
   `release.yml` (ADR 0009).
2. Add an image workflow: on push to `main`, call `ci.yml` (`workflow_call`), then build
   `Dockerfile` and `web/Dockerfile` for `linux/amd64` and push
   `ghcr.io/reccaflames/football-results-api` and `ghcr.io/reccaflames/football-results-web`
   tagged `main-<run_number>-<short sha>` (sortable for Flux), with `packages: write` only in that
   job. Make both GHCR packages public.
3. Add the `deploy/k8s/` Kustomize base (see [The app base](#the-app-base)) and a CI step that
   renders it and validates it with `kubeconform -strict` (CRD schemas for CloudNativePG,
   Traefik, and Prometheus Operator from a catalog). Not in pytest: tests stay offline.

### 1. Host (the `homelab` repository, Ansible)

1. Install Ubuntu Server 26.04 LTS with OpenSSH, a non-root admin user, and your Mac's SSH key.
   Reserve the server's address in the router (DHCP lease).
2. Ansible playbook, first run over the LAN, later runs over the tailnet:
   - `unattended-upgrades` with automatic reboots in a night window; `needrestart`.
   - SSH: keys only, no root login, `ListenAddress` on the tailnet address once Tailscale is up.
   - Tailscale (`tailscale up --ssh=false`, key expiry disabled for the server node, ACL: only
     your devices may reach it).
   - `ufw`: deny inbound, allow `tailscale0`; allow the k3s pod and service networks
     (`10.42.0.0/16`, `10.43.0.0/16`) so in-cluster traffic is not dropped.
   - k3s, pinned version, `--tls-san` with the tailnet name and address, `--write-kubeconfig-mode
     600`, `--secrets-encryption`, kubelet `container-log-max-size=10Mi` and
     `container-log-max-files=3`.
   - The log retention timer ([Logs and privacy](#logs-and-privacy)).
   - Directory for the age key (`/root/.config/sops/age/keys.txt`, mode 600), filled by hand.
   - Ubuntu 26.04 workaround: `sysctl kernel.apparmor_restrict_unprivileged_unconfined=0`.
     Without it, containers run as `cri-containerd.apparmor.d//&unconfined`, processes in a pod
     cannot signal each other, and PostgreSQL stays in recovery. Remove it once k3s ships
     containerd 2.3.8 or later (k3s-io/k3s#13625, containerd/containerd#14590); the `homelab`
     README says how.
3. Copy the kubeconfig to the Mac with the server URL set to the tailnet name. Check:
   `kubectl get nodes` from the Mac with Tailscale on, and that it fails with Tailscale off.

### 2. Platform (the `homelab` repository, Flux)

1. Create the private `homelab` repository and run `flux bootstrap github` with a read-write
   deploy key (image automation commits tag bumps). Generate the age key, add its public part to
   `.sops.yaml`, and give Flux the `sops-age` secret.
2. Cluster add-ons, each a Flux `HelmRelease` or `Kustomization`, in dependency order:
   - Traefik `HelmChartConfig`: forwarded-header trusted IPs, access logs off.
   - `cloudflared` with a remotely managed tunnel token (SOPS). In Cloudflare: public hostname
     `football.<domain>` → `http://traefik.kube-system.svc.cluster.local:80`, Always Use HTTPS.
   - Tailscale Kubernetes operator (OAuth client in SOPS); Grafana exposed as a tailnet device
     with HTTPS.
   - CloudNativePG operator (no backup plugin while backups are deferred).
   - kube-prometheus-stack: Alertmanager off, Grafana with the sidecar loading dashboards and
     alert rules from labelled ConfigMaps, admin password in SOPS. The Telegram contact point is
     a provisioning file stored as a Secret (written as text, never interpolated, because Grafana
     turns numeric-looking values into numbers).
3. A namespace template for experiments: `Namespace` with Pod Security `restricted` labels,
   default-deny `NetworkPolicy` (ingress and egress) plus DNS egress, `ResourceQuota`,
   `LimitRange`.
4. Check: `flux get all -A` is ready; Grafana opens over the tailnet; the cluster dashboard shows
   the node.

### 3. The app (both repositories)

1. In `homelab`, two Flux `Kustomization`s (see [What the overlay provides](#what-the-overlay-provides)):
   `apps/football/` (the namespace from the template with a larger memory quota, the instance
   ConfigMap, and SOPS secrets: Telegram bot token and chat ID, optionally the football-data.org
   token and TheSportsDB key, later the Prometheus admin key), and the app itself from a Flux
   `GitRepository` for this repository (branch `main`, path `deploy/k8s`) with the hostname
   patch. Flux `ImageRepository` and `ImagePolicy` (`^main-(?P<n>[0-9]+)-[0-9a-f]+$`, numeric on
   `n`) per image, and an `ImageUpdateAutomation` that commits new tags to `homelab` `main`.
2. Settings that differ from the Compose `.env` in [PRIVATE.md](PRIVATE.md#1-settings):
   - `FOOTBALL_RESULTS_DATABASE_URL` built from the CloudNativePG app secret
     (`postgresql+psycopg_async://$(DB_USER):$(DB_PASSWORD)@football-db-rw:5432/football`; check
     the generated password is URL-safe and passes `weak_database_password`).
   - `FOOTBALL_RESULTS_PUBLIC_BASE_URL=https://football.<domain>`.
   - `FOOTBALL_RESULTS_TRUSTED_PROXIES=10.42.0.0/16`.
   - `FOOTBALL_RESULTS_API_KEYS_FILE=/app/secrets/api-keys.yaml` on the keys volume.
   - `FOOTBALL_RESULTS_ANONYMIZE_LOG_IPS=true`, `FOOTBALL_RESULTS_LOG_RETENTION_DAYS=14`.
   - `FOOTBALL_RESULTS_WEB_API_URL=http://api:8000`, `FOOTBALL_RESULTS_WEB_PUBLIC_API_URL=`
     (empty: one origin, relative links).
   - `FOOTBALL_RESULTS_USER_AGENT` and `FOOTBALL_RESULTS_OPERATOR_CONTACT`.
3. First start: a private instance refuses to start without the keys file. Let the `toolbox`
   create it first (phase 4, admin key for Prometheus); `api` crash-loops until then, which is
   expected once. Issue the Prometheus key straight into its SOPS file (`issue ... 2>/dev/null`
   prints only the key), so it never lands in the shell history or the clipboard. The app
   `Kustomization` waits for health only after this first start; on a rebuilt cluster, apply it
   without `wait` until the keys file exists.
4. Check from the Mac:
   `kubectl -n football exec deploy/toolbox -- python -m app.config check`; then from outside the
   home network: the landing page with the form, `401` without a key, `/health` with
   `"scheduler":"ok"`, `/privacy`, and the forwarded-address check above.

### 4. Operating keys and access requests

All `python -m app.config` commands run in the `toolbox` Deployment (the API image with
`sleep infinity`, the database URL, and the keys volume mounted read-write) over the tailnet:

```bash
kubectl -n football exec deploy/toolbox -- python -m app.config keys --file /app/secrets/api-keys.yaml issue ...
kubectl -n football exec deploy/toolbox -- python -m app.config access-requests list
kubectl -n football exec deploy/toolbox -- python -m app.config access-requests approve <id>
```

The helpers replace the file atomically in the same directory, and the API's `KeysFileWatcher`
sees the new inode on the shared volume. Both pods mount the same `ReadWriteOnce` local-path volume,
which works because there is one node. The commands that apply in [PRIVATE.md](PRIVATE.md) sections 3–5
are the same; only the prefix differs.

### 5. Monitoring, go-live

Backups are deferred, so a lost disk loses the database and the keys file. Recovery is a
rebuild: the scheduler refills current seasons, past seasons are imported again, and keys are
issued again. The age key lives in the password manager, so the `homelab` secrets survive.

1. UptimeRobot (free) on `https://football.<domain>/health`, alerting unless the body contains
   `"scheduler":"ok"`; this also catches power and internet outages, which Grafana cannot report.
2. Run the agent evals in `evals/` once against the instance (by hand, never in CI), with a
   short-lived client key in `FOOTBALL_RESULTS_EVAL_API_KEY` (evals/README.md, "A private
   instance"); revoke it afterwards.
3. Import past seasons with the admin refresh job if wanted (DEMO.md, "Importing a past season",
   with an admin key from the toolbox).

## The app base

`deploy/k8s/` in this repository, with no secrets, no hostname, and no namespace hard-coded
(`kubectl kustomize deploy/k8s`; CI validates it with `kubeconform -strict`):

- `Deployment`s `api`, `scheduler`, `web`, `toolbox`: one replica each, `strategy: Recreate`,
  UID 10001, `runAsNonRoot`, `seccompProfile: RuntimeDefault`, all capabilities dropped, read-only
  root filesystem with an `emptyDir` on `/tmp`; resource requests and limits from the budget
  above. `api` runs `docker-entrypoint.sh` (migrations, then Uvicorn), so two API pods must never
  start together. `api` is ready on `/health` (503 while the database is down) but only restarted
  when its port stops answering; `web` is ready on `/favicon.ico`, which does not call the API.
  `api` and `toolbox` mount the `api-keys` volume (read-only and read-write) and set
  `FOOTBALL_RESULTS_API_KEYS_FILE`; the scheduler does not need it.
- `Service`s `api` and `web`; the path routes as two `Ingress`es (class `traefik`, entry point
  `web`; `web` at router priority 100 for `/`, `/request-access`, `/static/`, `/favicon.ico`, `api`
  at priority 1 for everything else); a `PersistentVolumeClaim` `api-keys` (100 Mi).
- CloudNativePG `Cluster` `football-db` (one instance, PostgreSQL 17 minimal image, database and
  owner `football`, 10 Gi), without backups for now. The database URL is built in
  each pod from the generated `football-db-app` Secret.
- `NetworkPolicy`s: default deny in both directions plus DNS; `api` from Traefik, `web`, and
  Prometheus; `web` from Traefik; the database from `api`, `scheduler`, `toolbox`, and the
  CloudNativePG operator; egress to the database and (for `api` and `scheduler`) public addresses
  on 80 and 443 (90minut.pl is plain HTTP); the database to the Kubernetes API (the `kubernetes`
  Service on 443, the node on 6443), and no public egress for the database.
- `ServiceMonitor` `api` for `/metrics` with the admin key as a bearer token; it sets
  `job="football-results-api"`, which the dashboard and alert rules select on.
- Grafana dashboard and alert rules (with the notification policy) as ConfigMaps labelled
  `grafana_dashboard` and `grafana_alert`, generated by `observability/grafana/kustomization.yaml`
  from the files Compose mounts, so there are no copies. The base includes that directory as a
  resource (Kustomize allows directories with their own kustomization outside the root, not single
  files).
- The shared settings (`ANONYMOUS_ACCESS=false`, `TRUSTED_PROXIES=10.42.0.0/16`,
  `ANONYMIZE_LOG_IPS=true`, `LOG_RETENTION_DAYS=14`, `LOG_FORMAT=json`) as a generated ConfigMap,
  and the image tags of the last known build in `kustomization.yaml`.

### What the overlay provides

The `homelab` overlay is two Flux `Kustomization`s: `football-namespace` (`apps/football/` in
`homelab`: namespace, ConfigMap, Secrets) and `football` (this repository, path `./deploy/k8s`,
`targetNamespace: football`, depends on the first, CloudNativePG, and monitoring). Together they
add:

| Object | Contents |
| --- | --- |
| ConfigMap `football-results-instance` | `FOOTBALL_RESULTS_PUBLIC_BASE_URL=https://football.<domain>`, `FOOTBALL_RESULTS_OPERATOR_CONTACT`, `FOOTBALL_RESULTS_USER_AGENT` |
| Secret `football-results-secrets` (SOPS) | must exist; any of `FOOTBALL_RESULTS_TELEGRAM_BOT_TOKEN` and `FOOTBALL_RESULTS_TELEGRAM_CHAT_ID` (both or neither), `FOOTBALL_RESULTS_FOOTBALL_DATA_API_TOKEN`, `FOOTBALL_RESULTS_THESPORTSDB_API_KEY`. Leave out keys you don't have: an empty TheSportsDB key overrides the free default |
| ResourceQuota patch | the template's `quota` raised to `requests.memory` 2 Gi, `limits.memory` 3 Gi (the base requests ~1 Gi of memory with ~1.7 Gi of limits, more than the template allows) |
| Secret `prometheus-api-key` (SOPS) | key `token`: the admin key issued in the toolbox |
| Patches | the host `football.example.invalid` in both Ingresses (`/spec/rules/0/host`) |
| `images` | both images, with the tag Flux image automation picks (`$imagepolicy` setter comments) |

The placeholder host matches nothing, so an overlay without the host patch serves nothing rather
than catching another experiment's traffic. Pods stay in `CreateContainerConfigError` until the
ConfigMap and Secrets exist.

Platform settings the base relies on:

- kube-prometheus-stack: Grafana's data source UID `football-results-prometheus`
  (`grafana.sidecar.datasources.uid`); sidecars for dashboards (with
  `folderAnnotation: grafana_folder`) and alerts searching all namespaces (or `football`); the
  Prometheus `serviceMonitorSelector` must select the `ServiceMonitor` (for example
  `serviceMonitorSelectorNilUsesHelmValues: false`). Prometheus runs in `monitoring` with
  `app.kubernetes.io/name: prometheus`, the CloudNativePG operator in `cnpg-system`, Traefik and
  CoreDNS in `kube-system` (the NetworkPolicy peers). The notification policy sends to a contact
  point named `telegram` (the provisioning Secret from phase 2).
- The base brings its own `default-deny` and `allow-dns` policies; the namespace template may add
  the same rules under other names (policies add up), but not under these names.
- The Flux `GitRepository` must not ignore `observability/`.

### Rules for changes once this runs

- The manifests come from `main` directly, but images arrive a few minutes later through CI and
  Flux. Manifest changes must work with the previous image too (add a setting with a default
  first, use it later), like migrations.
- A failing migration crash-loops `api`. Roll back by reverting the commit; Alembic does not
  downgrade automatically.

## Logs and privacy

`/privacy` says access logs are kept for at most `FOOTBALL_RESULTS_LOG_RETENTION_DAYS` days.
Kubelet rotates container logs by size, not age, so:

- `FOOTBALL_RESULTS_ANONYMIZE_LOG_IPS=true`: logs never hold full addresses.
- A daily systemd timer from Ansible deletes rotated files under `/var/log/pods` older than 14
  days and truncates an active log whose oldest line is older than that. Verify that containerd
  keeps writing after truncation.
- No log shipping. Prometheus and Grafana hold metrics, not IPs. Cloudflare is covered by the
  "CDN or reverse proxy" sentence on `/privacy`.

## Later

- Backups, once the instance holds data worth keeping: CloudNativePG base backups and WAL
  archive to an object store (Barman Cloud plugin; the overlay patches `football-db` and adds
  its egress on 443), a daily copy of the keys volume (restic), credentials in SOPS and the
  password manager, and one restore test into a scratch namespace before relying on them.
- Built-in sign-in for claude.ai and ChatGPT (roadmap item 20g,
  [PRIVATE.md](PRIVATE.md#8-chat-clients-claudeai-chatgpt)): set `FOOTBALL_RESULTS_OAUTH_BUILTIN`
  once the tunnel serves the public https URL. The clients call `/mcp`, `/oauth/*`, and
  `/.well-known/*` from their servers, so no Cloudflare bot challenge may apply to those paths.
- A demo instance in its own namespace and subdomain (`compose.demo.yaml` equivalent,
  ADR 0007).
- Publishing the CLI and MCP Registry entry (item 15, by hand with `scripts/publish-wizard.sh`).
- Renovate for the `homelab` repository's Helm charts; k3s upgrades through the playbook.
- A second node, or Loki for logs, if an experiment needs them.
