# Deployment Runbook

This runbook documents deployment concepts, operator checkpoints, and safe handling rules for the Fruition Forest Garden and The Tecnoagrarian monorepo.

It does not contain secrets. Real server users, server IPs, trusted IP allowlists, private keys, certificate contents, passwords, tokens, and live credential material must stay out of this file. Use placeholders such as `[SERVER_IP]`, `[SSH_USER]`, `[DOMAIN]`, `[SERVICE_NAME]`, `[CONTAINER_NAME]`, `[SESSION_SECRET]`, `[TRUSTED_IPS]`, `[DATABASE_PATH]`, and `[UPLOADS_PATH]`.

No deployment, Docker, SSH, SCP, rsync, backup restore, prune, reset, delete, or destructive command should be run unless the user explicitly approves that specific action.

## 1. Purpose and Safety Boundary

This runbook is for:

- Understanding the deployment model.
- Choosing the right deployment-related files.
- Preparing safe preflight checks.
- Separating local development, local production-like testing, and production deployment.
- Documenting high-risk actions before anyone runs them.

This runbook is not:

- A source of secrets.
- A replacement for explicit operator approval.
- Proof that any production action is safe to run.
- A live deployment procedure with real access details.

Deployment affects live sites. Treat production commands as approval-required even when they appear in historical docs or scripts.

## 2. Deployment Model Overview

Confirmed: the repository is a two-site Node.js/Express blog monorepo using a shared `blog-core` package.

Confirmed production model from safe files:

- Two site services:
  - Fruition Forest Garden.
  - The Tecnoagrarian.
- Shared production image pattern through `docker/Dockerfile.prod.site`.
- Root production Compose file at `docker-compose.prod.yml`.
- Site services use Docker named volumes for runtime data and logs.
- Environment variables are supplied through Compose and an env file path.
- Host nginx is the public ingress, TLS, and canonical-redirect layer. Express
  serves application static files and uploads behind that boundary.
- Backups are intended to cover runtime database and uploads data.

Canonical change workflow:

1. ChatGPT planning.
2. Codex implementation.
3. Risk-appropriate local checks.
4. Isolated Docker verification when required.
5. Git review and commit.
6. GitHub CI.
7. Explicit manual production deployment approval and execution.
8. Live verification.

GitHub is source control plus advisory CI. Pushing to GitHub does not deploy production; deployment remains manual and operator-controlled.

Live production use was verified on 2026-08-24 at `/opt/Sites` with the root `docker-compose.prod.yml` and the standalone `docker-compose` command. Service names must still be taken from the checked-in Compose file and confirmed for each approved deployment.

### Dated 2026 Infrastructure Capacity Checkpoint

This records the completed 2026 host-capacity expansion. It is historical
evidence, not a statement of the current production commit, free disk, health,
or builder state. Discover all live values during each authorized preflight.

- At the checkpoint, production used branch `main` at `/opt/Sites` and was reached
  operationally
  through the established `sites-production` SSH alias. This records the alias
  name only; SSH configuration details remain private.
- Deployment remains manual and operator-controlled through the standalone
  `docker-compose` workflow. GitHub CI remains advisory and does not deploy.
- The host is an Ubuntu 24.04 Linode with 2 GB RAM, 1 CPU, and 50 GB storage,
  expanded from the previous 1 GB RAM, 1 CPU, and 25 GB storage plan.
- The ext4 root filesystem is directly on `/dev/sda`, with no partition or LVM
  layer. Swap remains on `/dev/sdb`.
- The cold provider resize with Auto Resize Disk expanded both the block device
  and filesystem successfully; no manual `resize2fs` action was required.
- Immediately after the resize, the checkpoint recorded approximately 26 GiB
  free, 44% filesystem utilization, and 12% inode use. These figures are not a
  substitute for a live capacity check.
- `mybuilder` was the active Buildx builder at the checkpoint. Builder identity
  must be rediscovered before a build; cache is recomputable and should not be
  pruned routinely merely because it exists.
- The dormant `multiarch` builder and its dedicated state volume were retired
  through normal builder removal after a read-only dependency audit found no
  application, current-image, or rollback-image dependency. No global Docker
  prune was used.

Capacity cleanup created short-term headroom, but the plan expansion is the
durable capacity correction. Repeated cache deletion is not a substitute for
adequate storage.

## 3. Canonical Deployment Files

### `docker-compose.prod.yml`

Purpose:

- Defines production-style services for both sites.
- Builds each service from `docker/Dockerfile.prod.site`.
- Passes site-specific build args.
- Uses `.env` as an env file path.
- Sets production environment variables.
- Defines named data and log volumes.
- Defines service health checks.
- Publishes FFG port `4000` and TTA port `4002` on IPv4 loopback
  (`127.0.0.1`) and IPv6 loopback (`::1`) only so host nginx remains the sole
  public ingress path.

Live production use:

- The root file is the verified production Compose file as of 2026-08-24.
- The standalone `docker-compose` command is installed on the production host.
- Confirm the exact target service from this file before every deployment.

### `docker-compose.local-prod.yml`

Purpose:

- Defines local production-like services.
- Uses the shared production Dockerfile.
- Uses `.env.local` by path only.
- Uses bind mounts for local code/data.
- Uses production-like ports/settings with local-friendly logging/rate limits.

Useful for:

- Testing production-like image/build behavior locally.
- Finding Dockerfile or runtime-path issues before production.

Needs Review:

- Confirm this is the preferred local production-like workflow.

### `docker-compose.yml`

Purpose:

- Defines local development-oriented services.
- Uses site-specific development Dockerfiles.
- Uses bind mounts for shared and site code.
- Maps local development ports.

Needs Review:

- `docker-compose.yml` uses `UPLOAD_PATH`, while source and production Compose use `UPLOADS_PATH`.
- Confirm whether root local Compose or site-level Compose files are canonical for local development.

### `docker/Dockerfile.prod.site`

Purpose:

- Shared parameterized multi-stage production Dockerfile.
- Uses build args `SITE_DIR_NAME` and `SITE_PORT`.
- Installs production workspace dependencies.
- Installs production dependencies with optional native packages enabled so npm selects the matching Sharp package for the build platform.
- Copies `blog-core/src` and selected site `src`.
- Creates runtime directories for data, uploads, logs, backups, and scripts.
- Runs the selected site app as a non-root user.

Runtime note:

- Docker build and runtime stages use the official immutable `node:24.19.0-alpine3.23@sha256:244cc2b53f46f9e876304391d17682b0ddae9ac33491f4857e25e35a36ba7995` multi-architecture image.
- The production-style builder pins npm to `11.19.0`, whose declared Node support includes Node 24. Do not replace the pin with `npm@latest`; reassess the exact npm pin together with future Node runtime migrations.
- Active package engines require Node `>=24.0.0 <25`.
- Local Linux musl ARM64 Mode B, emulated Linux musl AMD64, and the permanent native Linux AMD64 deployment-candidate gate passed. Both production services subsequently passed live Node 24 runtime, native-addon, database, health, rendering, and log verification.

### Native AMD64 Deployment-Candidate Gate

`.github/workflows/native-amd64-validation.yml` is the permanent native Linux AMD64 technical gate for runtime migrations and other deployment candidates that affect native dependencies. It runs only through manual `workflow_dispatch` on an explicit full 40-character application commit SHA. The workflow definition may live at a newer revision while its checkout and revision assertion validate the exact requested candidate.

The gate uses a standard GitHub-hosted Ubuntu x64 runner, read-only repository contents permission, the isolated `sites-local-test` project, and `docker-compose.test.yml`. It performs fresh production-style builds, proves native AMD64 runtime and package selection, exercises better-sqlite3 and Sharp directly, starts both Mode B sites with synthetic fixtures, runs authenticated regressions and targeted Chromium lifecycle coverage, checks database integrity, reviews native failure signatures, and always removes its disposable Compose resources.

The required nginx stage reuses the two immutable candidate images on separate
internal Docker networks with no published ports. It measures the socket peer
observed by each Express app, checks the valid-but-wrong peer failure mode, and
recreates both test apps with their measured peer. Synthetic clients verify the
forwarding contract, TLS session cookies, rate-limit attribution and media
authorization. This measures the disposable Docker path. The actual production
peer and ingress checks remain part of the separately authorized rollout.

The workflow does not use production Compose, production secrets, production data, deployment permissions, or a deployment step. A passing result is technical evidence that the selected commit cleared the native AMD64 deployment-candidate gate. It does not authorize or perform production deployment; owner approval and the normal deployment workflow remain separately required.

For gallery candidate `caf607095dfa665fee61a375f3e1771937f825bd`, the owner
approved the separate `functional-recovery` qualification. Its revised active
gate for both sites requires a complete canonical census and an unchanged
running application with exactly one read-write `blog.db` descriptor. Any other
handle must be a known read-only upload descriptor owned by that process.
Active read-only upload counts no longer gate this qualification. The same
pattern failed the former exact gate in Runs #14 and #30. Those verdicts stand,
and the evidence has not demonstrated a resource leak or continuous writer
exclusion. Full recovery and attribution-only admission remain exact.
Stopped-site zero-handle closure, backup, and restoration gates remain in force.
FFG lifetime observations are deferred. Run #31 passed native functional
qualification. See the [qualification scope and run history](BACKUP_SYSTEM_GUIDE.md#functional-recovery-qualification-for-the-gallery-candidate).
Production still requires a compatible Case A rollback image and separately
authorized verification of live ingress, writer exclusion, a coherent recovery
point, migration readiness, and disk and inode headroom.

### Node 24 Production Migration Closure

Verified on 2026-08-24:

- Final production Git SHA: `c4fdb37e3762e3f4835b155a68e0fd0ca319e6bf`.
- Fruition Forest Garden image: `sha256:f7eb6f613bdecdbed169bed22bdc8110edae0e21027ec915297fc530a547b0d9`.
- The Tecnoagrarian image: `sha256:26303c47ffaac3881f361b582240dd7c98aba53948dc063cbe2f766a51dde883`.
- Both production services run Node `24.19.0` on Linux x64 with ABI `137` and Alpine `3.23.5`.
- The Tecnoagrarian closure audit loaded `better-sqlite3@12.11.1` with SQLite `3.53.2` and Sharp `0.35.3` with libvips `8.18.3`; real in-memory SQLite and Sharp transformation probes passed.
- Both services were healthy with zero restarts. Public health checks passed, and The Tecnoagrarian homepage, single-image detail rendering, multi-image carousel rendering, and sampled image assets returned successful results.
- The Tecnoagrarian database returned `ok` from `PRAGMA integrity_check`, no rows from `PRAGMA foreign_key_check`, `posts.body` remained `TEXT`, and the legacy `posts.content` column remained absent.
- Automated deployment verification passed. The owner subsequently confirmed authenticated create/read/update/delete behavior manually.
- The rollback images listed in Section 10 remained present. No image pruning, backup deletion, schema migration, or production-data repair was part of the rollout.

Two latent application-template defects were discovered during the staged rollout:

- Fruition Forest Garden's single-image detail branch incorrectly treated the normalized image array as a single object. Commit `fc112a478e0e0db349729fa717ff647d37a7d721` corrected the branch and added zero-, one-, and multi-image regression coverage.
- The Tecnoagrarian had the same site-local defect. Commit `c4fdb37e3762e3f4835b155a68e0fd0ca319e6bf` applied the corresponding fix and regression coverage.
- Both were application rendering defects, not Node 24 runtime regressions. Healthy containers, native dependency probes, and database checks could not detect them; the site-by-site canary rollout plus rendered-page and owner verification did.

The validated access chain is high level by design: Codex reaches the local 1Password SSH agent, connects through a non-sensitive SSH host alias with agent forwarding, and uses the forwarded GitHub identity for read-only repository authorization before an explicitly approved deployment. Real host addresses, usernames, key paths, fingerprints, passphrases, tokens, and SSH configuration contents must not be recorded here.

Deferred security, dependency, OS-maintenance, backup/restore, and cleanup work remains in its existing workstreams. None is part of the completed Node 24 migration.

### `nginx/`

Purpose:

- `nginx/README.md` documents the durable host-nginx boundary.
- `nginx/templates/canonical-host-redirects.example.conf` is a sanitized
  canonical-host redirect example only.
- No tracked nginx file is automatically installed as active production
  configuration.

Safety:

- Active production nginx is host-managed as a systemd service. Inspect its live
  configuration read-only before proposing recovery changes.
- Do not copy live certificate paths, private host details, certificate files,
  or private keys into tracked source. Use placeholders in documentation.

### `.dockerignore`

Purpose:

- Excludes runtime and development-only files from Docker build context.

Confirmed exclusions include:

- Backups.
- Database files.
- Logs.
- SQLite files.
- `node_modules`.
- Git metadata.
- most documentation.
- tests and generated test output.
- env files.
- uploads.
- Docker/Compose files.
- IDE files.

Needs Review:

- Confirm whether site-level `.dockerignore` files differ from root `.dockerignore`.

### `.github/workflows/ci-cd.yml`

Purpose:

- Defines CI checks for push and pull request to `main`.
- Installs dependencies.
- Attempts lint/unit/E2E/audit steps.
- Verifies production Compose YAML syntax.
- Contains a placeholder manual-deploy step rather than active production deployment.

CI caution:

- Some test/audit steps tolerate failure or missing scripts.
- Do not treat CI passing as deployment approval.

### Relevant Scripts

- `scripts/backup.sh` - creates one verified database/uploads set in an explicit temporary staging directory; implementation commit `88bc59e` adds a bounded SQLite busy timeout and lock-only retry while preserving final-failure evidence. It does not retain or delete backup history.
- `scripts/backup-host.sh` - host-side orchestration for both containers or one explicitly selected site, exact-set transfer and verification, temporary staging cleanup after successful copy, persistent per-site failure markers, and scheduled-set-only retention as implemented by `88bc59e`.
- `scripts/setup-backups.sh` - legacy backup setup helper that involves SSH/SCP/cron concepts. It is not part of the new-flow rollout and must not be rerun without separate review and approval.
- `scripts/sync-local-prod.sh` - local production-like Docker sync helper. Approval required before execution because it stops/builds/starts containers.
- `scripts/cleanup-disk-space.sh` - server disk cleanup helper. High risk; approval required before execution.
- `scripts/cleanup-analytics-container.js` - analytics retention cleanup script that modifies database rows. High risk; approval required before execution.
- `start-all-sites.sh` - local Docker start helper. Approval required before execution.
- `stop-all-sites.sh` - local Docker stop helper. Approval required before execution.
- `restart-all-sites.sh` - local Docker restart helper. Approval required before execution.

## 4. Local Development Workflow

Confirmed local development concepts:

- Root `package.json` has npm scripts for starting or developing each site and both sites together.
- `docker-compose.yml` defines two development-oriented services.
- Local development Compose uses bind mounts for `blog-core/` and the site package directories.
- Runtime data is mounted into local folders and/or local Docker volumes depending on the service configuration.

Local development service shape:

- Fruition Forest Garden local service maps to a local port.
- The Tecnoagrarian local service maps to a local port.
- Each service mounts shared code and site code.
- Each service has local data/upload/log behavior.

Example only / do not run without approval:

```bash
# Local service start, stop, restart, and Docker Compose commands are approval-required.
docker compose -f docker-compose.yml up --build -d [SERVICE_NAME]
docker compose -f docker-compose.yml down
```

Needs Review:

- `UPLOAD_PATH` vs `UPLOADS_PATH`.
- Fruition Forest Garden local port differences across scripts, source defaults, and Compose.
- Whether root local Compose or site-level Compose files should be the default operator path.

## 5. Local Production-Like Workflow

Confirmed from `docker-compose.local-prod.yml`:

- Uses `docker/Dockerfile.prod.site`.
- Uses build args for each site.
- Uses `.env.local` by path only.
- Uses production-like ports.
- Uses bind mounts for local code and runtime data.
- Uses local-friendly log level and higher local rate-limit settings.
- Defines health checks.

How it differs from ordinary local development:

- It uses the shared production Dockerfile rather than site development Dockerfiles.
- It more closely matches production ports and runtime layout.
- It still uses local bind mounts and local env file path.

How it differs from real production:

- It uses `.env.local`, not `.env`.
- It uses bind mounts rather than production named data volumes for code/data.
- It is local-only and should not be treated as proof production is safe.

Useful for:

- Testing Docker build behavior.
- Testing production-like environment variables.
- Finding path, volume, and image-processing issues before deployment.

Example only / do not run without approval:

```bash
docker compose -f docker-compose.local-prod.yml up --build -d
docker compose -f docker-compose.local-prod.yml logs -f [SERVICE_NAME]
docker compose -f docker-compose.local-prod.yml down
```

### Verification Classes

Choose the smallest verification class proportionate to the change:

- **Git checks only:** documentation, non-rendered planning files, and similarly low-risk changes. Use status, focused diffs, and whitespace checks.
- **Lightweight local verification:** literal content or template copy, narrow static assets, and minor CSS or public-JavaScript changes that do not materially alter runtime behavior. Use focused lint, syntax, render, or browser checks as appropriate.
- **Isolated Docker verification:** application/runtime code, shared `blog-core`, routes, structural templates/layout, authentication or middleware, CSP/security headers, analytics, dependencies, Docker/build behavior, uploads/static serving, and significant frontend/layout changes.

### Isolated Local Test Harness

The isolated harness has two modes:

- `docker-compose.test.yml` is **Mode B**, the final local production-like gate. It builds both applications from `docker/Dockerfile.prod.site`, uses `NODE_ENV=production`, and contains no application source-code bind mounts.
- `docker-compose.test.dev.yml` is **Mode A**, the fast iteration override. Use it together with the base file. It sets `NODE_ENV=test` and mounts only `blog-core/src` plus the selected site `src` read-only. Relevant shared or application JavaScript changes may require a controlled container restart; no watch tooling is included.

Local endpoints are limited to:

- Fruition Forest Garden: `http://127.0.0.1:4000`
- The Tecnoagrarian: `http://127.0.0.1:4002`

Both modes retain dedicated Compose-managed `ffg_test_*` and `tta_test_*` data/log volumes. They must never use existing local or production databases, uploads, logs, backups, or other runtime data. The one-shot fixture services wait for each application health check, then apply `tests/fixtures/local-test-seed.sql` to that site's fresh test database. The fixture is synthetic and idempotent; successful completion is required before route/search verification.

Docker commands remain approval-required. After approval, use the base file alone for Mode B or layer the development override for Mode A:

```bash
# Mode B: final local production-like gate
docker compose -f docker-compose.test.yml up --build -d

# Mode A: fast iteration override
docker compose -f docker-compose.test.yml -f docker-compose.test.dev.yml up --build -d
```

Before route or search checks, use the same Compose file set with `ps --all`: both application services must report healthy and both one-shot fixture services must have exited successfully with status `0`.

The first isolated harness does not cover:

- nginx;
- TLS;
- HTTP-to-HTTPS redirects;
- non-www-to-www redirects;
- secure-cookie behavior over HTTPS;
- production proxy/client-IP behavior;
- edge caching.

These remain live post-deployment checks unless a separate edge-testing profile is intentionally created later.

### Permanent Downloadable Assets

Permanent site-specific public assets should normally live under the appropriate site public tree:

- `fruitionforestgarden/src/public`
- `thetecnoagrarian/src/public`

The existing `express.static()` setup serves these directories at the site URL root. For example, `src/public/downloads/example.pdf` maps to `/downloads/example.pdf` for that site. The production Docker build copies these public trees into the image, so committing or pushing an asset does not make it live by itself: Mode B can prove that the candidate production-like image contains and serves it, but production must still be rebuilt/recreated and verified live.

`/uploads` remains the writable runtime-upload path. It is appropriate for runtime uploads, but it is not the preferred location for permanent downloadable assets that should be reproducible after a fresh build from repository state.

Fruition Forest Garden's seasonal hero is an intentional runtime-state
exception to the permanent-asset rule. The deployed implementation stores its
manifest, retained current source, and display/social
derivatives beneath `/app/data/uploads/hero` through the existing configured
uploads path and data volume. A rebuild or service recreation must preserve the
volume and must not remove or replace `.current.json`. Reset is an explicit
admin action. Express serves the public derivatives while blocking the retained
`.source` path. The normal uploads archive includes the manifest and selected
generation. Repository `HeroCamp.webp` and `HeroCamp-og.webp` remain immutable
defaults.

Rollback compatibility limitation: an older FFG application image that
predates the persistent resolver will ignore the stored manifest and display
its repository hero even though the uploads volume still retains seasonal
state. Re-deploying compatible code can make that retained selection active
again. The first compatible production image is the preferred behavioral
rollback floor. If an
operator intends a permanent default, use the compatible admin reset before
rollback; do not delete volume content as a substitute.

#### Managed hero v2 boundary (November 19, 2026 local implementation)

This records a local development change, not a production rollout. Compatible
code reads v1 hero manifests without rewriting them. A new managed publication
or reset atomically upgrades the canonical `hero/.current.json` to v2, preserving
the observed legacy selection and all subsequent grants/receipts. The v2 reset
keeps the manifest and records a null selection. Fresh authority initialization is
allowed only without managed residue; never reconstruct grants from directories
or bootstrap over missing/corrupt authority.

Run one FFG writer process per uploads root. If publication or reset returns
recovery required, use authenticated receipt lookup after authority reads and
directory sync become available. An identical retry can confirm the existing
receipt without rewriting it or selecting an older hero.

Before any separately authorized rollout, verify a coherent database/uploads
backup and restore, including hidden `.media/hero` candidates, retained sources
and canonical authority. Check actual ingress for static bypasses read-only;
inventory legacy plain-UUID content separately without inferring publication.
Verify file/directory sync behavior on the target Linux/container filesystem.
Local child-process interruption tests do not prove power-loss durability.

Capacity/admission review must account for retained failures, published history,
receipts and operations allocated by editor visits. No automatic cleanup, quota
or history truncation is introduced. Confirm bounded diagnostics are captured
durably with an explicit retention policy; stdout alone is insufficient.

The application access log records normalized client address, fixed route
family and method, status, size, and latency. It omits request targets and
referrers. New analytics records count successful public pages, use only
HTTP(S) referrer origins without userinfo, and key visitors by a session
digest. Existing logs and analytics rows are not rewritten here.
The nginx example logs client address, status, bytes, and latency and
disables per-request error output on its virtual hosts because nginx error
messages can embed the raw request line. Before rollout, the owner must
verify effective formats on all active ingress virtual hosts and locations,
including any inherited or parallel sinks, and verify that the application's
sanitized diagnostics are retained with explicit size or time limits. The
repository example does not configure live nginx or runtime log rotation.

Once v2 is accepted, require a v2-capable FFG rollback image. Older readers reject
the v2 shape and older writers/reset behavior can lose authority history. An
older-image-only rollback is therefore unsafe without a separately reviewed
coherent recovery pair. Restore preserves exact content hashes, not original
inode numbers. Repair missing/corrupt published bytes from the original accepted
bytes; do not silently regenerate, substitute or unpublish them. Preserve legacy
URLs until a separate authorized cutover. No production action is implied here.

Use this normal verification sequence for a permanent downloadable asset:

1. Place it under the appropriate site `src/public` tree.
2. Verify it locally as appropriate.
3. Use Mode B as the definitive local production-like check.
4. Confirm the expected URL returns HTTP `200`.
5. Confirm the expected MIME type.
6. Confirm byte integrity or a checksum when the file is important or duplicated across sites.
7. Commit and push the verified asset.
8. Manually deploy and rebuild/recreate the production service with explicit approval.
9. Verify the live URL and response headers.

For PDFs, normal in-browser display is acceptable when a forced `Content-Disposition: attachment` response is not required.

Shared `blog-core` participates in static-serving behavior but does not currently provide a shared public-assets directory. Using one repository copy across sites would require an intentional architecture change and should not be introduced casually for a one-off asset.

Deployment boundary: local Mode B validation proves the candidate image behaves correctly; live verification proves the currently deployed production image contains the asset. Mode B success is not evidence that production has already been updated.

## 6. Production Workflow

### Deployment decision matrix

Confirm the actual execution path and affected site before using this matrix;
it selects the normal technical action but never grants deployment approval.

| Change type | Typical production action | Image rebuild | Container recreation | Migration |
|---|---|---:|---:|---:|
| Host-executed tracked script, including the scheduled host backup path | Fast-forward the checkout and verify the scheduler invokes the tracked path | No | No | No |
| Image-baked source, template, CSS, JavaScript, or permanent public asset | Fast-forward, build the affected site image, then recreate that service with the new image | Yes | Yes | No, unless separately required |
| Compose-only runtime binding or configuration wiring | Fast-forward, validate rendered Compose, then recreate only the affected service with its existing image | No | Yes | No |
| Migration or runtime-data change | Take the required recovery checkpoint, inspect/plan, then explicitly apply the approved migration or data operation before incompatible code starts | Only if accompanying code requires it | Only if accompanying runtime/code requires it | Yes, when the approved change includes one |

Database/data work is a separate gate. A source fast-forward, image build, or
container recreation must never be treated as implicit migration authorization.

Confirmed from `docker-compose.prod.yml`:

- Two services are defined.
- Each service builds from `docker/Dockerfile.prod.site`.
- Each service passes:
  - `SITE_DIR_NAME`
  - `SITE_PORT`
- Each service uses `.env` by path only.
- Each service sets production-mode environment variables.
- Each service mounts a named data volume and named logs volume.
- Each service has a health check.
- Each service is attached to a production Docker network.

Confirmed runtime paths inside containers:

- Database path is represented by `[DATABASE_PATH]`.
- Uploads path is represented by `[UPLOADS_PATH]`.
- Logs live under a container log path mounted to a Docker volume.
- Container backup paths are temporary staging only. Retained managed backup
  sets live under the host backup root described below.

nginx relationship:

- Host nginx is the sole public ingress, TLS, and canonical-redirect boundary
  and proxies application traffic through `localhost:4000` for FFG and
  `localhost:4002` for TTA.
- Docker publishes those application ports on IPv4 and IPv6 loopback only;
  direct public access to ports `4000` and `4002` is intentionally prohibited.
- Requests for application static files and uploads pass through Express. There
  is no active production nginx `/uploads` alias; this mediation preserves the
  application-level denial of retained hero `.source` content.
- Live nginx configuration, TLS certificate paths, and private host details are
  host-managed and remain outside tracked source. Certificate files/private
  keys must not be inspected.

Approval-required production deployment example:

```bash
# Approval required. Placeholder-only examples using the live-verified command shape.
ssh [SSH_USER]@[SERVER_IP] "cd /opt/Sites && docker-compose -f docker-compose.prod.yml build [SERVICE_NAME]"
ssh [SSH_USER]@[SERVER_IP] "cd /opt/Sites && docker-compose -f docker-compose.prod.yml up -d --no-deps --force-recreate --no-build [SERVICE_NAME]"
```

Do not run this command unless the user explicitly approves the exact deployment action.

Live-verified operator facts:

- Production checkout: `/opt/Sites`.
- Production access alias: `sites-production` (alias name only; configuration is
  intentionally not documented here).
- Production Compose file: root `docker-compose.prod.yml`.
- Production Compose implementation: standalone `docker-compose`.
- Build and recreation remain separate, site-specific, approval-required steps.

Loopback-only ingress rollout:

- The Compose-only binding change requires recreation of each application
  container but no image rebuild and no nginx reload.
- Roll out TTA first and verify it before separately recreating FFG, preserving
  the other site's container throughout each step.
- After each recreation, require both `127.0.0.1` and `::1` localhost requests
  to succeed and confirm that neither `0.0.0.0` nor the IPv6 wildcard address
  is listening on the application port.
- Also confirm the public HTTPS path remains healthy and direct public access
  to the application port is unavailable over every published address family.
- Roll back an affected service by restoring its prior broad Compose port
  binding, validating the rendered Compose configuration, and recreating only
  that service with its existing image. No image or database rollback is part
  of this binding-only reversal.
- This model keeps nginx on its existing host-local upstreams; it does not
  redesign nginx to use Docker service names or remove host port publication.

`nginx/README.md` is the tracked architecture reference. The sanitized template
under `nginx/templates/` is example-only and is not installed automatically.

## 7. Backup and Restore Concepts

Current production backup architecture and dated rollout record:

Dated backup-hardening rollout record:

- Implementation commit: `88bc59e472b44147c6c4e05c929fe7a5a2573970`.
- Production status at the 2026-11-03 preflight:
  `5ddd651a56e7da508ee4c90bc38c9a1c41ccca69`.
- Deployment status at that preflight: implementation was committed and pushed,
  while production rollout still required separate authorization. The preflight
  determined that rollout would require neither an application image rebuild nor
  a container restart.
- The hardening was subsequently deployed. The bounded retry, failure-marker,
  evidence-preservation, site-isolated continuation, and exact scheduled-set
  retention behavior below is the current production model.

- Runtime databases and uploads are the main backup targets.
- Source code is expected to live in Git and is not part of backup output.
- The host scheduler takes one atomic lock under the host backup root, streams the tracked container backup script into each container, and reserves one fixed temporary staging directory per container.
- The container script creates exactly `blog.db` and `uploads.tar.gz`, uses SQLite's backup operation, verifies database integrity, and verifies the upload archive.
- At the 2026-11-03 preflight, production revision `5ddd651` invoked SQLite with
  zero busy timeout and no retry. Implementation commit `88bc59e` adds a
  30-second busy timeout, at most three attempts, two seconds of backoff, and
  retries only busy/locked errors. Validation caps those settings at 30 seconds
  and two seconds respectively, making the lock-wait/retry budget at most 94
  seconds. Non-lock SQLite failures stop immediately.
- Because `uploads.tar.gz` recursively archives the configured uploads tree, it
  includes FFG seasonal hero `.current.json`, the selected generation, its
  retained `.source`, and both WebP derivatives without changing the backup
  format.
- The host script copies only those two artifacts into a host staging directory, verifies nonzero output, archive readability, and matching container/host checksums, then atomically promotes one `backup-set-<RUN_ID>` directory.
- Only after host promotion succeeds does the host script delete the two temporary container artifacts and remove the empty staging directory.
- Copy, checksum, archive, or cleanup failure returns nonzero, preserves staging for review, skips retention, and prevents another set from accumulating at the same container path.
- Implementation commit `88bc59e` also preserves the final SQLite error file,
  writes `<BACKUP_ROOT>/<SITE>/BACKUP_FAILURE`, emits a structured marker log,
  and clears that site's marker only after a later verified site backup. A
  global-lock or other pre-site failure has no active site for a per-site marker
  and is reported only through its nonzero exit and log.
- A failure for one configured site does not prevent the host script from
  attempting the other configured site. The overall run returns nonzero and
  skips retention if either site fails.
- At the 2026-11-03 preflight, production retention at revision `5ddd651`
  broadly matched `backup-set-*` and could therefore select named recovery
  anchors. Manual runs during that recorded pre-rollout period required a
  candidate inventory and one-run retention safeguard when preservation was
  required.
- Implementation commit `88bc59e` narrows retention to the exact scheduled shape
  `backup-set-YYYY-MM-DD_HH-MM-SS` and validates that its date and time are
  possible. Named migration, authorship, publication, recovery, suffixed, and
  arbitrary operation sets are excluded. Age still uses the managed directory
  modification time in complete 24-hour periods;
  `find -mtime +28` selects an eligible scheduled set only after its completed
  age bucket exceeds 28. Existing legacy backups remain excluded.
- A dedicated `/app/backups` volume is not part of the target. It would move bytes out of the writable layer but preserve same-host duplication, whole-tree copying, and split retention ownership.
- Managed sets are retained under `/opt/Sites/backups`; legacy backup material
  remains preserved and outside automated cleanup.
- No implemented off-host or secondary-copy job is established by current
  repository evidence. Host-managed sets survive application-container
  recreation but remain on the production host.
- Linode provider backups are enabled, and a successful provider backup was
  confirmed before the storage expansion. Provider backups provide a separate
  host-level recovery layer; they do not replace application-aware backup sets
  or an off-host copy, and their cross-host recovery path remains separately
  unproven.

Fail-closed operator recovery:

1. Stop or pause any scheduled invocation and confirm no backup-host process is still active.
2. Inspect the per-site `BACKUP_FAILURE` marker when present, the host lock at `/opt/Sites/backups/.backup-run.lock`, any per-site `.staging-backup-set-<RUN_ID>` directory, and the fixed container staging directory without deleting them.
3. Record exact metadata and classify every staged artifact before cleanup. An ordinary script failure releases the host lock but intentionally leaves staging to block the next run.
4. If an abrupt kill left only a stale, empty host lock, remove that exact lock with `rmdir /opt/Sites/backups/.backup-run.lock` only after confirming no run is active. Do not use a recursive removal command for the lock.
5. Treat removal of container or host staging artifacts as a separate backup-deletion decision. Remove only exact reviewed blockers; never use a broad backup-root glob.
6. Prefer the existing `BACKUP_SITES=<SITE>:<CONTAINER>` mode for a scoped recovery when the other site does not need another backup. Use the normal lock, helper, transfer, verification, promotion, and cleanup flow.
7. The deployed matcher selects only exact timestamp-named scheduled sets and
   excludes named/manual/recovery anchors. Inventory every candidate before any
   separately authorized retention or cleanup action.
8. Verify the new set, database, archive, checksums, absent staging/lock, marker lifecycle, unchanged scheduler/scripts, and unaffected other site before declaring continuity restored.
9. If bounded retries are exhausted, preserve the new evidence and stop. Do not automatically stop the application or repeatedly erase failure evidence.

TTA continuity recovery checkpoint: a transient SQLite lock under the deployed
zero-timeout helper on 2026-10-25 preserved a zero-byte staged database; that
fixed staging path blocked the 2026-11-01 run. On 2026-11-03, a separately
authorized TTA-only recovery recorded the evidence, removed only the reviewed
diagnostic blockers, used a one-run retention safeguard, and produced the fully
verified `backup-set-2026-11-03_11-36-tta-recovery` set. It confirmed absent
staging/lock, unchanged cron, zero TTA restarts, and unchanged FFG identity and
backup inventory. Continuity was restored. At the later 2026-11-03 production
preflight, the timeout/retry, marker, and retention-matcher implementation had
been committed and pushed as `88bc59e`, while production remained at `5ddd651`
pending a separately authorized rollout. That is a dated preflight record, not
a claim that rollout was still pending later. The hardening was subsequently
deployed and is the current model described above.

Verification boundary:

1. Preserve all existing managed and legacy backup artifacts.
2. The 2026-09-20 read-only census confirmed the Sunday 02:00 UTC schedule,
   complete managed sets for both sites from that run, and a completion log
   showing verification and retention success. Treat that as point-in-time
   evidence and reverify it before future recovery work.
3. For any separately approved validation, require complete sets for both sites,
   matching transfer checksums, absent temporary staging or lock anomalies,
   unchanged application health/restart counts, and no writable-layer growth.
4. Treat deletion of legacy material, managed sets, or staging artifacts as a
   separate destructive action requiring explicit approval and reconciliation.
5. Keep off-host replication and future restore-test cadence as separate work.

Off-host application backup remains recommended. Its absence is not an
independent Migration Gate B blocker only when the migration window has a fresh
verified quiesced host-managed recovery set, compatible application-restore
evidence has been reverified for that window, the provider backup is verified
acceptably current and available, and the owner explicitly accepts
correlated-host loss risk. If any condition is missing, abort the migration
window.

Rollback concept:

- If the new flow fails before host promotion, keep the staged artifacts and host staging directory for diagnosis; do not run retention or delete prior backups.
- Suspend the scheduled job before reverting scripts so the old accumulating flow is not silently re-enabled.
- Restore the previously known script revision only as an operator-approved temporary fallback, then reverify backup output, container growth, and application health.
- Never delete a successfully promoted new-layout set merely because the script rollout is rolled back.

Runtime state that must not be committed:

- SQLite database files.
- Upload folders.
- Logs.
- Backup directories.
- Generated archive files.

High-risk restore boundary:

- Database restore is high-risk.
- Upload restore is high-risk.
- Volume manipulation is high-risk.
- Container restart after restore is high-risk.
- Backup deletion/retention cleanup is high-risk.

Do not execute restore, prune, delete, or cleanup commands without explicit approval.

Application-aware recovery gate:

- `Documents/BACKUP_SYSTEM_GUIDE.md` is the canonical authority for the detailed
  disposable restore procedure and dated recovery evidence; do not duplicate
  its operational sequence here.
- Never restore directly over production data without separate explicit
  authorization for the exact target, overwrite scope, and rollback plan.
- Verify source backup hashes and establish compatible immutable-image evidence
  before copying restored state.
- Restore into fresh isolated volumes first, without production volumes,
  environment, network membership, or host ports, and verify database, content,
  media, and site-specific behavior before considering any cutover.
- Treat rehearsal and live recovery as different authorization classes. A
  successful disposable rehearsal proves reconstruction compatibility; it does
  not authorize production cutover.
- The dated November 6, 2026 rehearsal passed for both TTA and FFG while leaving
  production unchanged. Off-host, cross-host, authenticated-administrator, and
  live-cutover recovery remain open.

Approval-required backup example:

```bash
# Approval required. Placeholder-only example.
ssh [SSH_USER]@[SERVER_IP] "[REPOSITORY_ROOT]/scripts/backup-host.sh"
```

Approval-required restore concept:

```text
Restore requires selecting one complete host-managed backup set, verifying it before use,
stopping or isolating affected services if needed, copying database/upload data into the
runtime volume, fixing ownership/permissions if needed, restarting affected services, and
verifying application behavior.
```

The restore source of record is the verified host-managed set, not retained
`/app/backups` contents inside a container. A live production restore/cutover
procedure and off-host copy remain separate approval-required workstreams.

Database integrity, archive readability, and transfer checksum verification alone
are not a restore test. The September 18 and November 6, 2026 isolated
application restores passed for both sites; off-host replication and a
production-volume restore remain separate work.

Do not treat the disposable rehearsal procedure as authorization for a live
restore or cutover. Live recovery requires its own explicit planning and
execution approval.

## 8. Deployment Preflight Checklist

Before any deployment, confirm:

- [ ] `git status` reviewed.
- [ ] Diffs reviewed, including documentation and config changes.
- [ ] Sensitive files are not staged or included.
- [ ] Current branch confirmed.
- [ ] Target site/service confirmed.
- [ ] Exact Compose file confirmed.
- [ ] Exact Dockerfile confirmed.
- [ ] Required env files exist by path, without opening them.
- [ ] `[SESSION_SECRET]`, `[DATABASE_PATH]`, and `[UPLOADS_PATH]` are expected to be supplied by env/config.
- [ ] For the proxy-trust candidate, each production app has `TRUSTED_INGRESS_PEERS` set to its verified immediate nginx peer addresses.
- [ ] If elevated rate-limit exemptions are intended, `[TRUSTED_IPS]` is supplied explicitly and its complete list compiles. Missing/empty/whitespace-only configuration uses ordinary limits; any compilation failure disables all exemptions.
- [ ] Backup status confirmed without opening backup contents.
- [ ] Rollback concept agreed.
- [ ] CI status reviewed, with attention to tolerant failures.
- [ ] User explicitly approved the deployment command before it is run.

The November 18, 2026 local trusted-rate correction removes the source fallback;
it does not change actual environment files or authorize deployment. The list is
compiled once at app initialization. `TRUSTED_IPS` is optional. An invalid list
emits one bounded diagnostic and disables all exemptions. Earlier Git copies
of the removed defaults remain subject to restricted-content review.

Legacy opaque and regex-bearing entries remain accepted for compatibility.
Compilation is neither semantic address validation nor regex complexity safety.
Strict validation needs a separate compatibility assessment.

### Client-IP trust configuration and rollout

`TRUSTED_INGRESS_PEERS` is a comma-separated list of exact, bare IPv4 or IPv6
addresses for the immediate nginx peers Express actually sees. Whitespace
around entries is allowed. CIDRs, hostnames, brackets, ports and IPv6 scope
identifiers are rejected. IPv4-mapped IPv6 and equivalent IPv6 spellings
normalize to the same address. An empty value disables forwarding trust in
development and test. Production requires a nonempty list. Any invalid entry
rejects startup with `ERR_TRUSTED_INGRESS_PEERS` before uploads and SQLite are
initialized. The diagnostic omits the configured addresses.

The app accepts one valid forwarded client address from a configured immediate
peer only. Missing, malformed or multiple values use the transport address
without granting an exemption for that proxy peer. Rate limiting and exact
IP exemptions use the same normalized address, with existing ordinary and
elevated limits and per-address IPv6 buckets. Review legacy wildcard rules
against canonical address spellings. The authenticated FFG gallery quotas
still use user ID. The app no longer exposes `/debug-ip`.

1. **Identify the peers.** Measure the immediate socket peer for each site and
   each IPv4/IPv6 path nginx uses, including any Docker translation. Confirm
   that untrusted bridge peers cannot present that same transport identity.
   Use exact observed addresses in operator-managed configuration. A private
   range or Docker subnet is too broad. Stop if a CDN, load balancer or other
   hop changes the observed identity contract.
2. **Prepare both sides.** Stage the application setting and validate the
   host-managed nginx configuration. Follow the sanitized template. Replace
   XFF with `$remote_addr`, set `X-Forwarded-Proto` and `X-Forwarded-Host` from
   nginx, and strip `Forwarded` and `X-Real-IP`. Apply this to canonical FFG,
   the additional FFG virtual host and canonical TTA. Preserve canonical
   redirects and keep uploads behind Express.
3. **Rehearse in isolation.** Use disposable nginx and both candidate services.
   Verify the effective peer and resolved IP, client bucket continuity, an
   untrusted bridge peer, HTTPS session cookies, CSRF, and access to accepted
   public media while private paths remain denied. The direct-host Mode B
   harness uses its discovered test bridge gateway for existing HTTPS-header
   fixtures. Set `MODE_B_TRUSTED_INGRESS_PEERS` to measured exact test peers if
   the engine maps host traffic differently or the harness is behind test nginx.
4. **Transition only after authorization.** Preserve the previous nginx config,
   peer settings and immutable image anchors. Activate and verify header
   replacement on all three routes first, then roll out the app and its peer
   settings site by site. Verify canonical redirects, both application health
   checks, HTTPS sessions, rate-limit attribution, ingress media routing,
   and bridge-peer isolation. Keep replacement active during an app rollback.
   If nginx cannot maintain the sanitized forwarding contract, restrict the
   affected ingress before restoring old settings. Reopen public access only
   after the forwarding values are under nginx control.

## 9. Safe Command Categories

### Safe Inspection Commands

These are usually safe when scoped to non-sensitive files:

- Read approved documentation.
- Read package manifests.
- Read Compose/Docker/nginx config.
- Read CI config.
- List file paths.
- Search for variable names.
- Inspect `.dockerignore`.

Still avoid `.env*`, `Documents/SECRETS.md`, databases, uploads, backups, keys, certificates, and credential exports.

### Caution Commands

Require judgment and may need approval depending on context:

- `git status`
- `git diff --stat`
- targeted `git diff` of non-sensitive files
- local lint/test commands
- local process inspection
- generated-output cleanup planning without deletion

### Approval-Required Commands

Do not run without explicit user approval:

- Docker Compose build/start/stop/restart commands.
- SSH/SCP/rsync commands.
- Production deploy commands.
- Backup commands.
- Cron setup commands.
- Analytics cleanup commands.
- Docker image/cache cleanup commands.
- Any command that changes runtime state.

Placeholder-only examples:

```bash
# Approval required.
ssh [SSH_USER]@[SERVER_IP] "cd [DEPLOY_PATH] && docker compose -f docker-compose.prod.yml ps"

# Approval required.
docker compose -f docker-compose.local-prod.yml up --build -d
```

### Never Run Without Explicit Approval

- `git reset`
- `git add`
- `git commit`
- `rm` / deletion commands
- Docker prune commands
- Docker volume deletion/manipulation
- database restore or migration commands
- backup restore commands
- production restart commands
- commands that reveal secret values

### Shared SQLite Migration Foundation

The explicit shared runner lives in `blog-core/src/database/migrations.js` and its
command-line entry point is `blog-core/src/database/migrate-cli.js`. The current
`0000_existing_schema` migration is a frozen recognition baseline, not a replay
of a historical migration. `schema.sql` represents the current empty-database
schema, and fresh initialization records the canonical baseline plus every
current migration transactionally.
`schema-recognition.js` recognizes three supported starting states: canonical
`0000`, verified TTA legacy with `categories.description`, and verified FFG
legacy with `users.role` physically last. It compares SQLite column metadata,
uniqueness/indexes, foreign keys, and normalized trigger SQL. It ignores SQL
formatting and comments while rejecting unknown shared objects and material
constraint or trigger changes. Known site analytics tables and their own objects
remain outside the shared-schema comparison.

Each database's `schema_migrations` ledger keeps ordered migration IDs and
SHA-256 checksums. A separate single-row `schema_baseline` table records the
recognized starting variant when `apply` is explicitly run. Recording `0000_existing_schema`
for a legacy variant marks its place in the migration sequence; it does not
assert that the historical database was literally created from the frozen file.
Variant labels identify a supported schema class, not a complete creation history.
Insert, update, and delete guards prevent later replacement of the recorded
variant; inspection rejects missing or altered guards.
An existing canonical ledger from the original foundation is readable without
metadata and gains that record only on explicit `apply`. Ordinary startup,
`inspect`, and `plan` do not create migration records or apply migrations.

Migration IDs are ordered, four-digit-prefixed SQL filenames. A migration may
contain multiple statements; the runner owns one immediate transaction around
the pending batch and rejects transaction-control SQL inside migration files.
`0001_public_author_publication_model` is the first additive migration after
the baseline. It and the shared editorial workflow are deployed on both
production sites at commit `6141050fbec7eeb7b79466517d03ef2d127e970f`.
Future SQL files must be appended in order; never edit a previously applied
migration.

Read-only inspection/planning command shapes, for a separately authorized
database file:

```text
node blog-core/src/database/migrate-cli.js inspect --database [DATABASE_PATH]
node blog-core/src/database/migrate-cli.js plan --database [DATABASE_PATH]
```

Explicit mutation command shape, requiring separate site-specific approval,
backup/restore readiness, stopped writers, and a verified rollback plan:

```text
node blog-core/src/database/migrate-cli.js apply --database [DATABASE_PATH]
```

The runner opens inspection connections read-only and requires the database
file to exist. Application startup enables SQLite foreign-key enforcement,
inspects supported existing schemas, and fails on unsupported drift without
applying pending migrations. Unknown shared-schema
drift, an invalid ledger or variant record, a changed checksum, and foreign-key
violations fail closed. An apply rechecks under a SQLite immediate transaction
before recording the baseline or running pending migrations. A failure rolls
back the whole batch; a repeat run after variant metadata is recorded leaves
schema unchanged. Inspection, test results, and source documentation do not
authorize a production migration.

Migration operations checkpoint (2026-09-20): Migration Gate B operational
prerequisites were established before the later separately authorized TTA and
FFG `0001` rollouts. Both production images passed isolated restores, and
the stopped-site recovery-point path passed against disposable data for both
sites. The existing `backup-host.sh`/`backup.sh` contract worked through a
controlled helper with the stopped source volume mounted read-only, separate
writable staging, no network, and no ports. It produced the normal run-identity
directory, two-file artifact contract, verification, atomic promotion, staging
cleanup, lock release, and retention behavior. Restoring those outputs into a
second location produced healthy applications and successful representative
page/media checks. No backup code change was required.

The privileged read-only production census found one open handle per live
`blog.db`, each held read-write by its own Node application process with Linux
flags `02500002`. A controlled read-only SQLite probe used `02500000`, confirming
that the inode-based `/proc` check distinguishes access mode. Both live databases
used SQLite `delete` journal mode and had no WAL, SHM, or rollback-journal sidecar.
Only the matching application container mounted each site data volume. Both use
`unless-stopped`; no auto-update or scheduler container was present. The only
site-relevant schedule found was the non-root Sunday `0 2 * * 0`
`backup-host.sh` job in UTC. Root crontab was absent; system cron directories,
project-specific systemd units/timers, standard queued-at locations, and
anacron contained no other site-relevant job. No active backup, analytics
cleanup, reset/setup, or migration process was found; the backup lock and host
staging directories were absent.

For a future separately approved one-site migration, require this exact order:

1. Work outside the Sunday 02:00 UTC backup window with enough margin to finish
   before it. Confirm no backup process, host lock, host/container staging, or
   maintenance/manual database command is active. Recheck root, deploy, system
   cron, timers, and running containers if production configuration has changed.
2. Record target container/image/health/restart state, read-only migration
   inspection, schema classification, integrity and foreign-key results, and the
   current rollback image. Do not let inspection overlap the final zero-handle
   check.
3. Stop only the target application. Expect that site's reverse proxy to return
   an upstream error during the deliberate outage; the other site must remain
   healthy. Require Docker state `running=false` and PID `0`, and continue
   monitoring it so an unexpected restart is detected.
4. Require no running container to mount the target data volume. Use a
   root-capable, read-only `/proc` inode scan against `blog.db` and any existing
   `-wal`, `-shm`, or `-journal` files. PASS requires zero total handles after
   inspection tools exit. Any read-write, write-only, read-only, inaccessible,
   or unclassified handle at this boundary is ABORT until explained and gone.
5. Start a controlled one-shot helper from the approved target image with the
   target volume read-only at `/app/data`, writable ephemeral staging, no ports,
   and no network. Run the existing host orchestration for that target and a new
   run identity. Require the normal final directory and exactly nonempty
   `blog.db` and `uploads.tar.gz`; integrity `ok`, zero foreign-key violations,
   expected schema/row counts, safe readable archive, matching transfer
   checksums, atomic promotion, released lock, and absent staging.
6. Remove the helper and repeat the stopped-state and handle checks in steps
   3-4. This second zero-handle result proves the final quiesced recovery point
   is closed before any write. Migration `apply` remains a separate explicit-
   approval action.

An unexplained writer or handle, inaccessible process state, backup overlap,
unexpected target restart, incomplete recovery point, unavailable rollback
evidence, or degradation of the other site is an unconditional ABORT.

Do not edit cron merely to make the window look cleaner. Scheduling outside the
weekly run plus process/lock/staging checks is less stateful and avoids a missed
cron restoration. If the work cannot be guaranteed to finish before the next
02:00 UTC Sunday boundary, pause/resume of that one crontab becomes a separately
approved, recorded action with immediate restoration verification.

Authoritative writer map: stopping the target application eliminates request-
driven sessions and CSRF state, expired-session cleanup, analytics/page views,
editor/admin writes, and request-triggered initialization. Separately exclude
or finish the scheduled backup, manual user/password/reset/setup scripts,
analytics cleanup or vacuum work, migration commands, privileged host tools,
other volume-mounting containers, and any rebuild/restart action. Approved
read-only `inspect`/`plan`, integrity, schema, and handle checks may run during
preflight, but all of their handles must be closed before the final PASS. Treat
unknown access conservatively as ABORT.

### Completed `0001` and editorial-workflow production order (historical record)

Both production sites now run the approved revision containing
`0001_public_author_publication_model` and the editorial workflow. Each rollout
followed the site-isolated sequence below. Existing databases are inspected at
application startup, not upgraded there. The retained operational sequence is
also the model for future schema migrations.

For a separately approved rollout, take TTA first, then FFG only after TTA
passes all gates. For each site, while the other remains healthy: confirm the
approved source revision, clean production tree, target and rollback image IDs,
provider backup availability/freshness, expected read-only plan, no backup
overlap, and owner authorization. Stop the target and complete the quiescence and
verified host-managed recovery-point procedure above, including the second
zero-handle scan after helper removal. From that same approved target image, run
read-only `plan` again against the stopped database, compare the two expected
IDs and source checksums, then run explicit `apply` once using a controlled
one-shot helper with target data mounted read-write. Remove that helper and
verify the recorded baseline variant, `0000`/`0001` checksums, integrity, foreign
keys, preserved site-specific schema, and unchanged historical public facts.
Start only that site's approved new image and check Docker health, logs, public
routes, unchanged legacy bylines, and authenticated admin/editor pages. Create
only separately approved Public Person records through that site's admin UI;
verify their keys/names and keep historical posts untouched. Preserve the
recovery set and old image ID and record the final state before moving on. Until
at least one active approved Person exists in that site's database, its new-post
workflow cannot publish; explicit author and publisher selection is required.

If a gate fails before `apply`, keep the target stopped until the cause is
resolved; the old image can resume only after the original database is verified
unchanged and healthy. If `apply` fails, its transaction should roll back, but
verify the database before restarting the old image; restore the verified
pre-migration database/uploads pair if its state is uncertain. After a committed
`apply`, an old-image-only rollback is not established. Stop the site and restore
the verified pre-migration pair before restarting the preserved old image if
post-migration verification or new-app startup fails. If editorial writes have
occurred, first preserve and assess the failed state because restoring the
pre-migration pair discards those writes. A failed Person setup with an otherwise
healthy new app can be held for correction with new-post publishing paused;
it does not by itself require a database restore. Do not proceed to FFG on any
unresolved TTA failure.

The 2026-09-22 disposable TTA/FFG rehearsal exercised separate untracked legacy
databases through read-only plan, stopped-source backup, explicit `apply`, and
new-image startup. Both retained their distinct baseline provenance, passed
integrity/foreign-key checks, kept historical facts unknown, and served public
and authenticated editor pages. It was not a production migration, a provider
backup check, a privileged production zero-handle scan, or an HTTPS session test.
Standalone image health checks needed `SITE_PORT`; production Compose supplies
its own explicit health check. The owner approved MDC as the initial selectable
author and Person publisher for new posts in both separate site databases, with
explicit manual selection and no preselection. Each production database now
contains the active Public Person `MDC` with key `mdc`; historical posts were
still untouched at that migration checkpoint, before the separately authorized
authorship backfill recorded below.

The read-only production inventory on 2026-09-16 found both then-live databases
outside the original exact-DDL matcher: TTA has a category description column
and historical SQL formatting; FFG has a historically appended `users.role`
column and historical session DDL. The revised recognition code is present at
the current production revision. The later site-specific rollouts recorded the
respective baseline identity plus `0000` and `0001` without erasing those
historical differences.

### Completed historical authorship manifest backfill (historical record)

The production backfill completed site by site on 2026-09-25 while the other
site remained healthy. TTA recorded all six approved MDC assignments with the
shared review time `2026-09-25T07:34:42Z`; FFG recorded all twenty with
`2026-09-25T07:45:03Z`. Every assignment uses one-based position `1` and
`owner_attested`. Publication remains unreviewed; publication values and
publisher remain null; `modified_at`, Event Date, legacy `author_id`, and legacy
`updated_at` were preserved. Integrity, foreign keys, schema recognition,
public/admin checks, and the later read-only observation passed for both sites.
The retained quiesced recovery sets are
`backup-set-tta-authorship-backfill-2026-09-25_07-30-40` and
`backup-set-ffg-authorship-backfill-2026-09-25_07-40-35` under their respective
site backup roots.

The mechanism uses one reviewed manifest with explicit TTA and FFG
partitions at
`blog-core/src/database/manifests/historical-authorship-owner-attestation-v1.json`.
A required `--site` selects exactly one partition and database per invocation.
The manifest enumerates all six approved TTA posts and all twenty approved FFG
posts by ID and slug; it never expands to later posts. Its deterministic SHA-256
digest covers both partitions, and the service also compares every entry with
the compiled approved corpus, so recomputing a digest does not authorize altered
scope. Both copies deliberately repeat the same owner-approved ID/slug decision
as defense-in-depth for this one-time tool; the compiled copy is an execution
guard, not an independent source of historical truth. Both the CLI and manifest
live under `blog-core/src`. The command shapes below are retained to explain the
completed operation and its verification contract; they do not authorize a
rerun. The helper working directory was `/app`.

The default command is read-only even if `--dry-run` is omitted:

```text
node blog-core/src/database/historical-authorship-backfill-cli.js \
  --manifest blog-core/src/database/manifests/historical-authorship-owner-attestation-v1.json \
  --database [DATABASE_PATH] \
  --site [tta-or-ffg] \
  --dry-run
```

Apply requires both an explicit flag and one controlled UTC review timestamp:

```text
node blog-core/src/database/historical-authorship-backfill-cli.js \
  --manifest blog-core/src/database/manifests/historical-authorship-owner-attestation-v1.json \
  --database [DATABASE_PATH] \
  --site [tta-or-ffg] \
  --apply \
  --reviewed-at [UTC-ISO-8601-TIMESTAMP-ENDING-IN-Z]
```

Do not rerun apply merely because the source exists. Any future production use
requires new site-specific authorization. The completed operation worked on one
site while the other remained healthy, away from the Sunday 02:00 UTC backup
window. It repeated the writer census, stopped the target, proved zero
database/sidecar handles, created and verified a fresh quiesced recovery set,
removed the helper, and proved zero handles again. The dry run against the
stopped target matched its baseline, migration ledger, manifest version/digest,
count, MDC identity, and every approved ID/slug before explicit apply.

The authorized apply ran only after those checks against that same stopped
database and approved source. The service rechecks the full batch inside
one immediate transaction. It inserts MDC at one-based position `1` and records
`owner_attested` with one shared review timestamp and the note
`Owner-attested historical authorship`. Any failure rolls back the entire site.
An exact repeat is a no-op and preserves the original review timestamp; mixed or
stale state is blocked.

This initial-history operation intentionally preserves null `modified_at` even
though an ordinary editorial authorship change advances it. To preserve the
legacy technical `updated_at` value, the transaction captures and temporarily
removes the recognized `posts_updated_at` trigger, applies the narrowly scoped
review changes, and restores the exact trigger SQL before commit. It compares
all other post columns before commit and also protects publication fields,
publisher, Event Date, legacy `author_id`, titles/slugs/content/media, users,
categories, sessions, and analytics from the operation. Publication remains
`unreviewed`; publication values and publisher remain null.

After apply, the operator retained the console receipt and verified the exact
assignment count, shared review timestamp, note/state, unchanged protected
fields, restored schema recognition, empty foreign-key check, and integrity
`ok`. Only the target application restarted before health, logs, public/admin
routes, and unchanged visible bylines were checked. Preserve the recovery sets
and rollback images. A committed
backfill requiring reversal uses the previously established stopped-site restore
procedure; do not improvise row-by-row repair. Finish observation of the first
site before separately authorizing the second. The later reviewed Public Person
byline transition was deployed and verified on both sites; unresolved
authorship omits the byline rather than falling back to login identity.

### Deployed public date-model simplification checkpoint

The public date-model simplification is deployed at production revision
`26061b6e6498d9ff72676e090869915ca5255cdd`. Public `Posted` is gone, Event
remains, conditional Published support is live, and post sitemap entries omit
`lastmod`.

The repository date-policy slice removes public Posted/Updated semantics
without changing schema or historical data. Homepage, category, and search
cards retain Event only. Detail pages retain Event and add Published only for
one `verified` or `owner_attested` publication fact whose calendar date is more
than 30 days after Event. The implementation preserves date-only literals and
the calendar day written in an exact timestamp's explicit offset. It does not
display or backfill `modified_at`, and it leaves legacy `updated_at`, its trigger,
stale-form fingerprints, and migration compatibility intact.

Post sitemap entries omit `lastmod`; no other date replaces it. Corpus-wide
historical publication reconstruction is abandoned. Only FFG post ID 3,
`from-oregon-to-michigan-a-cross-country-camper-adventure`, currently has
sufficient reader-facing chronology value and owner evidence for a historical
publication fact. The separately authorized controlled operation completed on
2026-09-29 and records the owner-attested date-only value `2024-09-22`, reviewed
at `2026-09-29T11:28:23Z`, without changing Event, legacy timestamps,
authorship, publisher, or other posts. The verified quiesced recovery set is
`/opt/Sites/backups/ffg/backup-set-ffg3-publication-2026-09-29_11-25-09`.
The same-image FFG restart passed health and log checks; one authorized live
detail request rendered Event, Published, and the existing MDC byline and added
exactly one expected analytics row.

### Repository factual BlogPosting checkpoint

The repository implementation adds factual partial `BlogPosting` JSON-LD to
post-detail pages only. Production has not received or been checked against
this implementation. No deployment is authorized by this checkpoint.

The payload requires a valid headline and canonical post URL. It may include a
normalized description and a real post image. Reviewed ordered Public Person
authors are included only for `verified` or `owner_attested` authorship. A
publisher is included only when a Person is explicitly stored on that post;
there is no site default or inferred Organization. `datePublished` is included
only for one valid reviewed exact or date-only fact, independently of the
30-day visible Published threshold. FFG post ID 3 is the only currently
established historical example; other historical posts omit the field.
`created_at` remains Event Date, and neither it nor `updated_at` or
`modified_at` supplies a structured-data fallback. `dateModified` is not
emitted. Homepage, About, category, search, and sitemap behavior are unchanged.
The JSON serializer escapes script-breaking characters before the layout emits
the conditional script block.

## 10. Rollback Concepts

Rollback should be planned before deployment.

Inferred rollback components:

- Revert application code to a known-good Git revision.
- Rebuild/restart the affected service only after approval.
- Restore database only if the deployment changed or corrupted runtime data.
- Restore uploads only if upload data changed or was damaged.
- Verify service health and core workflows after rollback.

Do not invent an exact rollback procedure from this file alone.

Node 24 migration image anchors verified present on 2026-08-24:

- The Tecnoagrarian Node 20 rollback image: `sha256:5d822f8ccb0e5df8934dfaa3d080b426504ccb030297d3306b69032d7c8167a7`.
- Fruition Forest Garden preserved production image: `sha256:f7eb6f613bdecdbed169bed22bdc8110edae0e21027ec915297fc530a547b0d9`.
- The Tecnoagrarian Node 24 production image: `sha256:26303c47ffaac3881f361b582240dd7c98aba53948dc063cbe2f766a51dde883`.

Image presence is point-in-time evidence, not a permanent retention guarantee. Reverify every required rollback anchor before future production work.

For the gallery release candidate, [Run #31](https://github.com/thetecnoagrarian/Sites/actions/runs/47453171756/job/145459879856)
passed native functional recovery under the owner-approved scope. Case A still
requires a successful same-volume native software round trip and verification
of the exact immutable rollback images available to production. The proposed
predecessor lacks the candidate's logging and analytics privacy hardening,
shared upload admission limits, and post-parse CSRF verifier exception cleanup.
Any emergency production use requires separate owner approval of that tradeoff.
See [Case A software rollback compatibility](BACKUP_SYSTEM_GUIDE.md#case-a-software-rollback-compatibility).

Explicit-approval rollback actions:

- Database restore.
- Upload restore.
- Docker volume manipulation.
- Image rollback.
- Production service restart.
- nginx reload/restart.
- Server cleanup.

## 11. CI/CD Notes

Confirmed from `.github/workflows/ci-cd.yml`:

- CI runs on push and pull request to `main`.
- CI uses exact Node `24.19.0`.
- CI installs dependencies.
- CI attempts linting for `@ffg/blog-core`, tolerating a missing lint script.
- CI installs Chromium for Playwright.
- CI attempts unit tests for `@ffg/blog-core`, tolerating no unit tests.
- CI runs Chromium E2E tests against a configured test URL and continues on error.
- CI runs `npm audit` for `@ffg/blog-core` and continues on error.
- CI verifies `docker-compose.prod.yml` as YAML.
- The visible deploy step is a manual-trigger placeholder and does not perform production deployment.

Do not overstate CI guarantees. Passing CI does not equal deployment approval, especially because some test/audit steps tolerate failure.

## 12. Known Deployment Risks and Open Questions

- Which Compose file is canonical for local development, local production-like
  testing, and site-specific standalone operation? Root
  `docker-compose.prod.yml` is the established production authority.
- Do site-level Docker/Compose files remain current for any standalone workflow?
- Should `UPLOAD_PATH` in `docker-compose.yml` be changed to `UPLOADS_PATH`?
- Should site examples using `DATABASE_URL` be aligned with `DATABASE_PATH`?
- Node `24.19.0` is aligned across active Docker and CI paths, while package engines enforce `>=24.0.0 <25`.
- Dependency audit remediation should likely wait until documentation migration is complete unless a high-risk vulnerability is confirmed and approved for action.
- CI tolerates some test/audit failures; decide whether that is intentional.
- Trusted-IP/default-origin behavior should be environment-driven and placeholder-documented.
- Off-host replication and authenticated admin restore testing remain separate from the verified isolated and quiesced restore paths.
- Confirm whether `.dockerignore` exclusions match current deployment expectations.

## 13. Codex Rules for Future Deployment Work

Codex may:

- Inspect safe config and docs.
- Inspect approved scripts for purpose and risk.
- Propose runbook improvements.
- Propose placeholder-only command templates.
- Document open questions.
- Compare Compose/Docker/nginx/CI intent.

Codex may not, without explicit approval:

- Run deployment commands.
- Run SSH, SCP, rsync, or network commands.
- Run Docker build/start/stop/restart/prune commands.
- Run backup restore commands.
- Run database restore/migration commands.
- Run cleanup or deletion commands.
- Run `git add`, `git commit`, or `git reset`.
- Ask the user to paste secrets into chat.
- Open `.env*`, `Documents/SECRETS.md`, databases, uploads, backups, keys, certificates, or credential exports.

Codex must:

- Use placeholders.
- Keep secrets out of docs, chat, diffs, logs, and screenshots.
- Stop and ask if a task appears to require a real secret.
