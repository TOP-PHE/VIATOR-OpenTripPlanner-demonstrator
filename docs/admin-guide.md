# VIATOR — Admin Guide

How to release new versions of VIATOR on GitHub, install the stack on a fresh
VPS, and keep it healthy day-to-day. Written from the perspective of the
person who owns the GitHub repo, the GHCR container registry, and the VPS
running the stack.

If you're an end user (running journey searches in the browser) or a
content manager (searching stations, curating aliases), this is **not** the
doc you want — see `docs/nap-fr-rail.md` for an operator walkthrough and
the in-app help in Admin → Configuration for runtime knobs.

---

## 0. Doc map

This guide covers the **lifecycle**: write code → release a version →
deploy to the VPS → keep it running. For depth in any one area:

| Topic | Source of truth |
|---|---|
| First-time VPS install (provisioning, hardening, certbot) | `docker/INSTALL.md` |
| Architecture, data model, API surface | `VIATOR-technical-spec.md` |
| Why VIATOR exists, multi-session strategy | `VIATOR-strategy.md` |
| Container stack details (volumes, ports, generated files) | `docker/README.md` |
| Operator walkthrough — France rail demo | `docs/nap-fr-rail.md` |
| Brand identity (icon, palette) | `branding/VIATOR-brand-brief.md` |
| **This guide** | Release workflow + day-2 ops + troubleshooting |

---

## 1. The VIATOR pipeline at a glance

```
   ┌────────────────┐    git push    ┌─────────────────┐
   │ Local dev      │ ─────────────► │ GitHub repo     │
   │  ruff, mypy,   │  + git tag     │  main + v0.1.x  │
   │  pytest        │                └────────┬────────┘
   └────────────────┘                         │
                                              ▼
                                     ┌─────────────────┐
                                     │ GitHub Actions  │
                                     │  CI: lint/type  │
                                     │      test       │
                                     │  Docker: build  │
                                     │  Trivy scan     │
                                     │  Push to GHCR   │
                                     └────────┬────────┘
                                              │
                                              ▼
                          ┌────────────────────────────────────┐
                          │ ghcr.io/top-phe/viator-web:v0.1.x  │
                          │ ghcr.io/top-phe/viator-otp:v0.1.x  │
                          └────────────────┬───────────────────┘
                                           │ docker compose pull
                                           ▼
                                ┌─────────────────────────┐
                                │ VPS (Ubuntu 24.04)      │
                                │ /opt/viator/docker/.env │
                                │   VIATOR_VERSION=v0.1.x │
                                │                         │
                                │ docker compose up -d    │
                                │ ├── nginx (TLS)         │
                                │ ├── web (FastAPI + UI)  │
                                │ ├── worker (OTP build)  │
                                │ ├── postgres            │
                                │ └── otp-<sid>×N         │
                                └─────────────────────────┘
```

Key invariant: **the version baked into the web image at build time is
what shows in the UI badge and `/healthz/version`** (since v0.1.9). That's
your source of truth for "what is actually running."

---

## 2. Version management on GitHub

### 2.1 What gets a version

Both Docker images are tagged together from the same git commit:

| Tag pushed | What CI publishes |
|---|---|
| Branch push to `main` | `viator-web:latest`, `viator-otp:latest`, `:main`, `:sha-<short>` |
| Tag push `v0.1.9` | `viator-web:v0.1.9`, `:0.1.9`, `:0.1`, plus the same on `viator-otp` |
| Pull request | `viator-web:pr-NN` (build + scan, **no push**) |

The UI badge value comes from a Docker `ARG VIATOR_VERSION` set by the GHA
workflow's "Compute VIATOR_VERSION label" step — `v0.1.9` for tag pushes,
`main` for branch pushes, `pr-NN` for PR builds. Local builds without the
arg default to `dev`.

### 2.2 Semver in this project

We use **strict 3-part semver**: `vMAJOR.MINOR.PATCH`.

| When you bump | Examples |
|---|---|
| **PATCH** (`v0.1.9 → v0.1.10`) — bug fix only, no new feature, no schema change, no .env change | OTP version pin update; UI bug fix; CI gate fix |
| **MINOR** (`v0.1.9 → v0.2.0`) — new feature, backward-compatible | Multi-feed GTFS (v0.1.4); OSM scope filter (v0.1.5); provider-bundle model (v0.1.6); UI version badge (v0.1.9) |
| **MAJOR** (`v0.x.y → v1.0.0`) — breaking change requiring operator action | OJP adapter ships; provider-bundle replaces flat `sources.gtfs` (operator must migrate config) |

> **Don't use 4-part versions** like `v0.1.8.1`. The `metadata-action` in our
> Docker workflow rejects them as non-semver and the build fails. If you
> need a hotfix on top of `v0.1.8`, ship it as `v0.1.9`. Pre-release
> suffixes (`v0.1.9-rc1`) are valid semver if you want a candidate tag.

Pre-1.0 caveat: we're in `v0.x.y` territory, so MINOR bumps are routine.
Until `v1.0.0`, treat any operator-config change as deserving a MINOR not
a PATCH.

### 2.3 Cutting a release

#### 2.3.1 Recommended — automated `release.yml` workflow (audit #17 Part A, since v0.1.32.11)

One-button release via the GitHub Actions UI:

1. Repo → **Actions** tab → **Release** workflow → **Run workflow** dropdown.
2. Fill in:
   - **Version**: `0.1.32.11` (or `v0.1.32.11` — leading `v` is accepted)
   - **Dry run**: leave unchecked unless you want to preview release notes
3. **Run workflow** → wait ~30s for the job to complete.

What the workflow does (in order):

1. Validates the version against the project's 4-part `vX.Y.Z.W` scheme.
2. Refuses if the tag already exists.
3. Finds the previous release tag and generates grouped release notes
   (Features / Bug Fixes / Security / Refactoring / CI/CD / Documentation /
   Tests / Chores / Other) from the conventional-commit log between the
   two tags.
4. Creates an annotated tag with the notes as the message.
5. Pushes the tag — which cascades into `docker.yml` to build, Trivy-scan,
   and publish the GHCR image.
6. Creates the GitHub Release page with the same notes attached.

After the workflow completes (~30 sec), the final step automatically
dispatches `docker.yml` on the new tag — watch it for the image build
(~30 min on tagged releases):

```bash
gh run list --limit 3 --workflow=docker.yml
gh run watch <run-id> --exit-status
```

Once the image is live on GHCR, deploy via §5.1.

> **v0.1.32.11 caveat**: that release used the manual workaround
> `gh workflow run docker.yml --ref v0.1.32.11` because the cascade-gap
> fix landed in v0.1.32.12. Releases from v0.1.32.12 onward dispatch
> `docker.yml` automatically.

**Dry-run mode** is useful to preview release notes when the commit log
is noisy or when you're not sure what bucket a commit will land in. The
job logs print the rendered Markdown without creating any tag/release.

#### 2.3.2 Fallback — manual procedure

Use this when the workflow is unavailable (e.g. a release-time bug in
release.yml itself), or when you need to tag a non-`main` branch:

```bash
# 0. Make sure you're on main with everything committed.
cd /path/to/OpenJourneyPlanner
git status                    # working tree clean
git log --oneline -5          # confirm what you're tagging

# 1. (Optional but recommended) Run the same gates CI runs, locally.
ruff check . && ruff format --check .
mypy app/
pytest tests/unit/            # integration tests need Postgres

# 2. Tag (annotated, with a short message).
git tag -a v0.1.10 -m "v0.1.10 — short description of the release"

# 3. Push commits + tag.
git push origin main
git push origin v0.1.10

# 4. Watch CI.
gh run list --limit 5 --workflow=docker.yml
gh run watch <run-id> --exit-status
gh run watch <ci-run-id> --exit-status   # the lint/type/test workflow

# 5. Confirm the image landed on GHCR.
gh api orgs/TOP-PHE/packages/container/viator-web/versions \
  --jq '.[0:3] | .[] | {tags: .metadata.container.tags, created: .created_at}'
```

Both workflows must complete green:

- **Docker workflow** — builds + Trivy-scans + pushes to GHCR. This is the
  one that gates publishing the image.
- **CI workflow** — lint (ruff), format (ruff format), type (mypy --strict),
  security (bandit), test (pytest with coverage). This is the quality gate;
  it doesn't gate publishing but red CI on a release tag is technical debt.

### 2.4 Deploying via the automated workflow (audit #17 Part B, since v0.1.32.13)

Once the GHCR image is published (cascading from §2.3.1), deploy with one
button on the Actions tab:

1. Repo → **Actions** → **Deploy** workflow → **Run workflow**.
2. Fill in:
   - **Version**: `0.1.32.13` (or `v0.1.32.13`)
3. **Run workflow**.

What it does:

1. Validates the version pattern.
2. Checks both `viator-web:vX.Y.Z.W` and `viator-otp:vX.Y.Z.W` exist on
   GHCR — fails fast on a typo before involving SSH credentials.
3. SSHs into the VPS using the deploy key.
4. The VPS-side `~/.ssh/authorized_keys` forced-command pins what that
   key can run to `/opt/viator/bin/viator-deploy.sh`. The version arrives
   via `$SSH_ORIGINAL_COMMAND` and is re-validated by the script.
5. The script runs `git pull → docker compose pull → up -d --force-recreate
   web worker → /healthz/version → JSON-log assertions → orphan-OTP-container
   sanity` — same procedure as §5.1.2 manual deploy, sourced from the same
   admin-guide.
6. Workflow then curls the public `https://<host>/healthz/version` to verify
   the deploy is reachable from outside.

Manual fallback: §5.1.2.

#### 2.4.1 One-time setup (per VPS)

Done once, before the first automated deploy. ~10 min.

```bash
# ── ON THE VPS ──────────────────────────────────────────────────────────────
ssh otpadmin@<host>

# 1. Generate an ed25519 keypair with NO passphrase (workflow can't enter one).
ssh-keygen -t ed25519 -f ~/.ssh/viator-deploy -N "" -C "github-actions deploy"

# 2. Pin the key to the deploy script via authorized_keys forced-command.
#    The forced-command means: regardless of what the SSH client requests,
#    only viator-deploy.sh runs. no-pty etc. block shell escapes.
PUBKEY=$(cat ~/.ssh/viator-deploy.pub)
echo 'command="/opt/viator/bin/viator-deploy.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty '"$PUBKEY" \
  >> ~/.ssh/authorized_keys

# 3. Capture the VPS host key so the workflow can pin it (prevents MITM).
HOST=$(hostname -f)
ssh-keyscan -t ed25519 -H "$HOST" 2>/dev/null

# 4. Print the private key as a SINGLE-LINE base64 blob.
#    The base64 form is critical: pasting the multi-line OpenSSH block
#    into the GitHub Secret form gets mangled (browsers/textareas
#    sometimes inject CRLF or collapse internal newlines), and the
#    workflow then can't parse the key (`error in libcrypto`).
#    The deploy.yml decodes this base64 before writing the key to disk.
cat ~/.ssh/viator-deploy | base64 -w 0 ; echo
# Copy the long single-line output. Don't paste it back into chat —
# go directly to the GitHub Secret form.
```

```text
# ── ON GITHUB (repo Settings) ───────────────────────────────────────────────
Settings → Secrets and variables → Actions

Secrets (encrypted, redacted in logs):
  VIATOR_DEPLOY_SSH_KEY  ← BASE64-ENCODED contents of ~/.ssh/viator-deploy
                            (single-line output of `cat ~/.ssh/viator-deploy | base64 -w 0`)
  VIATOR_HOST_KEY        ← output of `ssh-keyscan -t ed25519 -H <host>`
                            (single line, no base64 needed)

Repository variables (visible in logs, not sensitive):
  VIATOR_HOST  ← e.g. vmi3259514.contaboserver.net
  VIATOR_USER  ← e.g. otpadmin
```

```bash
# ── BACK ON THE VPS ─────────────────────────────────────────────────────────
# 5. Make sure the deploy script is in place + executable. From v0.1.32.13
#    onwards `bin/viator-deploy.sh` is in the repo, so a `git pull` populates
#    it; for the v0.1.32.13 deploy itself (when the file isn't yet in the
#    deployed working tree), `git pull` first then run the deploy MANUALLY one
#    last time per §5.1.2 — *after* that, automation works.
ls -l /opt/viator/bin/viator-deploy.sh   # should be -rwxr-xr-x
```

After this setup, every release is one click in the GitHub UI: §2.3.1
(release) → §2.4 (deploy) → done.

To require manual approval before each deploy: repo Settings →
Environments → New environment "production" → enable "Required reviewers"
→ uncomment the `environment:` block at the top of `.github/workflows/deploy.yml`.

#### 2.4.2 Recovering deploy automation after a VPS reinstall

A VPS reinstall (e.g. resizing the box, reimaging from Contabo's panel) wipes
**both** of the things deploy needs from the VPS side:

- The host's SSH host key (the new box gets a fresh `/etc/ssh/ssh_host_ed25519_key`)
- The deploy public key in `~/.ssh/authorized_keys` (whole `/home/<user>` gone)

The two GitHub repo Secrets/Variables don't change automatically — they still
point at the old (now-dead) host key and the old (now-missing) public key. So
the first Deploy run after a reinstall fails with:

```
WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!
...
Host key verification failed.
Error: Process completed with exit code 255.
```

…or, if you fixed the host key but not the pubkey:

```
Permission denied, please try again.
otpadmin@<host>: Permission denied (publickey,password).
```

**Recovery procedure (~5 min):**

```bash
# ── ON THE NEW VPS ──────────────────────────────────────────────────────────
# 1. Generate a fresh deploy keypair (or reuse if you saved it offline).
ssh-keygen -t ed25519 -f ~/.ssh/viator-deploy -N "" -C "github-actions deploy"

# 2. Re-add the public key to authorized_keys with the same forced-command.
PUBKEY=$(cat ~/.ssh/viator-deploy.pub)
echo 'command="/opt/viator/bin/viator-deploy.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty '"$PUBKEY" \
  >> ~/.ssh/authorized_keys

# 3. Read off the new host key + a single-line base64 of the new private key.
HOST=$(hostname -f)
echo "─── new host key (paste into VIATOR_HOST_KEY secret) ───"
ssh-keyscan -t ed25519 "$HOST" 2>/dev/null
echo
echo "─── verify fingerprint matches the live server ───"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
echo
echo "─── new private key, base64 (paste into VIATOR_DEPLOY_SSH_KEY secret) ───"
cat ~/.ssh/viator-deploy | base64 -w 0 ; echo
```

```text
# ── ON GITHUB ───────────────────────────────────────────────────────────────
Settings → Secrets and variables → Actions

UPDATE these secrets (paste values from the script above):
  VIATOR_HOST_KEY        ← new ssh-keyscan output
  VIATOR_DEPLOY_SSH_KEY  ← new base64 private key

UPDATE this variable if the username changed (e.g. old VPS used otpadmin,
new VPS uses viator):
  VIATOR_USER  ← whatever the working user on the new VPS is
```

Then re-run the failed Deploy from the Actions tab → Deploy → the failed run →
**Re-run all jobs**. Or kick off a fresh dispatch with the version you wanted
to deploy.

> **Note on Windows ssh-keyscan:** Windows ships an older OpenSSH that may fail
> against Ubuntu 24.04's OpenSSH 9.6 with `choose_kex: unsupported KEX method
> sntrup761x25519-sha512@openssh.com`. Run the keyscan from the VPS itself (as
> the procedure above does) or from a Linux host. The captured key is the same.

### 2.5 Recovering from a broken CI on a fresh tag

The v0.1.9 release went through **five iterations** before landing.
Every time CI fails on a tag, the procedure is:

```bash
# 1. Diagnose the failure.
gh run view <failing-run-id> --log-failed | grep -E "error|FAILED" | head -20

# 2. Fix locally + commit.
# ... make edits ...
git add <changed files>
git commit -m "fix(...): explain what + why"

# 3. Move the tag forward to point at the fix commit.
git tag -d v0.1.10                                 # delete locally
git push origin :refs/tags/v0.1.10                 # delete remotely
git tag -a v0.1.10 -m "v0.1.10 — same message"     # re-create at HEAD
git push origin main
git push origin v0.1.10

# 4. CI re-runs automatically on the tag push. Watch.
gh run watch <new-run-id> --exit-status
```

This pattern (delete tag, re-create at new HEAD) is fine **as long as
nobody has pulled the broken image**. Once a tag has been pulled in
production, treat it as immutable and bump to the next patch.

### 2.6 Hotfix workflow

When something is broken in production and you need to ship NOW:

```bash
# 1. Branch from the broken release tag, not main.
git checkout -b hotfix/v0.1.10 v0.1.9

# 2. Cherry-pick or write the fix.
git cherry-pick <commit-sha-from-main>            # if already on main
# ... or just edit + commit fresh ...

# 3. Tag + push.
git tag -a v0.1.10 -m "v0.1.10 — hotfix: short reason"
git push origin hotfix/v0.1.10
git push origin v0.1.10

# 4. Once CI is green, merge the hotfix branch back into main.
git checkout main
git merge hotfix/v0.1.10                           # or PR + review if you prefer
git push origin main
```

The point of the branch is to avoid coupling the hotfix to whatever
unrelated work is on `main`. If `main` is clean and you trust it, you can
tag directly there.

---

## 3. Knowing what's running

Three places to look, in order of trustworthiness:

### 3.1 The UI badge (most trustworthy)

The pill badge next to the **VIATOR** word in the header on every page
shows the value baked into the running web image's `ENV VIATOR_VERSION`.
Hover for a tooltip explaining the source.

`dev` means a local build that didn't pass `--build-arg VIATOR_VERSION=…`.
Anything else is whatever CI stamped in.

### 3.2 The /healthz endpoint (scriptable)

```bash
curl -s https://your-host/healthz/version
# → {"version": "v0.1.9"}
```

No auth. Use in monitoring, deploy scripts, alerting.

### 3.3 docker / .env (what was *intended*)

```bash
# What the .env says we're pulling:
grep '^VIATOR_VERSION' /opt/viator/docker/.env
# → VIATOR_VERSION=v0.1.9

# What docker actually pulled:
sudo docker compose -p viator images | grep viator
# Shows resolved tags + image IDs

# What the running container's metadata says:
sudo docker inspect viator-web-1 \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
# → 0.1.9   (from the OCI label)
```

If the badge says one thing and `.env` says another, **trust the badge**.
The most common cause is `.env` got edited after the last `docker compose up`
but before the container was recreated. Fix:

```bash
sudo docker compose pull web
sudo docker compose up -d --force-recreate web
```

---

## 4. Initial install

The full step-by-step procedure (provisioning, OS hardening, Docker, .env,
HTTPS via Let's Encrypt, first OTP session) lives in
[`docker/INSTALL.md`](../docker/INSTALL.md). Read it once and follow it.

After the install completes:

1. **Make GHCR packages public** — required for `docker compose pull` to
   work without a PAT. Go to
   `https://github.com/orgs/TOP-PHE/packages` (or the user-level packages
   page) and flip both `viator-web` and `viator-otp` to "Public" in their
   "Danger Zone" settings. One-time fix.
2. **Bootstrap the platform admin** — see INSTALL.md §8.
3. **Pin `.env` to a release tag** — never deploy `latest` to production:
   ```bash
   sudo sed -i 's/^VIATOR_VERSION=.*/VIATOR_VERSION=v0.1.9/' /opt/viator/docker/.env
   ```
4. **Create your first session** — see `docs/nap-fr-rail.md` for a
   walkthrough using the French NAP catalogue.

---

## 5. Routine maintenance

### 5.1 Deploying a new version

> **Recommended (since v0.1.32.13)**: use the automated **Deploy** workflow on
> the GitHub Actions tab — see [§2.4](#24-deploying-via-the-automated-workflow-audit-17-part-b-since-v013213). The procedure below remains as the manual fallback (also useful for first-deploy where the deploy key isn't set up yet, and for one-off debug deploys from your dev machine).

When CI is green for `v0.1.x` and you want it on the VPS:

> **A deploy pauses a running coverage run; it no longer ends it** (§6.19). The
> deploy recreates web and the worker; the worker releases the run, the page
> shows it **resuming**, and the new worker continues it where it stopped,
> usually within a minute of starting. Nothing to do before or after, and a
> deploy costs the run nothing: a release does not count toward
> `COVERAGE_MAX_RESUMES`. (Before the release that moved runs into the worker,
> a deploy ended the run, §6.18.) A run in its ÖBB check (**verifying**)
> keeps the answers already saved and goes on with the cells left (§6.21).
>
> **The deploy that ships this change** (issue #392) is the last one that
> stops a run in old web: old web is replaced, the new worker finds the run
> `running` with no holder and resumes it, skipping the pairs already in the
> matrix. That run has no frozen settings yet, so the hubs and the coverage
> settings are read again at that resume. Until web's start-up has applied
> the migration, the new worker logs `coverage_executor.poll_failed` every
> 10 s; that stops by itself. The deploy script ends with an advisory check
> that the worker logged `coverage_executor.started`.

> **Fresh-install only**: see [`docker/INSTALL.md` §5.5](../docker/INSTALL.md) — run `bin/viator-bootstrap-stubs.sh` once before the first `docker compose up`. After that, the orchestrator regenerates `docker/generated/*` from DB state on every web-container boot.
>
> **Existing VPS clones provisioned before v0.1.32.10**: do the one-time migration in §5.1.0 below as part of the v0.1.32.10 deploy. After that migration, `git pull` works cleanly on every subsequent deploy and §5.1.1's stash/pop dance is permanently obsolete.

```bash
ssh otpadmin@vmi3259514.contaboserver.net
cd /opt/viator

# 0a. Update the working tree to main BEFORE touching the .env or images
#     (audit-2026-05 #29 — see "Why this matters" below). Critical:
#     run as your USER, not via sudo. sudo doesn't have your SSH key.
git fetch --all -v
git status                  # on v0.1.32.10+ this is permanently clean for docker/generated/
git pull                    # fast-forward main

# 0b. Verify the pull actually fetched. The most common silent-failure
#     mode is "git pull says up-to-date but nothing fetched because sudo
#     stripped the SSH agent". Confirm the new HEAD matches what you
#     expect for this release:
git log --oneline -3
# Top line should be the merge-commit / tag commit you're deploying.
# If it shows a much older commit, the pull silently failed — go back
# to step 0a as your user and check `ssh -T git@github.com`.

cd /opt/viator/docker

# 1. Pin the .env (single source of truth for what version this VPS runs).
sudo sed -i 's/^VIATOR_VERSION=.*/VIATOR_VERSION=v0.1.x/' .env
grep '^VIATOR_VERSION' .env

# 2. Pull the new images. This is fast (only changed layers) — usually
#    under a minute on a decent connection.
sudo docker compose pull web worker otp-build

# 3. Recreate web + worker. Postgres and nginx stay up; running
#    per-session OTP containers stay up too (they'll pick up the new
#    OTP image only on their next graph rebuild).
sudo docker compose up -d --force-recreate web worker
#                              ^^^^^^^^^^^^^^^^^
# `--force-recreate` is needed when docker-compose.yml itself changed
# in this release (e.g. a new env var, healthcheck override, or
# group_add — the audit-2026-05 P0 #1 deploy bit operators that
# skipped this flag). When in doubt, use it; the cost is one extra
# container restart.

# 4. Verify image version + container UID + supplementary groups.
curl -s http://localhost/healthz/version    # should match VIATOR_VERSION
sudo docker compose logs --tail 30 web      # no migration errors
sudo docker compose logs --tail 30 worker   # picks up first tick
docker exec viator-web-1    id              # uid=1000(appuser) since v0.1.32.3
docker exec viator-worker-1 id              # uid=1000(appuser) groups=...,988(docker)

# 5. Per-session OTP containers (audit §6.11 step 7 — don't skip).
docker exec viator-web-1 \
  python -c "from app.worker import _list_serving_sessions; print(_list_serving_sessions())"
docker ps --filter "name=^viator-otp-" --format "{{.Names}}\t{{.Status}}"
# These two lists must match. Mismatch → §6.11 step 7's recovery paths.

# 6. Browser smoke: load /admin/sessions, confirm the badge says the new
#    version, click into a session and verify journey search works.
```

If a release ships a database migration, the web container's entrypoint
runs `alembic upgrade head` automatically on startup. Watch the logs to
confirm it succeeded.

#### 5.1.0 Generated stubs — fully untracked since v0.1.32.10 (audit #30)

The `docker/generated/docker-compose.sessions.yml` and `nginx-sessions.conf`
files are **no longer tracked in git** as of v0.1.32.10. The web
container's `_startup` hook regenerates them from current DB state on every
boot, and `bin/viator-bootstrap-stubs.sh` (idempotent) creates empty stubs
on a fresh clone before the very first `docker compose up`.

For **fresh installs**: see `docker/INSTALL.md` §5.5 — one-time bootstrap
script, then operators never need to touch these files.

For **existing VPS clones provisioned before v0.1.32.10** (one-time
migration, run during the v0.1.32.10 deploy):

> **Note:** the simpler sequence "drop skip-worktree → `git pull`" you
> might expect WILL NOT work if the orchestrator has modified the
> working-tree copies (which on a live VPS it always has). Git refuses
> with `error: Your local changes to the following files would be
> overwritten by merge`, even with skip-worktree dropped, because the
> v0.1.32.10 commit deletes the files from the index and git won't
> silently apply that against modified working-tree content. The
> sequence below works around it.

```bash
cd /opt/viator

# 1. Drop the skip-worktree flag (safe: || true swallows the error if it
#    wasn't set, e.g. on clones that never ran the v1 §5.1.0 setup).
git update-index --no-skip-worktree docker/generated/docker-compose.sessions.yml 2>/dev/null || true
git update-index --no-skip-worktree docker/generated/nginx-sessions.conf 2>/dev/null || true

# 2. Save the orchestrator-written content aside as a belt-and-braces
#    backup. The web container's _startup hook will re-create the same
#    content from current DB state in step 6, so this is just paranoia.
cp docker/generated/docker-compose.sessions.yml /tmp/viator-bk-compose.yml
cp docker/generated/nginx-sessions.conf       /tmp/viator-bk-nginx.conf

# 3. Reset the working tree to HEAD so the pull's deletion can apply
#    (without this, git refuses — see the note above).
git checkout HEAD -- docker/generated/docker-compose.sessions.yml docker/generated/nginx-sessions.conf

# 4. Pull. The pull deletes both files from the working tree as part of
#    the merge — that's expected because they're untracked from now on.
git pull
git log --oneline -3   # top should be the v0.1.32.10 commit

# 5. Re-create empty stubs so compose's `include:` parses on the next
#    `docker compose up`. The web container's _startup hook will overwrite
#    them with real DB state seconds after starting.
./bin/viator-bootstrap-stubs.sh

# 6. Verify git is clean for these paths (untracked + .gitignore'd → invisible).
git status   # should print nothing about docker/generated/

# 7. After the deploy completes (steps 1-6 of §5.1) and the web container
#    has restarted, confirm the boot regen fired:
sudo docker compose logs --no-log-prefix --tail 200 web | grep regenerated_at_boot
# Should print one line. After that, /tmp/viator-bk-* are safe to delete.
```

After this one-time migration, `git status` is permanently clean for
those paths and §5.1.1's stash/pop dance is **never** needed again.

**Migration verified on prod 2026-05-08** — see audit-2026-05.md tracker
item #30 v2 closing notes for the recovery sequence that surfaced the
"step 3 reset is required" detail above.

#### 5.1.1 Stash / pop dance — fully obsolete since v0.1.32.10

This section is preserved only to explain pre-v0.1.32.10 commit
references. After running §5.1.0's one-time migration, the
orchestrator-modified files are untracked and `git status` is
permanently clean for `docker/generated/`. Skip to §5.1.2.

#### 5.1.2 Why pull-before-pull-image matters

The image version (`VIATOR_VERSION` in `.env`) and the **on-disk
docker-compose.yml** must stay in lockstep. New images sometimes need
new compose features (env vars, healthcheck overrides, group_add for
docker socket access, etc.). If `compose pull` brings a new image but
`git pull` silently failed and the compose file is stale, the running
container can be subtly broken — for example the v0.1.32.6 deploy
incident (2026-05-07) where the new image had a non-root USER but the
old compose file lacked `group_add`, so the worker couldn't read
`/var/run/docker.sock` and the orphan-cleanup pass kept failing.

The deploy procedure above puts `git pull` first and verifies it
worked (step 0b's `git log --oneline -3`) precisely because of this.

### 5.2 Backups

The only data that **can't be regenerated** is the Postgres database
(users, sessions, search history, master data, audit log, platform_config).
Everything else (inboxes, OTP graphs, nginx certs) is rebuildable.

Daily Postgres dump, push off-VPS:

```bash
# Add to crontab as root, runs at 02:00 UTC daily.
0 2 * * *  /usr/local/bin/viator-backup.sh >>/var/log/viator-backup.log 2>&1
```

Where `/usr/local/bin/viator-backup.sh` is roughly:

```bash
#!/usr/bin/env bash
set -euo pipefail
TS=$(date -u +%Y%m%d-%H%M)
DUMP=/var/backups/viator/viator-$TS.dump

mkdir -p /var/backups/viator
docker compose -p viator exec -T postgres \
  pg_dump -U viator viator --format=custom --compress=9 > "$DUMP"

# Push off-VPS — pick one:
rclone copy "$DUMP" remote:viator-backups/   # rclone w/ S3/Backblaze/etc.
# OR
aws s3 cp "$DUMP" s3://viator-backups/        # awscli

# Keep 14 days locally
find /var/backups/viator -name 'viator-*.dump' -mtime +14 -delete
```

Restore drill (do this once on a staging VM to know the procedure works):

```bash
# Drop schema and restore.
docker compose -p viator exec -T postgres \
  psql -U viator -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'
docker compose -p viator exec -T postgres \
  pg_restore -U viator -d viator < viator-20260101-0200.dump
```

### 5.3 SSL/TLS renewal

Certbot is wired with pre/post hooks (see INSTALL.md §9.6) that stop nginx,
renew, restart. Verify weekly that it would succeed:

```bash
sudo certbot renew --dry-run | tail -10
```

The systemd timer `certbot.timer` runs `renew` daily; actual renewal only
happens when the cert is within 30 days of expiry. Do not count on an e-mail
when it fails. Each deploy checks the certificate after the version is live: the
job fails when browsers refuse it, and warns when fewer than 21 days are left.
Between two deploys nothing checks it.

**Expired, or the warning above** (29 Dec 2026: `certbot renew` ran no hook, so
nginx kept the port: `Could not bind TCP port 80`). Give the hooks on the command line; nginx is down for a few seconds:

```bash
sudo certbot renew --pre-hook "docker compose -p viator -f /opt/viator/docker/docker-compose.yml stop nginx" --post-hook "docker compose -p viator -f /opt/viator/docker/docker-compose.yml start nginx"
```

After a success certbot saves them for the next times. Check it: two lines,
`pre_hook` and `post_hook`, or the next renewal fails the same way.

```bash
sudo grep hook /etc/letsencrypt/renewal/<your-hostname>.conf
```

### 5.4 Logs & health

```bash
# Live tail of all platform services
docker compose -p viator logs -f web worker nginx postgres

# One-shot health check
curl -s https://your-host/healthz             # web reachable
curl -s https://your-host/healthz/version     # version baked in
curl -s https://your-host/api/readyz          # web + DB ready
# per-session OTP, asked inside its container (see the note below)
docker compose -p viator exec otp-<sid> curl -fsS http://localhost:8080/otp/actuators/health

# Disk usage (the easiest thing to neglect)
df -h /var/lib/docker
sudo du -sh /var/lib/docker/volumes/viator_*
```

**The planners' public paths need a signed-in session.** `/otp/<sid>/` and
`/motis/<sid>/` are served to signed-in users only, whatever their role: OTP
and MOTIS have no authentication of their own, so nginx asks web first
(`auth_request` on `/api/auth/proxy-validate`; `/grafana/` and
`/prometheus/` ask the administrators' endpoint instead, §5.5). A request
without a valid session is sent to `/login`. From
a terminal, either ask the planner inside its container, as above, or send
your session: `-b "viator_jwt=$VIATOR_JWT"`, where `VIATOR_JWT` holds the
value of your browser's `viator_jwt` cookie. The journey API and the coverage
runs are not concerned: web and the worker reach the planners inside the
Docker network, not through nginx.

#### Structured JSON logs (v0.1.32.9+)

Web + worker emit one JSON object per log line to stdout. Required keys:
`timestamp` (ISO-8601 UTC), `level`, `logger`, `event`, plus event-specific
fields and a `request_id` when the line was emitted in an HTTP request scope.

```bash
# Tail web container, pretty-print with jq
docker compose -p viator logs -f web | jq -c .

# Filter by level and request_id (correlate everything one request did)
docker compose -p viator logs --since 10m web \
  | jq -c 'select(.level=="error" or .level=="warning")'
docker compose -p viator logs --since 10m web \
  | jq -c 'select(.request_id=="abc123def456...")'

# Find slow scheduler events
docker compose -p viator logs --since 1h web \
  | jq -c 'select(.event | startswith("scheduler."))'
```

Clients can pin a `X-Request-ID` request header (alphanumeric, `_-`, ≤64 chars)
and it'll be echoed in the response and tagged on every log line for that
request. Missing or malformed inbound IDs are replaced with a generated UUID.

Switch to colored console output for local dev: set `LOG_FORMAT=console` in
the `.env` (default is `json`). `LOG_LEVEL` accepts the standard stdlib names
(`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) and defaults to `INFO`.

**What the logs and traces leave out on purpose (#339 and its follow-up).**
A URL can carry a secret or what a person typed: a feed credential of auth
type `query` is added to the feed's URL as `?<param>=<value>`
(`app/credentials.py`); the station fields of `/journey` send the typed
text to `/api/geocode?q=…`, which VIATOR forwards to MOTIS as `?text=…`;
the account confirmation page checks its token with
`/api/auth/check-token?t=…`; the reports filter on `?user=…`; and the
e-mailed links `/confirm/<token>`, `/reset/<token>` and the share link
`/share/coverage/<run id>` carry the secret in the path. One rule,
`app/url_redaction.py`, decides what of a URL may be written:

- every query value becomes `REDACTED`. On a request VIATOR **receives**
  (a path such as `/api/reports/searches?page=2`), the parameters of its
  allow-list keep their value (`limit`, `page`, `size`, `since`, `status`,
  `session`, … — paging, dates, ids; never a secret, never typed text); a
  new route's parameter is redacted until someone adds it to that list. On
  an absolute URL — what VIATOR **sends** (feeds, MOTIS, the station
  module…) — no value is kept at all. A query credential cannot be named
  like an allow-listed parameter (`/credentials` refuses it);
- an encoded `%3F` in a path counts as the start of a query, and the value
  of a matrix parameter (`;key=value`) is redacted;
- the path segment after `/confirm/`, `/reset/` and `/share/coverage/`
  becomes `REDACTED` (a route template such as `{token}` is kept);
  `user:password@` and a `#fragment` too.

Where it applies:

| Output | What it writes |
|---|---|
| web's JSON log (uvicorn access line, every message, every field, every traceback) | URLs passed through the rule (`RedactAccessLogTarget`, `redact_urls` in `app/logging_config.py`). The `httpx`/`httpcore` loggers stay at `WARNING` (#339): their INFO line is not written at all |
| worker's log | the same rule over the whole formatted line (`RedactingFormatter`) |
| nginx access log (`docker compose -p viator logs nginx`, stdout) | format `viator_redacted`: `client - [time] "GET /path?REDACTED HTTP/2.0" status bytes host=… rt=… us=… uaddr=… urt="…" ua="…" rid=… nrid=…`. The path is the one the client sent (session ids of `/otp/<sid>/…` included), cut at `?` and at an encoded `%3F`, token segments `REDACTED` (a token path written in a disguised form, `/confir%6D/…`, is logged `/REDACTED`); the query string is never written, only the `?REDACTED` marker; no referer. `us`/`uaddr`/`urt` are the upstream's status, address and time; `rid` is the `request_id` of web's log lines for that request |
| nginx error log (stderr) | level `crit` only — see below |
| OpenTelemetry spans sent to Tempo | each span passes through `RedactingSpanExporter` (`app/tracing.py`): `http.url`, `url.full`, `http.target`, `url.query` of the FastAPI (inbound) and httpx (outbound: feeds, MOTIS, OTP, the station module, ÖBB, OJP) spans follow the rule; the span name, status, exception message and stack trace too; header attributes are replaced whole. SQL spans keep the statement, whose values are bound parameters, never written |

**nginx's error log stays at `crit`.** An nginx error line ends with the raw
request line (`request: "GET /api/geocode?q=… HTTP/2.0"`) and the referrer
(`referrer: "https://…/confirm/<token>"`), and nginx offers no format for
it; at the default level `error` such a line is written for every failed
upstream call.

- *What `crit` hides* (all at level `error`): an upstream name that does
  not resolve (`web could not be resolved`, the container is down or being
  recreated), an upstream that refuses the connection or times out, a body
  over `client_max_body_size` (413), an `auth_request` answer other than
  2xx/401/403.
- *What it keeps*: `emerg` — a config that does not load, at start or on a
  restart (bad directive, missing certificate) — and `alert`/`crit` (worker
  crashes, out of file descriptors, SSL engine failures).
- *What the access log gives instead*, for every failed request: its status
  (502 unreachable, 504 timeout, 413 too large), `us=` (upstream status,
  `-` when no upstream answered), `uaddr=` (the address tried, `-` when
  the name did not resolve) and `urt=`.

To diagnose an upstream problem further, set
`error_log /var/log/nginx/error.log error;` in `docker/nginx/nginx.conf`
for the time needed, then, in `/opt/viator/docker`,
`sudo docker compose -p viator restart nginx`, knowing those lines carry
query strings and referrers; set it back to `crit` and restart again.
**`nginx -s reload` does not work here**: `nginx.conf` is bind-mounted as a
single file, and an edit or a `git pull` replaces the file, which the
running container does not see. The deploy script restarts nginx (after
checking the new file with `nginx -t` in a throwaway container).

**Still outside the rule** (not VIATOR's code): the logs of the engine
containers (MOTIS, OTP), Grafana and Prometheus, which promtail also ships
to Loki. MOTIS and OTP receive VIATOR's own requests (positions, the
geocoder text); whether they log them depends on their own settings.

**Logs written before this change** can still hold query strings: the
nginx container's log (docker keeps it until the container is recreated;
the deploy's `restart` keeps it), Loki (7 days,
`docker/loki/loki-config.yaml`) and Tempo (7 days,
`docker/tempo/tempo-config.yaml`). Recreating the nginx container starts a
fresh log: in `/opt/viator/docker`,
`sudo docker compose -p viator up -d --force-recreate nginx`. The remedy for
a feed key that may have been written is to have it rotated by its provider
and to update the credential in `/credentials`.

**A query credential named like an allow-listed parameter** (`session`,
`page`, `limit`…) is refused since this change, but one saved before keeps
working. To list them (in `/opt/viator/docker`):
`sudo docker compose -p viator exec postgres psql -U viator -d viator -c "SELECT id, name, param_name FROM user_credentials WHERE auth_type = 'query' AND lower(param_name) IN ('from_snapshot','include_inactive','limit','max_memory','page','precision','session','since','size','status','to_snapshot');"`
Outbound URLs keep no query value, so such a key is not logged; rename it
if the provider accepts another name.

### 5.5 Prometheus metrics (audit #14, since v0.1.32.15+)

The web container exposes `/metrics` in Prometheus exposition format. Three
metric families:

**HTTP metrics (auto-collected):**
- `http_requests_total{method,handler,status}` — request count by route +
  status code. `handler` is the route *template* (e.g. `/api/sessions/{sid}`),
  not the rendered URL — keeps cardinality bounded.
- `http_request_duration_seconds{method,handler}` — request latency
  histogram, buckets from 5 ms to 30 s. p95/p99 dashboards work directly
  off this.

`/metrics`, `/healthz*`, and `/static/*` are excluded from the histogram
so meta-traffic doesn't dilute application latency signals.

**Application metrics (DB-derived, computed at scrape time):**
- `viator_rebuild_queue_depth` — pending+running rebuild_jobs.
- `viator_active_sessions_total` — sessions in `serving` state.
- `viator_rebuilds_total` — lifetime count of rebuild_jobs rows
  (`rate()` in PromQL gives builds-per-time-window).
- `viator_rebuilds_failed_total` — lifetime count of failed builds.

A scrape costs a few ms — four indexed COUNT(*) queries against small
tables. Default Prometheus scrape interval (15 s) is fine.

**Federated planner (issue #331):**
- `viator_federated_planner_tries_total{outcome}` — one increment per try of
  the federated planner (the `/journey` fallback when no single session found
  a trip and both stations carry a code) that reaches a decision. A try that
  raises is not counted; the log shows it as "federated planner failed".
  `outcome` is one of five fixed words:
  - `code_not_served` — an endpoint code is in no session's feed (check 1);
  - `no_shared_hub` — the sessions of the two ends share no station;
  - `position_missing` — an endpoint has a position neither in
    `master_stations` nor in the request (check 2);
  - `planned_master_positions` — the try went to OTP with both endpoint
    positions from `master_stations`;
  - `planned_request_positions` — the try went to OTP with at least one
    endpoint position taken from the request, because `master_stations` had
    no position for that code.

  The label never holds a station code or name. Checks 1 and 2 also write one
  log line, e.g. `federated try ended: code_not_served (destination)`.

  Reading the mismatch share (what decision 60 of the station module's step 3
  waits for before moving VIATOR's internal lookups off Trainline's codes):
  with `T = sum(increase(viator_federated_planner_tries_total[30d]))`, the
  share of tries whose code the feeds do not know is
  `increase(...{outcome="code_not_served"}[30d]) / T`, and the share whose
  code `master_stations` does not place is
  `(increase(...{outcome="planned_request_positions"}[30d]) + increase(...{outcome="position_missing"}[30d])) / T`.
  Both counts include codes that were already unknown before the station
  module; compare with a period before `STATION_MODULE_URL` was set when one
  is available.

**Web event loop (issue #397):**
- `viator_web_event_loop_lag_seconds` — how late web's event loop runs: the
  largest delay of a 0.25 s timer over the last 60 s. Every async request and
  `/healthz` wait that long. Near zero when healthy. The panel "Web event-loop
  lag" of "VIATOR — Resources" shows it; the alert `WebEventLoopLagHigh`
  (`docker/prometheus/rules/web.yml`) fires when its largest value over 2 min
  stays above 1 s for 5 min (so repeated stalls that each make a scrape fail
  still fire it), before the HEALTHCHECK (10 s) fails and autoheal restarts web. A rise means
  blocking work in an `async def` handler (the case of #392's 9-17 s health
  checks): find the route in "HTTP latency p95 (per route)" and in the web
  log at that time. As for the other alerts, nobody is paged (no
  Alertmanager).

#### Securing the endpoint

`/metrics` is unauthenticated inside the docker network. For external
exposure, add an nginx location with basic-auth or an IP allowlist:

```nginx
location /metrics {
    auth_basic "Prometheus";
    auth_basic_user_file /etc/nginx/.htpasswd-metrics;
    proxy_pass http://web:8000/metrics;
}
```

Or restrict by IP if scrapes come from a known source:

```nginx
location /metrics {
    allow 10.0.0.0/8;       # internal scrape network
    allow 192.168.1.42;     # specific Prometheus host
    deny all;
    proxy_pass http://web:8000/metrics;
}
```

#### In-stack Prometheus + Grafana (Phase 2, since v0.1.32.16+)

`docker-compose.yml` ships **`prometheus`** and **`grafana`** services;
both are reverse-proxied through nginx with VIATOR's JWT cookie as the
auth gate, **for platform administrators only**. There's no second login —
opening `/grafana/` after signing into the admin UI just works for an
administrator. Any other role gets nginx's "403 Forbidden" page: Grafana
shows the logs of every container (web, worker, PostgreSQL, nginx with
its client addresses, the station module), the traces and the metrics.

**How to use:**
- `https://<host>/grafana/` — dashboards. Pre-provisioned starter
  dashboard "VIATOR — Overview" shows active sessions, queue depth,
  HTTP latency p95 by route, request rate by status code.
- `https://<host>/prometheus/` — raw Prometheus UI for ad-hoc PromQL.

**SSO mechanism:**
- nginx's `/grafana/` and `/prometheus/` locations use `auth_request`
  to call back to `/api/auth/proxy-validate-admin` (an internal-only
  endpoint).
- That endpoint accepts a platform administrator's session only
  (`require_platform_admin`): 403 for another role, 401 without a
  session, else 200 with the user identity emitted as response headers
  (`X-Forwarded-User`, `X-Forwarded-Role`). Its twin
  `/api/auth/proxy-validate` answers every signed-in role and serves
  other locations (the planners' paths, §5.4; the station mapping
  module's, §11): leave it as it is.
- nginx forwards those as `X-WEBAUTH-USER` to Grafana, which auto-creates
  users on first sight, with Grafana's Admin role (only platform
  administrators get this far).
- nginx does not pass the browser's or a script's `Authorization` header
  on to Grafana or Prometheus: a Grafana API token sent through
  `/grafana/` is not seen by Grafana.
- 401 from the auth-request bounces the operator to `/login?next=...`
  so the round-trip lands them back at the dashboard after sign-in, but
  only when the requested address has no query string. A deep link that
  carries one (most Grafana links do, e.g. `?orgId=1`) is not followed:
  after sign-in the operator lands on their role's default page
  (`/admin/users` for a platform administrator, `/journey` for the
  others) and must open the dashboard again. A platform administrator
  can use the "Admin dashboard" menu: its links carry no query string,
  so they are followed after sign-in; other roles have no such menu.

**Grafana's own logins are switched off.** The header above is the only
way in. `docker-compose.yml` sets, beside the login form already disabled:

- `GF_AUTH_BASIC_ENABLED=false`: Grafana accepts no login and password in
  an `Authorization: Basic` header.
- `GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION=true`: a new install does not
  create Grafana's built-in `admin` account. Nobody uses it: a platform
  administrator has the Admin role of Grafana's organisation, which
  covers dashboards, Explore and alerting.

*On an install made before these two settings*, the built-in `admin`
account is still in the `grafana-data` volume. It can no longer sign in,
but replace its password once, after the deploy, with one nobody keeps:

```bash
cd /opt/viator/docker
openssl rand -base64 32 | docker compose -p viator exec -T grafana \
  grafana cli admin reset-admin-password --password-from-stdin
```

The Grafana accounts created earlier for VIATOR users who are not
administrators stay in that volume too; they are harmless (those people
no longer reach Grafana).

**Tunables (in `.env`):**

```
PROMETHEUS_RETENTION_DAYS=30   # TSDB retention. 30d default ≈ 5-10 GB disk.
```

**Operator setup is zero** beyond the existing `docker compose up -d` —
the stack comes up with the rest of the platform. To customise:
- New dashboards: drop JSON in `docker/grafana/dashboards/`,
  `docker compose restart grafana`. UI-edited dashboards live in the
  `grafana-data` volume separately and survive container recreation.
- Different scrape interval / additional jobs: edit
  `docker/prometheus/prometheus.yml`, `docker compose restart prometheus`.

**What's NOT yet wired (Phase 2.1+ follow-ups):**
- **Phase 2.1** — VIATOR-role → Grafana-role mapping (currently all
  auto-signed-up users land as Editor). Audit follow-up.
- **Phase 2.2** — Embedded dashboards inside the admin UI (iframe panel
  showing the overview directly on `/admin/dashboard`, plus a left-nav
  "Observability" link to `/grafana/`). Worth doing once the starter
  dashboard's settled. Until then, operators reach Grafana by typing
  `https://<host>/grafana/` directly — the JWT-cookie SSO makes it
  one-click, but there's no visual link in the admin UI.
- **Phase 2.5** — *Done since then:* cAdvisor + node-exporter and the
  "VIATOR — Resources" dashboard ship with the stack; §5.8 covers the
  #374 fixes (cAdvisor v0.60.6, swap and iowait panels, alerts). The
  original note follows. Phase 2 ships
  app-level metrics only (HTTP, sessions, rebuilds). For per-container
  CPU/memory and host RAM/swap/disk, two more services need wiring:
  `cAdvisor` (container stats — Google's standard exporter) and
  `node_exporter` (host stats — Prometheus's standard exporter). About
  30 min of work: add both to `docker-compose.yml`, add scrape jobs to
  `prometheus.yml`, drop two stock community dashboards (Grafana IDs
  14282 + 1860) into `docker/grafana/dashboards/`. Until that's wired,
  monitor heavy builds from the shell:
  ```bash
  # Per-container CPU + memory, refreshes every 5s
  watch -n 5 'docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}"'
  # Host-level RAM + swap
  watch -n 5 'free -h'
  ```

#### Troubleshooting Grafana SSO

Symptoms and fixes:

| Symptom | Cause | Fix |
|---|---|---|
| `/grafana/` shows Grafana's own login form (with logo + "Welcome to Grafana", maybe a hidden form) | `X-WEBAUTH-USER` arrived empty at Grafana — auth.proxy fell back to login | First check: are you logged into VIATOR? Visit `/api/auth/me` — if 401, log into the admin UI first, then `/grafana/` |
| Same as above, but `/api/auth/me` returns your JSON identity | Grafana has stale in-memory state from earlier failed-auth attempts | `docker compose up -d --force-recreate grafana` — full container recreation clears the bad state. The "force-recreate hammer" |
| `/grafana/` 502 Bad Gateway | Grafana container isn't running or just restarted | `docker compose ps grafana` — if not Up, check `docker compose logs grafana`. Often nginx caches the dead IP for ~10s after recreate |
| Grafana logs show `uname=patrick.heuguet@trackonpath.com` but you still see login | Grafana's auto-sign-up failed on a stale user record | Inside Grafana: Administration → Users → delete the half-created row; re-visit `/grafana/` to recreate clean |
| `/grafana/` works the first time, then breaks after redeploy | Same as the second row — recreate Grafana | `docker compose up -d --force-recreate grafana` |
| `/grafana/` or `/prometheus/` shows nginx's "403 Forbidden" | The session is not a platform administrator's | Expected for a content manager or an end user. For an administrator: `/api/auth/me` shows the role of the session; a role changed in VIATOR applies at the next sign-in |

The `--force-recreate grafana` is the standard hammer. Doesn't lose any data — UI-edited dashboards, datasource configs, and user list all live in the `grafana-data` volume, which persists across recreations.

#### Build-duration metrics — not yet exposed

The worker container runs separate from web, so its in-process metrics
(OTP build duration, ingestion timing) aren't visible on web's
`/metrics`. Adding a multiprocess shared-filesystem registry is filed
as a Phase 1.5 follow-up. For now, build duration is observable via
`rebuild_jobs.started_at`/`finished_at` columns — query directly or use
`/api/sessions/<sid>/rebuilds` in the admin UI.

### 5.6 Capacity planning

Three things to watch as you onboard more sessions:

| Watermark | Why it matters | When to act |
|---|---|---|
| `viator_pgdata` size | Search history grows; audit log grows | At 50% disk free, set up retention pruning more aggressively (Admin → Configuration) |
| `viator_graphs-<sid>` count | After a successful build each session keeps `GRAPH_BUILDS_KEPT` complete builds (default 2: the one served and one rollback point); a Europe-wide MOTIS build is about 57 GB | At 80% disk free, drop unused sessions (Admin → Sessions → Delete) |
| Free RAM during a build | OTP build needs `OTP_BUILD_HEAP + ~4 GB` headroom | If a build OOMs, raise `OTP_BUILD_MEM_LIMIT` (≥ heap + 4) OR upgrade VPS RAM. France-wide builds need 32 GB minimum. |
| Serve working sets | Since #374 each OTP serve container has a cap (serve heap + headroom, §5.8). A cap is a ceiling, not a reservation: a router uses what its graph needs, usually well under its cap | Size the host on the typical working sets ("Container memory" panel, a few days) of the serving sessions plus the largest build cap, with a margin; not on the sum of the caps. "Swap by container" shows who swaps |

**Admin → Storage** (`/admin/storage`) shows the data disk's use, a warning from 85 % full, the
space each session takes (graphs, feeds and OSM), and a list of what can be deleted:

| Kind | What it is | Safe to delete? |
|---|---|---|
| Incomplete build | A build or MOTIS import that failed or was interrupted | Yes, never usable |
| Previous build | An earlier complete build, not the one served | Yes; you lose that rollback point |
| Unfinished build, kept | What a failed MOTIS build had finished (`_unfinished`), for the session's next rebuild | Yes; the next rebuild does it again |
| Rollback copy | `*.zip.old`, `osm.pbf.old.N`, the previous version of a feed or OSM file | Yes; recreated at the next refresh |
| Orphaned feed | `*.orphaned`, the file of a provider removed from its session, or of a format it no longer uses (#381) | Yes |
| Staging leftover | A `_staging/` file older than a day, from an interrupted refresh | Yes |
| Deleted session | Folders of a session that no longer exists | Yes |

The build a session serves (`current`), live feeds and OSM files, and everything of a session whose
rebuild is running are never listed. Deletion re-checks each item first and is recorded in the audit
log (`storage.cleanup`). Docker images are not listed: each deploy removes the images no container
uses that are older than 14 days (`bin/viator-deploy.sh`); on the host, `docker image prune -a`
removes every unused one. Since PR #283 a failed build deletes its own folder; before it, failed
Europe imports filled the disk on 2026-10-01 and took the site down. A failed MOTIS build now keeps
the stages it had finished, in one folder per session that the next rebuild uses up or deletes, and
only while the disk keeps twice `BUILD_MIN_FREE_GB` free (§6.37).

A rebuild marked *running* for hours keeps its session out of this list. If no `viator-build-<job>`
container is running on the host (`docker ps --filter name=^viator-build-`), restart the worker
(`docker compose -p viator restart worker`): it marks such a job failed at start-up, and the page
lists the session's builds again.

#### The disk during a rebuild

A full data disk takes the whole site down: postgres can no longer write, web stops answering, and
a deploy stops half way. On 2026-11-23 a MOTIS import of the Europe session hung for 20 hours and
held about 240 GB when it was stopped, for a graph that is about 57 GB once built. The worker now
guards the disk itself (`app/disk_guard.py`), with three settings of `docker/.env`, read by the
worker:

| Setting | Default | Effect |
|---|---|---|
| `BUILD_MIN_FREE_GB` | `30` | A rebuild does not start unless the disk has this much free beyond the size of the session's current build. A running rebuild is stopped as soon as the free space falls under it. `0` turns both checks off. |
| `BUILD_MAX_HOURS` | `12` | A rebuild still running this many hours after it started (waits for the station module included) is stopped. `0` = no limit. |
| `GRAPH_BUILDS_KEPT` | `2` | Complete builds kept per session after a successful build. `3` was the fixed number before. |

A rebuild stopped this way ends `failed`, its incomplete folder is deleted (a MOTIS build may keep
its finished stages, §6.37), and the served build is
untouched; its log ends with `[viator] stopped by the worker: …` or begins with `[viator] not
started: …`, saying which limit and how much was free. Free space (Admin → Storage) and run it
again; raise `BUILD_MAX_HOURS` only if a sound build really takes longer. The settings are read
when the worker starts: `docker compose -p viator up -d worker` after editing `.env`.

Every container's log is capped to 3 files of 50 MB: the services of `docker-compose.yml`, the
per-session routers and the build containers. A deploy first checks that the disk of
`/opt/viator` and of `/var/lib/docker` has 10 GB free, and stops with exit code 6 before changing
anything otherwise.

### 5.7 Watching a refresh (issue #359)

**Refresh providers** on a large session (about a hundred feeds) runs for many minutes, and
**Refresh OSM** downloads gigabytes. Under the two buttons (Sessions page, a session row expanded,
Configure section) a **progress block** shows what the server is doing. The server keeps it in the
database, one record per session for the latest provider refresh and one for the latest OSM
refresh: a page reload, another tab or another browser shows the same block, and it stays after the
refresh with its end result until the next refresh of the same kind. The page reads it when the row
is expanded, every 2.5 s while a refresh runs, every 10 s while only the station-module follow-up
runs, every 45 s while the row stays expanded and nothing runs (a refresh started from another tab
or browser shows up), and again when the tab comes back to the front; a collapsed row is not read.
While a refresh runs, its button is disabled. When everything in the block has ended after something
ran (a refresh, then its station-module follow-up), the page reads the Feed status panel once more,
so its **Station module** column shows each feed's new outcome without a reload.

**A provider card's Refresh** ("Refresh this provider") has a record of its own, one per provider:
its block is titled **Provider refresh — ZZRAIL only** and shows the same lines as below (its
downloads with their steps and bytes, the end result), then its own **Station module** line for that
one feed: **queued**, **running** (with the provider being sent), then **finished — sent**, **—
already held**, **— skipped (budget)** (the outcome and its reason word), or **— nothing to send**;
**not configured** or **interrupted** as below. A derived (`cross_border_filter`) provider's card
shows the filter as its one task and no station-module line (no pass follows it). The blocks are, top
to bottom: the card refreshes (the running ones, up to 4; the ended ones whose station-module pass is
still queued or running, up to 4, so the page keeps following them; and the newest ended one unless a
**Refresh providers** started after it and **finished**, which downloaded that provider too: one that
failed or was interrupted supersedes nothing), the last **Refresh providers** with its result, and the
last **Refresh OSM**. A card refresh of a provider since removed from the session, or renamed, is not
shown. While a card's refresh or a whole-session **Refresh providers** runs, that card's **Refresh**
button is disabled.

**Save config first.** A card's **Refresh** and **Upload to this provider** act on the provider as
it is *saved*: they are disabled, with the tooltip "Save config first", on a card that was never
saved (a card just added, or whose Provider ID was changed) and on a card with changes not saved yet
(any field edited; choosing the file to upload is not a change). **Save config** enables them again.
Asked directly for a provider that is not in the saved configuration, the server answers 404 "This
provider is not in the saved configuration of the session: save the configuration first." (it no
longer lists every provider id of the session).

What the block says:

| Line | Meaning |
|---|---|
| **In progress** / **Complete** / **Complete with problems** / **Not complete** (the first line of a provider refresh, in colour; the block's edge takes the same colour) | the verdict of the whole refresh, its downloads **and** its station-module pass (since 27 October): **In progress — downloading the timetables**, then **In progress — sending the stop extracts to the station module** while the station-module line below is queued or running; **Complete** *time* **— every provider is downloaded and with the station module** when nothing is missing (a feed with nothing to send, such as a cross-border filter or a feed without a rail station, counts as with the module); **Complete with problems** *time* **—** *n* **providers not downloaded (kept the previous file) ·** *n* **feeds not with the station module (see below)**; **Not complete** when the refresh or its station-module pass stopped before its end. The time is the end of the station-module pass. One click on **Refresh providers** is enough: wait for this line, there is nothing to click again |
| Running — *done* / *total* done · *n* skipped (kept previous file) · *elapsed* | *total* counts every download of the refresh (timetable, MCT, stations CSV of each `url` or `nap` provider) and each derived (`cross_border_filter`) provider; *done* those already over |
| Now: `provider[ZZRAIL].timetable(gtfs)` — downloading, 12.0 MB of 99.0 MB (12 %) · for 3 min 9 s | the task under way, the **step** it is in (below) and how long the task has run; "of …" only when the server announced the file's size, else "… received"; "Now: cross-border filters" while the derived providers are made. A record written before the steps existed shows the bytes without a step |
| Finished *time* — *n* fetched · *n* unchanged · *n* skipped (kept previous file) (took …) | **fetched**: a new file went into the slot and a rebuild was queued; **unchanged**: the server's file is the one already in the slot (HTTP 304 or the same sha256), nothing rotated, no rebuild; **skipped (kept previous file)**: no new file (the download, the format check, the NAP lookup or the dispatch failed: the slot keeps its previous file), the same word as the refresh's toast and the Feed status panel's "⚠ skipped" (the API field is `failed`); the panel's **Last result** gives the reason, the block never does |
| Skipped (kept previous file): … | the labels of those tasks (at most 50), never a reason or an address |
| Stopped by an unexpected error (…) | the refresh itself broke (a 500): the type of the error, the tasks done and those **not reached** (never started); see the web log. Since the release after v0.1.44.33 (§6.16) an unexpected error in **one** task (a download, a NAP lookup, a cross-border filter) no longer stops the refresh: that task is skipped (kept previous file) and the others run, so this line means the refresh's own code broke |
| Interrupted — no news from the server since … | the record stopped being updated: the `web` process restarted or died while the refresh ran. A running refresh writes a heartbeat at least every 30 s; after **5 minutes** without one the record is shown interrupted and a new refresh may start. The downloads done before stay in their slots. Limit: a refresh that was only stuck that long (not dead) and then wakes up finds its record taken: it starts no further download and changes nothing in the record (the web log has `refresh_progress.lease_lost`) |
| The refresh before this one was interrupted | the record a new refresh replaced was an interrupted one |
| Station module: … | after a provider refresh, the stop extracts sent to the station module (11.5): **queued** (waiting for the web process's sender; **queued again after a restart of the web process** when `web` restarted meanwhile and took the pass back at its start), then *handled* / *total* feeds with the counts **sent**, **already held**, **refused**, **module unavailable**, **skipped** and their reason words (for example `memory_limit 1`), the provider being extracted or sent and for how long (**now ZZRAIL for 25 min 3 s**: a national file takes many minutes), and at the end **finished** (or **cancelled**, **stopped by an error**); **not configured** without `STATION_MODULE_URL` / `STATION_MODULE_TOKEN`; **interrupted** when it went silent for 5 minutes (a queued or running pass beats every 30 s): the pass stopped, or `web` is down; `web`'s next start queues it again, or a refresh sends what is missing. The follow-up is written only into the record of the refresh that queued it, never into a newer one. The column **Station module** of the Feed status panel still gives each provider's last outcome |
| Not with the station module: ZZRAIL (skipped: memory_limit), ZZBUS (module unavailable: timeout) | after a finished pass, the feeds the module still lacks, each with its state and reason word (at most ten named, the others counted), then a hint: the **Station module** column of the feed table gives each reason; a refresh sends again what the module was busy or unreachable for, while an extractor limit (`memory_limit`, `cpu_limit`, …) or a refusal needs a new file or a fix |

**The steps of a task.** A download that reaches 100 % is not the end of its task. The line says
which step the task is in:

| Step | What the server does |
|---|---|
| downloading, *x* of *y* (*n* %) | the file arrives (its sha256 is computed on the way); "downloading" alone before the first bytes (a NAP lookup first, for example) |
| verifying (format check) | the file is checked to be the declared kind of archive (zip / gzip / PBF magic bytes, then the format detection); a `.xml.gz` or bare `.xml` NeTEx is re-wrapped as a zip and hashed again |
| checking structure, *x* of *y* (*n* %) | NeTEx only: the structure check of the Feed status panel (`app/netex_structure.py`): every XML member of the zip is read, uncompressed, and its elements counted; *y* is the total uncompressed size the zip's directory declares, *x* the part already read. It reads about 75 MB of XML a second, so a national file is long: a 2 GB NeTEx zip holds tens of GB of XML, which takes **many minutes** (production, 15 Oct: DB's file, 20+ minutes). This is normal: the line moves at least every few seconds, the block's elapsed time grows, the page and the rest of VIATOR keep answering |
| storing | the checked file is copied into the session's slot (the previous one rotated to `.old`) and, for timetable and OSM files, a rebuild is queued. The copy goes to a hidden name beside the slot and replaces the file in one rename: the slot always holds a whole file, and two copies into one slot (an upload during a refresh) run one after the other. If the page or the request goes away during the copy, the copy still finishes, its rebuild is queued and the feed's state saved |

The step ends with the task: the line goes and the counts move on (fetched, unchanged or skipped).
An unchanged file (HTTP 304 or the same sha256) has no step after its download. All steps run beside
the web server's event loop, never on it: a long check never holds other pages or API calls.

**One refresh of a kind at a time per session.** A second **Refresh providers** while one runs (a
double click, another admin, another tab) is refused: the toast says *A provider refresh of this
session is already running (started at …)* and the block shows the running one (HTTP 409,
`refresh_already_running`). It is not joined: the running refresh belongs to another request, and
the block already shows everything. **Refresh OSM** has its own record: an OSM refresh may run
beside a provider refresh, not beside another OSM refresh; a refused OSM click rotates nothing. The
per-provider **Refresh** button of a card is refused the same way (409 `refresh_already_running`)
while the same provider's card refresh runs, and while a whole-session **Refresh providers** runs
(it would download the same file). The other way round, **Refresh providers** is refused while a
card refresh runs (409 `provider_refresh_running`: *A refresh of provider ZZRAIL alone is running
(started at …)*; the button is disabled meanwhile): both would download that feed into the same
slot, fetch state and staging folder, and waiting instead would hold the click, with no block, for
as long as that provider's download and check take (many minutes for a national NeTEx file). Cards
of two different providers may refresh together. A card refresh past its 5-minute lease blocks
nothing, like any other. A card with nothing to download still answers the 409 first when a refresh
is running, then its 400. Two refreshes running together each write the session's config at their
end (the staleness mark, the state): each re-reads the session row under a row lock just before, so
neither overwrites the other's change nor a **Save config** made during its download. The toast gives the running refresh's start in the browser's time format.

The record holds labels (built from the session's provider ids) and counts only: never a URL, a
token or a skip reason. Its table, `source_refresh_progress`, comes with migration
`20261015_1800_refresh_progress` (back up before deploying, as for every migration, §5.2); a
downgrade drops only this table. The steps and the time per task (#359 follow-up) are more fields
of the same JSON column: no migration. A card refresh's record is a row of the same table whose
`scope` is the provider's feed id (it fits the column; the two kinds are lowercase words, a feed id
begins with a capital letter): no migration either, and a downgrade to the version before only
leaves those rows unread. API: `GET /api/sessions/<sid>/sources/progress` (content managers,
like the buttons): `providers`, `osm` and `single` (the card refreshes shown, each with `scope:
"provider"` and its `provider_id`).

### 5.8 Memory caps, swap and the Resources dashboard (issue #374)

**Why.** On 2026-10-18 the server froze with its swap full and iowait high, and the "Container
memory" and "Container CPU" panels of the *VIATOR — Resources* dashboard showed *No data*, so
nobody could see which container held the memory. Two causes, two fixes:

- **cAdvisor lost the Docker names.** With Docker's containerd image store (`docker info --format
  '{{.Driver}}'` prints `overlayfs`), cAdvisor before v0.54.0 cannot find a container's layer under
  `/var/lib/docker/image/`; its Docker handler fails for every container and the raw cgroup
  handler takes over. The series still exist, but without `name` or Docker labels, so every query
  on `name` matched nothing. cAdvisor is now **v0.60.6 from `ghcr.io/google/cadvisor`** (images
  from v0.53.0 on are published on ghcr.io only), which asks containerd (namespace `moby`) instead,
  and is told where containerd listens (`--containerd=/var/run/containerd/containerd.sock`). The
  label whitelist and its reasons are unchanged.
- **The long-running routers had no memory cap.** The OTP serve JVMs and MOTIS could grow until the
  host swapped, and their cold pages then stayed in swap. The one cap that existed (the OTP build)
  still had swap behind it, so it did not stop a build from swapping either.

**The caps.** Every container that has a cap now has **no swap behind it**: `memswap_limit` equal
to `mem_limit` in compose, `--memory-swap` equal to `--memory` on `docker run` (Docker reads the
swap limit as memory plus swap). A container that reaches its cap is OOM-killed at once and seen,
instead of slowing the whole server. Docker's per-container `mem_swappiness` is not used: Docker
ignores it on cgroup v2 hosts.

| Container | Cap | Setting in `docker/.env` |
|---|---|---|
| `otp-build` (OTP graph build) | heap + max(4 GB, heap/6, build headroom), derived by the worker for each build | `OTP_BUILD_MEM_HEADROOM_GB=4` (`OTP_BUILD_MEM_LIMIT` is overridden per build) |
| `otp-<sid>` (OTP serve) | serve heap + max(serve headroom, heap/3, 4 GB), on by default; e.g. heap 4g → 10g, 12g → 18g, 24g → 32g | `OTP_SERVE_MEM_CAP=true`, `OTP_SERVE_MEM_HEADROOM_GB=6` |
| `motis-<sid>` (MOTIS serve) | none by default | `MOTIS_SERVE_MEM_LIMIT=` (e.g. `32g`) |
| MOTIS build (`motis config` / `motis import`) | none by default | `MOTIS_BUILD_MEM_LIMIT=` |

- **The 4 GB floor** (build and serve) covers the 2 GB of direct buffers the JVM is allowed
  (`-XX:MaxDirectMemorySize=2g`) plus metaspace, threads and the garbage collector, so no setting
  can cap a container below what its heap needs; the two headroom settings can only widen a cap.
  They are whole numbers of GB without a unit; `8g` is read as 8, anything else is logged
  (`… is not a whole number of GB; using …`) and the default used, so a typo never stops web or the
  worker. `OTP_SERVE_MEM_CAP=false` removes the serve caps.
- **The build cap is now a hard edge.** A build that used to run a little over its cap went on in
  swap; now it fails with exit 137. If that happens, give the session a bigger build heap (the cap
  follows it) or raise `OTP_BUILD_MEM_HEADROOM_GB`.
- **MOTIS** has no heap to derive a cap from: its memory follows the imported timetables. A wrong
  cap would kill a router that works, so it stays opt-in. To set one, read the container's peak on
  the "Container memory" panel over a few days, add a margin (half as much again is a safe start),
  and write it as an integer + `g` or `m` (at least `64m`). A malformed value is logged and ignored.
- **Uncapped containers can still swap**; the "Swap by container" panel shows which.
- **Host-level OOM.** The caps protect the host from one container; if the host as a whole still
  runs out of memory (several containers near their caps at once), the kernel kills the process
  with the highest OOM score. Build containers get `oom_score_adj` 500 (`otp-build` in compose,
  `--oom-score-adj 500` on the MOTIS build runs), so a build is killed before a serving router,
  web or postgres.

**Before the deploy: will the serve caps fit?** (read-only, prints names and sizes only). For each
OTP serve container it reads the heap from the container's environment, applies the formula
above (default headroom 6) and compares the cap with what the Java process holds now, resident
plus swapped:

```bash
for c in $(docker ps --format '{{.Names}}' --filter name=viator-otp-); do
  case "$c" in viator-otp-build-*) continue ;; esac     # a build run, not a router
  heap=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" | sed -n 's/^OTP_HEAP=//p')
  if [ -z "$heap" ]; then printf '%-40s no heap\n' "$c"; continue; fi
  pid=$(docker inspect -f '{{.State.Pid}}' "$c")
  sudo awk -v c="$c" -v heap="$heap" -v room=6 '
    /^VmRSS:/ {rss=$2} /^VmSwap:/ {swp=$2}
    END { h=heap+0; if (heap ~ /[mM]$/) h=int((h+1023)/1024)
          r=int(h/3); if (r<room) r=room; if (r<4) r=4; cap=h+r
          use=(rss+swp)/1048576
          printf "%-40s heap %3dg  cap %3dg  rss+swap %5.1fg  %s\n", c, h, cap, use, (use>0.9*cap ? "CLOSE TO CAP" : "ok") }' \
    "/proc/$pid/status"
done
```

The container's first process is the JVM (`exec java` in `docker/otp/entrypoint.sh`), so its
`/proc/<pid>/status` is the router's. A `CLOSE TO CAP` line means that session would be OOM-killed
soon after the deploy: raise `OTP_SERVE_MEM_HEADROOM_GB` first (or the session's serve heap). The
same `awk` without the cap part gives MOTIS's size (`--filter name=viator-motis-`) to choose
`MOTIS_SERVE_MEM_LIMIT`.

**When a change applies.** Web writes the per-session compose file (`docker/generated/
docker-compose.sessions.yml`) at start and at each session promote or archive; a container gets a
new cap only when compose **recreates** it (`docker restart` keeps the old limits).

- **Every deploy recreates every OTP serve container**, with or without this release: their image
  tag is `VIATOR_VERSION`, which each deploy changes. Each OTP router then reloads its graph (a few
  minutes without that session's journeys). `OTP_SERVE_MEM_CAP` does not postpone that restart; it
  only decides whether the OTP containers come back capped.
- **MOTIS serve containers are not recreated by a deploy**: their image is the pinned
  `engine_versions.MOTIS_IMAGE`, and their definition does not change while
  `MOTIS_SERVE_MEM_LIMIT` is empty. Compose recreates one only when its definition changes: a MOTIS
  version bump, or a limit set (then web rewrites the file and the next `up -d` or reload applies
  it).
- Since this release `bin/viator-deploy.sh` **waits for web's `regenerated_at_boot`** (5 minutes at
  most) before its plain `docker compose up -d`, so the containers are recreated from the new file
  and come back with their caps at the deploy itself. Before, the plain `up -d` could run first and
  recreate them from the previous file, the caps then arriving at the worker's next, unplanned
  reload. If web reports `boot_regenerate_failed` or the wait times out, the deploy stops (exit 5)
  before recreating anything; fix web, then `docker compose up -d`.
- The serve JVM's garbage-collector mode (`OTP_SERVE_GC_MODE`, §5.9) is written into the same
  file and reaches each OTP router the same way: at once with a deploy.
- A changed setting later (headroom, a MOTIS cap, the GC mode) needs `docker compose up -d --force-recreate web`
  (web reads `.env` and rewrites the file), then `docker compose up -d --no-deps <otp-|motis-><sid>`
  for each session, at a quiet moment.

**Dashboard.** The container panels now select every container cAdvisor names (`name!=""`), so
MSMM and the build containers (`viator-build-<job>`) show too, and an empty panel means one thing
only: cAdvisor lost the names. Legends are sorted by maximum. New: a **Host iowait** stat in the
top row and a **Swap by container** panel (`container_memory_swap`; capped containers stay at
zero). The "% of memory cap" panel now covers every capped container, not just the build.

**Alerts** (`docker/prometheus/rules/resources.yml`):

| Alert | Fires when |
|---|---|
| `HostSwapUsageHigh` | more than 50 % of the swap is used for 10 min |
| `HostIowaitHigh` | iowait above 30 % for 10 min |
| `CadvisorDown` | the cadvisor scrape target is down or missing for 5 min |
| `CadvisorNoContainerNames` | cadvisor is up but exports no series with a non-empty `name` for 10 min (this incident's blind spot) |
| `ContainerOOMKilled` | cAdvisor counted an OOM kill in the last 15 min (`container_oom_events_total`) |
| `SessionContainerRestarted` | an OTP or MOTIS serve container restarted in the last 15 min |

- **How an OOM kill shows.** For a **build**, in its rebuild log: the last line reads
  `[viator] otp build failed: exit 137 - killed (SIGKILL) - usually out of memory, … (memory cap <n>g,
  no swap)` (MOTIS: `motis import failed: exit 137 …`). `ContainerOOMKilled` may miss it: a `--rm`
  build container is gone before cAdvisor's counter is read. For a **long-running** container,
  Docker restarts it at once: `SessionContainerRestarted` fires on that first restart
  (`AutohealExcessiveRestarts` only fires past 3 restarts in an hour), and `docker inspect` shows
  `State.OOMKilled`. A deploy or reload that recreates a container starts a new series and does not
  fire it; a max-memory rebuild, which stops the serve containers and starts the same ones again
  afterwards, does fire it once per container (expected).
- **`HostSwapUsageHigh` keeps firing after the fix** until the pages already in swap come back.
  The OTP routers' pages return at the deploy, which recreates them. MOTIS's swapped pages stay
  until MOTIS is recreated (a version bump, or `MOTIS_SERVE_MEM_LIMIT` set) or until the owner
  chooses to run `sudo swapoff -a && sudo swapon -a` (needs enough free RAM for everything in swap).
- As for `AutohealExcessiveRestarts`, no Alertmanager is deployed: the alerts show at
  `/prometheus/alerts` and in Grafana's Alerting tab, and nobody is paged.
- CI checks `prometheus.yml`, every rule file and every dashboard query with `promtool` from the
  same `prom/prometheus` image the stack runs, so a file Prometheus would refuse cannot be merged.

**Checks after the deploy** (all read-only). In `/prometheus/` (Graph tab):

```
count by (name) (container_memory_working_set_bytes)   # one row per container with its name, plus ONE row with an empty name
count(container_memory_working_set_bytes{name!=""})     # > 0
container_spec_memory_limit_bytes{name=~"viator-otp-.+"} # the OTP serve caps, in bytes
container_memory_swap{name!=""} > 0                      # only uncapped containers (MOTIS by default) can appear
up{job="cadvisor"}                                       # 1
```

The row with an empty `name` in the first query is expected: it sums the host's own cgroups
(system services), which stay exported because `--docker_only` is off. Do not read the swap limit
from `container_spec_memory_swap_limit_bytes`: with swap off it is 0, the same value an uncapped
container shows. Read it from Docker instead, on the server:

```bash
docker logs viator-cadvisor-1 2>&1 | tail -50      # no "failed to identify" / docker factory / containerd errors
docker inspect -f '{{.Name}} Memory={{.HostConfig.Memory}} MemorySwap={{.HostConfig.MemorySwap}}' \
  $(docker ps -q --filter name=viator-otp-)          # the two numbers equal (no swap) and non-zero
```

`/prometheus/alerts` should list the six new rules, inactive (`HostSwapUsageHigh` may stay firing
until the swapped pages come back, see above). In Grafana, *Container memory* and *Container CPU*
show one line per container, including an OTP build while one runs. If `count by (name)` returns
only the empty name, run `count by (id) (container_memory_working_set_bytes)`:
`id="/system.slice/docker-<id>.scope"` rows mean cAdvisor sees the cgroups but not Docker; its log
says why (the Docker socket or the containerd socket).

### 5.9 OTP serve heaps: giving memory back, and sizing them (issue #384)

**Why a JVM keeps memory.** `-Xmx` is a ceiling, not what the router needs. The garbage
collector grows the heap it has *committed* (taken from the host) when it is busy, and with the
flags VIATOR used before #384 G1 almost never gave it back: a serve container's memory only went
up toward `-Xmx`. Measured on 2026-10-20: one idle router went from about 18 GiB to about 24 GiB in
an evening; another used 2.5 GiB under a 53 GiB cap because its heap was set about 40g. The caps of
§5.8 stop one router from taking the host, but over days the free RAM still shrank with no real
need behind it, leaving less for MOTIS, builds and coverage runs.

**What changed (serve containers only).** `docker/otp/entrypoint.sh` adds garbage-collector flags
to the serve command, chosen by `OTP_SERVE_GC_MODE` in `docker/.env`. Graph builds keep their
flags byte for byte: they are short and peak by nature.

| `OTP_SERVE_GC_MODE` | Flags added to `-Xmx<heap> -XX:+UseStringDeduplication -XX:MaxDirectMemorySize=2g -XX:+ExitOnOutOfMemoryError` |
|---|---|
| `g1-uncommit` (default) | `-XX:G1PeriodicGCInterval=300000 -XX:MinHeapFreeRatio=10 -XX:MaxHeapFreeRatio=50 -XX:G1PeriodicGCSystemLoadThreshold=<CPU count>` |
| `zgc` | `-XX:+UseZGC`, and `-XX:SoftMaxHeapSize=<OTP_SERVE_SOFT_MAX_HEAP>` when set and not above the heap |
| `legacy` | none: the command before #384, exactly |

- **`g1-uncommit`.** G1 stays the collector (the JDK 25 default of the `eclipse-temurin:25-jre`
  image). `G1PeriodicGCInterval=300000`: when no collection ran for 5 minutes, G1 starts one
  (concurrent by default, `G1PeriodicGCInvokesConcurrent=true`; the default interval is 0, off) and
  at its end resizes the heap and gives the freed regions back (JEP 346, JDK 12). A busy router
  collects often anyway, so the periodic one only runs when it is idle; the price is one concurrent
  cycle per idle 5 minutes. `G1PeriodicGCSystemLoadThreshold` (default 0, no check) is set to the
  CPU count `nproc` reports in the container (the host's, since serve containers have no CPU
  limit): the periodic cycle is skipped while the host's 1-minute load average is above it, i.e.
  while a build or a coverage run keeps every core busy. It is left out if `nproc` gives nothing
  usable.
- **The free ratios** (`MinHeapFreeRatio=10`, `MaxHeapFreeRatio=50`; defaults 40 and 70) are read
  only after a Full GC and at the Remark of a concurrent cycle, periodic or not. There G1 sizes the
  heap on the old generation alone (eden is not counted, `g1HeapSizingPolicy.cpp`): it shrinks the
  heap when it is above twice the old-generation use, and grows it when it is below 1.11 times.
  Young collections never read them: they grow the heap by the time spent in GC (`GCTimeRatio`).
  So an idle router, whose eden is small, comes down close to twice its live data. 50 rather than
  a tighter ratio: a busy router has a large eden, and with 30 each marking cycle would cut its heap
  only for young collections to grow it back.
- **`zgc`.** Generational ZGC (generational by default since JDK 23, the only ZGC since JDK 24). It
  gives memory back on its own: `ZUncommit` is on and `ZUncommitDelay` is 300 s by default. It also
  reads `OTP_SERVE_SOFT_MAX_HEAP` (`-XX:SoftMaxHeapSize`): the collector then aims to stay below it
  but may still grow up to `-Xmx` under a burst. Of the collectors offered here only ZGC reads that
  flag (G1 does not in JDK 25), so it is ignored, with a log line, in the other modes. ZGC is opt-in: it has not been measured with OTP
  here. Its own structures (mark and remembered-set bitmaps, forwarding tables) grow with the heap
  like G1's; the serve cap keeps `max(6 GB, heap/3)` above the heap for them, the 2 GB of direct
  buffers, metaspace and threads, so the formula of §5.8 is unchanged. After switching, watch
  *Capped containers — % of memory cap used* for a day; past 90 %, raise
  `OTP_SERVE_MEM_HEADROOM_GB` or go back to `g1-uncommit`.
- **Typos never stop a router.** An unknown mode is logged (in web's log at render time and in the
  container's log at start: `WARNING: unknown OTP_SERVE_GC_MODE=…; using g1-uncommit`) and the default
  used. A soft max heap that is malformed or above a session's heap is left out with
  `WARNING: OTP_SERVE_SOFT_MAX_HEAP='…' ignored`, since the JVM would refuse to start with it. The
  container's first log line names the mode: `Serving graph from … (heap=40g, gc=g1-uncommit) ...`.
- Sources: the JDK 25 `java` man page (`MaxHeapFreeRatio`, `MinHeapFreeRatio`, `ZUncommit`,
  `ZUncommitDelay`), and the flag definitions and defaults in HotSpot's `g1_globals.hpp`,
  `globals.hpp`, `gc_globals.hpp` and `z_globals.hpp` at tag `jdk-25+36`, with the sizing code in
  `g1HeapSizingPolicy.cpp` and `g1ConcurrentMark.cpp`; JEP 346, JEP 474, JEP 490.

**When it applies.** At the next recreation of each `otp-<sid>` container, which **every deploy
does** (their image tag changes, §5.8), so the release that carries #384 applies it at once (each
router reloads its graph: a few minutes without that session's journeys). A changed mode later:
`docker compose up -d --force-recreate web`, then `docker compose up -d --no-deps otp-<sid>` per
session, at a quiet moment. `docker restart` keeps the old environment.

**Going back.** `OTP_SERVE_GC_MODE=legacy` in `docker/.env`, then recreate as above. The serve
command is then exactly the one before #384.

**Checking it works.** On *Container memory — by container*, an idle router's line should come down
within minutes of a quiet period instead of only growing. The flags a container runs with
(read-only): `docker exec viator-otp-<sid>-1 cat /proc/1/cmdline | tr '\0' ' '`.

**Sizing a heap: on the peak, never on one moment.** With `g1-uncommit` or `zgc` an idle router
gives memory back, so its use at a quiet moment is its *lowest*; a heap sized on that would be too
small under load, and with `-XX:+ExitOnOutOfMemoryError` the router then exits. Size on the
**peak of the last day**.

The Sessions page shows, under the state of each serving OTP session, its heap, its cap and that
peak (`heap 40g · cap 53g · peak 24h 2.5 GiB`): cAdvisor's working set, the same figure as
*Container memory*, at its maximum over the last 24 h of the running container, read from
Prometheus once per page load and cached a minute for everyone. A container started less than a day
ago shows `peak since start` instead (its peak since it started), and no badge. A row whose heap is
more than 4 times its 24 h peak gets a `heap > 4× peak` badge. If Prometheus does not answer, the
rows show heap and cap only; compare with the panel, or with this read-only query in
`/prometheus/` (the same one the page uses; `otp-build` is the build, not a router):

```
max by (container_label_com_docker_compose_service) (max_over_time(container_memory_working_set_bytes{container_label_com_docker_compose_service=~"otp-.+",container_label_com_docker_compose_service!="otp-build"}[1d]) and on (id) container_memory_working_set_bytes{container_label_com_docker_compose_service=~"otp-.+",container_label_com_docker_compose_service!="otp-build"})
```

To choose a heap: let the router serve for a day, including its busy hours (coverage runs, the
day's traffic), read its 24 h peak, and set the session's *OTP serve heap* to about **twice** that,
never below **4 GB** (the floor of the serve heap). Example: a 24 h peak of 2.5 GiB → 5g or 6g
instead of 40g; the cap follows the heap (6g → 12g). The new heap applies at the session's next
*Promote to serving* (allowed again on a serving session; it rewrites the compose file and the
worker recreates the container) or at the next deploy.

---

## 6. Troubleshooting

### 6.1 `docker compose pull` returns "unauthorized"

Cause: GHCR package(s) are private, your local docker login expired, or
both.

```bash
# 1. Check what GHCR thinks (no auth, public packages return a token):
curl -s "https://ghcr.io/token?scope=repository:top-phe/viator-web:pull&service=ghcr.io"
# Public  → {"token":"..."}
# Private → {"errors":[{"code":"UNAUTHORIZED","message":"authentication required"}]}
```

If private, flip to public in the package settings (one-time, see §4
above). If you *want* it private, login with a PAT:

```bash
# Create at https://github.com/settings/tokens with `read:packages` scope.
echo 'ghp_YOUR_TOKEN' | sudo docker login ghcr.io -u TOP-PHE --password-stdin
```

### 6.2 OTP build OOM-killed (exit 137)

Since #374 the build's cap has no swap behind it (§5.8), so a build that outgrows it ends at once
with this last line in its rebuild log: `[viator] otp build failed: exit 137 - killed (SIGKILL) -
usually out of memory, or the container was stopped (memory cap <n>g, no swap)`. That log line is
the report: the `ContainerOOMKilled` alert can miss a `--rm` build container. Before, the same build
went on into the host swap, so a build that ran a little over its cap used to succeed slowly and
now fails. The cap is heap + max(4 GB, heap/6, `OTP_BUILD_MEM_HEADROOM_GB`): give the session a
bigger build heap (the cap follows it), or raise `OTP_BUILD_MEM_HEADROOM_GB` in `.env` and recreate
the worker (`docker compose up -d --force-recreate worker`). `OTP_BUILD_MEM_LIMIT` is overridden by
the worker and changes nothing.

Sequence of checks:

```bash
# 1. Confirm the host actually has the RAM you think it does.
free -h
# If "Mem:  total" is less than what you provisioned, you need to
# downsize OTP_BUILD_HEAP + OTP_BUILD_MEM_LIMIT in .env.

# 2. Confirm OTP_BUILD_MEM_LIMIT is at least heap + 4 GB.
grep -E '^OTP_BUILD_(HEAP|MEM_LIMIT)' /opt/viator/docker/.env

# 3. Confirm the streetGraph cache is being used (avoids re-doing the
#    expensive OSM parse phase every time).
sudo ls -la /var/lib/docker/volumes/viator_graphs/_data/.cache/<sid>/
# Should show streetGraph.obj + streetGraph.key
# If missing or stale, the OSM PBF was probably re-fetched from
# Geofabrik (cache key = sha256(osm.pbf):scope).
```

If headroom is genuinely tight on France-wide:
- Switch to `OSM_SCOPE=transit-focused` (5 GB → 800 MB filtered, ~40%
  less heap pressure).
- Or split into regional sessions (Île-de-France only, etc.).

The "Intersecting unconnected areas..." OTP step is the single biggest
heap moment in a France-wide build. If it survives that, the rest is
downhill.

#### 6.2.1 Multi-country sessions (v0.1.30 — `rail-focused` scope)

> **For full operational runbook on multi-country builds — including
> heap budgets, OSM scope selection, file-name contracts, build-phase
> tracking, and problem determination — see
> [multi-country-runbook.md](./multi-country-runbook.md).**
>
> The condensed summary below is the v0.1.30 quick-start. The runbook
> covers everything we learned from the v0.1.30→v0.1.32.1 EU build.

For sessions covering more than one country (e.g. an "EU rail" session
with FR + UK + BE + NL + DE + CH + AT + IT + ES merged into one PBF):
the default `transit-focused` scope still keeps every drivable road in
every country, which blows past commodity VPS heap budgets. A 10-country
merge at `transit-focused` needs **60–80 GB heap** — too much for the
47 GB Contabo box.

**Use `OSM_SCOPE=rail-focused` instead.** It drops *all* driving
infrastructure (motorway, primary, residential, service, cycleway) and
keeps only:
- All `railway=*` (tracks, stations, halts, tram stops, signals)
- All `public_transport=*` (platforms, stop areas, station polygons)
- Walking-only highway types: `footway / path / steps / pedestrian /
  corridor / elevator`
- `amenity=parking_entrance` (station forecourts — used by OTP to snap
  city-centre coords onto a station entrance)

Result: a 10-country merged PBF (~17 GB raw → ~3-4 GB filtered) builds
comfortably at **24-28 GB heap** — the same heap your French build uses
today.

**Trade-off**: OTP can't compute walking from arbitrary addresses
(driveable roads are gone). The journey UI's free-text address search
loses precision; the city/station dropdown and the network-coverage
matrix work normally because both submit station coordinates.

**Sourcing the merged PBF (10-country EU example)**:

```bash
# On the VPS, in /opt/viator/inbox-staging/ (~22 GB free disk needed)
for c in france great-britain belgium netherlands luxembourg \
         germany austria italy switzerland spain ; do
  wget "https://download.geofabrik.de/europe/${c}-latest.osm.pbf"
done

# Merge into one (osmium-tool handles overlaps cleanly)
osmium merge \
  france-latest.osm.pbf great-britain-latest.osm.pbf \
  belgium-latest.osm.pbf netherlands-latest.osm.pbf \
  luxembourg-latest.osm.pbf germany-latest.osm.pbf \
  austria-latest.osm.pbf italy-latest.osm.pbf \
  switzerland-latest.osm.pbf spain-latest.osm.pbf \
  -o eu-rail-10c.osm.pbf
```

Then upload `eu-rail-10c.osm.pbf` to the new EU session via the
session-creation UI with **OSM scope = Rail-focused (multi-country)**.
The entrypoint runs the rail-focused tags-filter automatically before
OTP sees the file.

### 6.3 Per-session OTP container 503s on first request

Cause: graph not loaded yet. Check the logs:

```bash
docker compose -p viator logs --tail 50 otp-<sid>
```

Wait for `Grizzly server running.` (the OTP "ready to serve" signal).
This typically takes 30s–2min for regional graphs, longer for big ones.

### 6.4 Worker can't spawn `otp-build` ("permission denied … docker.sock")

```bash
# Quick fix:
sudo chmod 666 /var/run/docker.sock

# Persistent fix — add the worker container's UID to the docker group.
# This requires bumping the UID in docker/web/Dockerfile (currently runs
# as root for simplicity) and is on the v0.2.0 hardening list.
```

### 6.5 CI lint/type/test gates failing on push

The most common pitfalls (all surfaced in v0.1.9):

| Gate | Common cause | Fix |
|---|---|---|
| ruff | New file added without running format | `ruff check --fix . && ruff format .` |
| mypy | Bare `dict` type annotation | Use `dict[str, Any]` (import `Any` from typing) |
| mypy | `# noqa` directive that's no longer needed | Just delete it; ruff RUF100 detects unused noqa |
| bandit | `subprocess.run(["docker", ...])` | Use absolute path constant `_DOCKER = "/usr/local/bin/docker"` |
| pytest | `tmp_path / "x"; x.mkdir()` raising FileExistsError on GHA Linux | `x.mkdir(exist_ok=True)` |

To iterate faster on CI failures, install the same versions locally (the hashed dev lock;
to change a version, see VIATOR-technical-spec.md 15.2.5):

```bash
pip install --require-hashes --only-binary :all: -r requirements-dev.txt
ruff check . && ruff format --check .
mypy app/
pytest tests/unit/                  # integration tests need Postgres
```

### 6.6 The full troubleshooting matrix

`docker/INSTALL.md` §12 has 13 incident types with diagnosis + fix.
`VIATOR-technical-spec.md` §11.10 has the wider operational runbook.

### 6.7 Journey search returns "0 trips in Xms (timeout)"

This is **not** the same as "no service found". The search hit one of
the timeout layers in the request stack — there are four, and which one
fired determines the fix.

**Step 1 — read X carefully.** The number tells you which timeout fired:

| X is roughly | Fired | Fix |
|---|---|---|
| `~10 000 ms` | `FANOUT_TIMEOUT_MS` (web app's httpx → OTP) | Bump `FANOUT_TIMEOUT_MS` in `/admin/config` or platform_config (see §6.10) |
| matches `otp_api_timeout` (e.g. 30 000, 60 000) | OTP's `server.apiProcessingTimeout` (per-session) | Bump `otp_api_timeout` in the session's Configure form, then Rebuild + Promote |
| `< 5 000 ms` | Connection error / OTP container down | `docker compose ps`, `docker logs viator-otp-<sid>-1` |
| `> 600 000 ms` | nginx `proxy_read_timeout` (very rare) | Edit `docker/nginx/nginx.conf`, `docker compose restart nginx` |

**The most common case in v0.1.24-v0.1.25 deployments** is the first
one: operator bumped `otp_api_timeout` to 30s/60s via the new UI
dropdown but didn't realise `FANOUT_TIMEOUT_MS` (the web app's
HTTP-client cap) defaults to 10 000 ms. The web app gives up before
OTP returns, surfacing a 10 041 ms timeout regardless of how generous
the OTP-side budget is. **Both must be aligned**: `FANOUT_TIMEOUT_MS ≥
otp_api_timeout + 2 000 ms` (the +2 000 covers connection + transit).

**Step 2 — diagnose by direct OTP query** to bypass the fanout layer:

```bash
# Substitute your actual coordinates (search a station on /admin/master/stations).
# VIATOR_JWT: the value of your browser's `viator_jwt` cookie (§5.4).
curl -s "https://vmi3259514.contaboserver.net/otp/nap-fr-rail/otp/gtfs/v1" \
  -b "viator_jwt=$VIATOR_JWT" \
  -H "Content-Type: application/json" \
  -d '{"query":"{plan(from:{lat:48.8443,lon:2.3739} to:{lat:43.3026,lon:5.3801} date:\"2026-05-19\" time:\"07:39\" numItineraries:5){itineraries{startTime endTime legs{mode startTime endTime}}}}"}' \
  | head -50
```

If OTP returns itineraries directly: the layer above (web app) is the
problem → bump `FANOUT_TIMEOUT_MS`. If OTP itself returns no
itineraries or its own timeout: the per-session `otp_api_timeout`
needs bumping (and a rebuild to apply).

**Step 3 — track v0.1.26+** which is queued to make the two timeouts
auto-coordinate (the fanout will inherit `max(default, session_otp_timeout
+ 2s)` so this footgun goes away).

### 6.8 router-config.json edit doesn't take effect after `docker restart`

Three things confuse this diagnosis. All three trip up the same way:

**1. `docker logs --tail N | head` shows the OLDEST logs, not the newest.**
Per-session OTP containers were created at the last Promote (often days
or weeks ago) and their initial startup logs are at the *top* of the
log stream. To see logs from a fresh `docker restart`, use:

```bash
docker logs --since=5m viator-otp-<sid>-1 2>&1 | head -50
# or:
docker logs --tail=100 viator-otp-<sid>-1 2>&1
```

If you see "OTP STARTING UP" with a timestamp from minutes ago (not
hours/days), the restart took effect.

**2. JVM startup is ~30 s for a 2.3 GB graph.** Searches issued during
the reload return whatever-was-cached or 503. Wait for `Grizzly server
running.` in the logs before retrying.

**3. The fast-path recipe for in-place router-config edits without
a 30-minute Rebuild + Promote cycle**:

```bash
# Identify the file (host-side path under the docker volume):
ROUTER_CFG="/var/lib/docker/volumes/viator_graphs/_data/<sid>/current/router-config.json"
sudo cat "$ROUTER_CFG"

# Edit in place (e.g. bump the per-session timeout from 30s to 60s):
sudo sed -i 's/"apiProcessingTimeout": "30s"/"apiProcessingTimeout": "60s"/' "$ROUTER_CFG"

# Restart the serving container so OTP re-reads the file at JVM startup:
docker restart viator-otp-<sid>-1

# Watch the reload finish (~30s):
docker logs --since=1m -f viator-otp-<sid>-1 2>&1 | grep -E "STARTING UP|Grizzly server|router-config"
```

**Important caveat**: this in-place edit **does not survive the next
Promote**, because Promote regenerates `router-config.json` from the
session's saved `config.otp_api_timeout`. To make the change permanent,
also save the value in the UI's Configure form, OR set it via SQL on
the `sessions` table's JSONB config column.

### 6.9 CI Trivy gate fails on a release that should pass

Lesson learned in v0.1.24 → v0.1.25.

**Symptom**: Trivy diagnostic step shows `0 vulnerabilities` in its
table, but the gating step exits 1 anyway with no findings printed.
SARIF artifact uploads but contains MEDIUM/LOW findings only.

**Root cause** (specific to `aquasecurity/trivy-action@v0.36.0`): when
`format: sarif` and `severity: CRITICAL,HIGH` are both set on the same
step, the action filters HIGH/CRITICAL for the SARIF *output* but
applies `exit-code: 1` to the **unfiltered** finding count. So a fresh
batch of MEDIUM curl/libcurl/sed CVEs blocks the gate even though our
gate is supposed to be CRITICAL,HIGH only.

**Diagnose**:

```bash
# 1. Identify which CVEs the gating SARIF actually contains:
gh run download <RUN_ID> -n trivy-otp-sarif -D ./sarif-tmp
python -c "
import json
data = json.loads(open('sarif-tmp/trivy-otp.sarif').read())
for run in data.get('runs', []):
    for r in run.get('results', []):
        msg = r.get('message', {}).get('text', '')[:200]
        print(f'  {r.get(\"level\"):8s} {r.get(\"ruleId\")}: {msg[:80]}')
"
```

If all findings are `note` or `warning` (= LOW/MEDIUM), the gate fired
on noise — see fix below. If anything is `error` (= HIGH/CRITICAL),
that's a real CVE to address.

**Fix** (in v0.1.25 onwards): the `.github/workflows/docker.yml` gating
step uses `format: table` (which honours severity for exit-code) and a
separate non-fatal step generates the SARIF for the GitHub Security
tab. If a future workflow change reintroduces `format: sarif` on the
gating step, expect this footgun to come back.

### 6.10 Timeout stack — full reference

Every timeout in the request and build paths, where it lives, and what
it caps. Use this table when "0 trips in Xms (timeout)" or build-side
hangs need diagnosing.

| Timeout | Path / surface | Default | Tunable via | Caps |
|---|---|---|---|---|
| `proxy_read_timeout` | `docker/nginx/nginx.conf` | `600s` | edit + `docker compose restart nginx` | how long nginx waits for the web/otp upstream to respond |
| `FANOUT_TIMEOUT_MS` | `platform_config` table | `10 000` ms | `/admin/config` UI (Fanout section) or SQL | the web app's httpx client when calling OTP from the journey-search endpoint |
| `otp_api_timeout` → `server.apiProcessingTimeout` | session config (v0.1.24+) → `router-config.json` | `30s` | per-session Configure form | OTP's per-request compute budget |
| `REBUILD_DEBOUNCE_SECONDS` | `platform_config` table | `1800s` | `/admin/config` or SQL | how long the worker waits between job-enqueue and pick-up |
| `OTP_BUILD_TIMEOUT_MINUTES` | (queued, not yet implemented) | — | — | future: hard cap on a single build's wallclock |
| JVM `-Xmx` (heap) | `OTP_HEAP` env passed to otp-build | session config `otp_build_heap` (v0.1.23+) | per-session Configure form | not a timeout, but related — OOM looks like a hang in logs |

**The two coordination rules every operator should know**:

1. **`FANOUT_TIMEOUT_MS ≥ otp_api_timeout + 2 000 ms`.** Otherwise the
   web app gives up before OTP returns and the per-session
   `otp_api_timeout` knob has no operator-visible effect. v0.1.26+ is
   queued to auto-coordinate these.

2. **Changing `otp_api_timeout` only affects future searches AFTER
   Rebuild + Promote.** The running otp-`<sid>` container holds
   `router-config.json` in JVM memory from when it was last loaded.
   See §6.8 for a fast-path recipe that skips the 30-minute rebuild.

### 6.11 Post-deploy verification checklist

Run through this after every `docker compose pull && up -d`. Catches
~80% of "deployed but didn't actually take effect" classes of bug
documented in §6.7-§6.10.

**1. Server-side: image actually picked up**

```bash
# /healthz/version returns the new tag (this hits FastAPI, not nginx cache)
curl -fsS https://vmi3259514.contaboserver.net/healthz/version
# → {"version":"v0.1.X"}

# OCI label on the running container matches
docker inspect viator-web-1 \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
# → 0.1.X

# Worker is on the same version (it's the same image, different command)
docker inspect viator-worker-1 \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
```

If any of these show the old version, the `up -d` didn't recreate the
container — usually because compose decided "no changes needed" when
the image tag didn't actually shift. Force-recreate:
`docker compose up -d --force-recreate web worker`.

**2. Browser-side: hard-refresh required**

```
Ctrl+Shift+R   (or Cmd+Shift+R on Mac)
```

Without this, the cached JS bundle doesn't reload and new UI fields
(post-v0.1.21 `otp_timezone` dropdown, post-v0.1.23 `otp_build_heap`,
post-v0.1.24 `otp_api_timeout`, post-v0.1.20 rebuild panel) silently
don't appear. The version badge in the page header is the cheapest
sanity check — if it shows the new version, JS reloaded.

**3. Per-session config: explicitly save the new defaults**

Sessions don't auto-pick up new defaults — `worker.py` falls back to
the module-level default only when `session.config.<field>` is None.
After a release that adds a new config field:

- Expand the session in `/admin/sessions`
- Verify the new dropdown shows the expected default (e.g. `30s` for
  `otp_api_timeout` post-v0.1.24)
- **Click "Save config"** to persist the value into JSONB

Without saving, two operators looking at the UI see the same dropdown
value but one is "unset → falls back to default" and the other is
"explicitly saved" — and a future release that changes the default
will only affect the unsaved one. **Always Save explicitly.**

**4. Running OTP serving containers don't auto-pick-up router-config
changes**

The orphan `otp-<sid>-1` containers from previous Promotes keep running
with whatever `router-config.json` they loaded at JVM startup. New
defaults / per-session knobs in v0.1.21+ only take effect after either:

- **Full path**: Rebuild graph + Promote (regenerates router-config,
  recreates the OTP container) — ~30 min for a France-wide multi-NAP
  session.
- **Fast path**: edit `router-config.json` in place + `docker restart
  viator-otp-<sid>-1` — see §6.8. Doesn't survive next Promote.

**5. Smoke-test a journey search**

The integration test for "everything's wired up". For a France-anchored
session:

- Paris GdL → Lyon Part-Dieu (short-range, hits SNCF TGV directly)
- Paris GdL → Marseille St-Charles (long-range, exercises
  `apiProcessingTimeout` budget)
- For multi-tz sessions: Paris GdN → London St Pancras (Eurostar,
  exercises `transitModelTimeZone`)

If any of these return `0 trips in Xms (timeout)`, jump to §6.7.
If they return `No itineraries found.` without a timeout, suspect data
quality (see also §8 v0.1.20's "service window" caveat).

**6. Browser DevTools console clean**

`F12` → Console tab. **No red errors.** Specific things that have
broken at various releases and are worth verifying still work:

- `escHTML is not defined` (v0.1.16 fix) — NAP catalogue dropdown
- `Uncaught (in promise) ReferenceError` of any flavour
- Any 4xx/5xx in the Network tab during page load (other than the
  expected 404 on `/static/branding/sentry-logo.svg` which we don't
  ship)

A clean console + filled provider status pills (v0.1.19) + populated
"Current build" card (v0.1.20) means the v0.1.X+ feature stack is
working end-to-end.

**7. Per-session OTP containers all running** *(audit-2026-05 incident
2026-05-07)*

The web/worker/nginx/postgres healthchecks above don't cover the
**per-session OTP containers** generated by the orchestrator — and a
deploy that recreates web/worker can leave per-session containers in
`Exited (143)` state without restarting them. Verify all serving
sessions actually have a running OTP process.

```bash
# Sessions the DB thinks are serving:
docker exec viator-web-1 \
  python -c "from app.worker import _list_serving_sessions; print(_list_serving_sessions())"
# → ['fr-rail', 'eu-nap-network', '2026-W19_2026-W31', ...]

# Containers actually running:
docker ps --filter "name=^viator-otp-" --format "{{.Names}}\t{{.Status}}"
# Expected: one Up container per serving session, no Exited.
```

The two lists must match. If a session is "serving" in the DB but its
container is missing or exited:

- **Container exists but Exited** (e.g. `Exited (143)` from a previous
  SIGTERM during a deploy): `cd /opt/viator/docker && sudo docker
  compose up -d` — restarts any defined-but-stopped service.
  The worker's orphan-cleanup pass (post-audit-2026-05 #25) also picks
  these up on the next reload tick, but `compose up -d` is faster.

- **Container doesn't exist at all**: re-promote the session from the
  admin UI. The orchestrator regenerates the compose entry and the
  worker spawns the container; OTP loads the existing graph from disk
  in ~90s without rebuilding. The graph file lives in the `viator_graphs`
  named volume and survives container deletion.

If you see *Exited* containers for sessions that have been **deleted**
in the UI, those are the orphan-cleanup gap from audit-2026-05 #25.
Pre-fix workaround: `docker rm <container>` manually. Post-fix
(merged): the worker's reload tick reaps them automatically.

### 6.12 Upgrading past the non-root-container migration

Post-audit-2026-05 (P0 #1), both `viator-web` and `viator-otp` images run
as UID/GID `1000:1000` instead of root. Existing deployments need a
one-time host-side migration:

**1. Set `DOCKER_GID` in `.env`**

The worker container needs a supplementary group matching the host's
`docker` group GID (so its non-root user can read `/var/run/docker.sock`):

```bash
ssh otpadmin@vmi3259514.contaboserver.net
cd /opt/viator/docker
DOCKER_GID="$(getent group docker | cut -d: -f3)"
echo "DOCKER_GID=$DOCKER_GID" | sudo tee -a .env
```

If you skip this, `docker compose run otp-build` from the worker fails
with `permission denied while trying to connect to the Docker daemon
socket`.

**2. Chown the `./generated/` bind mount to UID 1000**

Named volumes (`inbox`, `graphs`, `pgdata`) inherit ownership from the
image's pre-created mountpoints — no operator action needed. The
`./generated/` host bind mount is the exception and must be made
writable by UID 1000 on the host:

```bash
sudo chown -R 1000:1000 /opt/viator/docker/generated
```

If you skip this, the orchestrator's writes to
`generated/docker-compose.sessions.yml` (and per-session nginx fragments)
will fail with `Permission denied`. Symptom: sessions stick in
`provisioning` state and the worker log shows `OSError: [Errno 13]`.

**3. Recreate containers**

```bash
sudo docker compose pull web worker
sudo docker compose up -d --force-recreate web worker
```

**4. Verify**

```bash
# Web + worker should both run as UID 1000.
docker exec viator-web-1    id
docker exec viator-worker-1 id
# → uid=1000(appuser) gid=1000(appuser) groups=1000(appuser),<DOCKER_GID>(docker)
#                                                            ^^^^^^^^^^^^
#                                          worker only — appears via group_add

# OTP per-session containers (when running):
docker exec viator-otp-<sid>-1 id
# → uid=1000(appuser) gid=1000(appuser)
```

**5. If something breaks**

The audit-tracking entry for this work is `audit-2026-05.md` P0 #1.
Per-component fallback to root is **not** the right rollback —
re-introducing root in containers would re-open the security gap the
audit closed. If you hit a permission error not covered above, add it
to the audit doc's tracking table and triage from there.

For all other audit findings and the prioritised action plan, see
[`audit-2026-05.md`](audit-2026-05.md).

### 6.13 Journey search says "date outside the loaded timetable"

Since #338 the timing strip of `/journey` reads, for example,
`eu19-transit-motis: 0 trips in 54ms (date outside the loaded timetable (loaded: 2026-10-01 00:00 to 2026-12-14 00:00 UTC))`
instead of `(error)`. The session's engine refused the date: its loaded
timetable does not cover it. This is not a fault of the session, and ÖBB
HAFAS, shown beside it, can still answer, because it is not limited to a
loaded feed.

- **MOTIS** sessions refuse with HTTP 400 and name the window they have
  loaded (UTC, end excluded); VIATOR shows it. The execution keeps status
  `error` in the database, with the sentence in `error_message`.
- **OTP** sessions answer `OUTSIDE_SERVICE_PERIOD` and name no window, so
  the strip says only "date outside the loaded timetable". The execution
  keeps status `no_route`.

What to do: search a date inside the window, or, if the window is too
short or too old, refresh the session's feeds and rebuild it. The form
warns before searching when the chosen date is in the past, since a
session's timetable usually starts around the day it was built.

**MOTIS geocoder lines in the web log.** The station fields of `/journey`
also ask the geocoder of every serving MOTIS session a search asks (those
in the fanout whose engine is not started on demand, at most six), and
propose its stops, addresses and places; a search from an address is routed
by its position. A call that a newer keystroke, a pick or leaving the field
supersedes is aborted by the page and logged at INFO as
`MOTIS geocoder calls ended: reason=superseded`, then one
`MOTIS geocoder call for session <sid> ended: reason=cancelled` a session. A real
failure stays a WARNING with a reason word and the exception's type, e.g.
`MOTIS geocoder unreachable for session <sid>: reason=timeout (ReadTimeout)`
(`timeout` is the 1.5 s budget, `connect` a refused or unresolved
connection, `network` another transport error). Neither line carries the
typed text, nor do httpx's request lines or the uvicorn access line of
`/api/geocode` (§5.4, "What the logs leave out on purpose").

---

### 6.14 A large feed refresh fails with "peer closed connection"

Symptom (feed-status panel, **Last result**): `skipped` with
`download failed: peer closed connection without sending complete message
body (received N bytes, expected M)`, on a big national archive (the DB
NeTEx, about 2 GB), at about the same N on every refresh. The previous
file stays in the slot, so the session keeps an ageing timetable.

Since this release a body cut part way is **resumed** instead of
downloaded again from byte 0 (`app/feed_fetch.py`):

- VIATOR keeps the bytes it has and asks for the rest with
  `Range: bytes=<received>-`, under `If-Range` naming the file's ETag (or,
  when the ETag is weak or missing, its Last-Modified, only if that is at
  least one second before the answer's `Date`). If the file changed
  on the server meanwhile, the server sends the new file whole and VIATOR
  starts again from byte 0: bytes of two versions are never put together.
- A resume is used only when the server can do it: no
  `Accept-Ranges: none`, an ETag or Last-Modified, a known size
  (`Content-Length`), and a body that is not content-encoded (feed
  downloads ask for `Accept-Encoding: identity`, or for gzip only when the
  server refuses that, §6.15). Otherwise,
  and when the server answers a range request with anything but a `206`
  that continues the file exactly (same start, same total size), the
  download starts again from byte 0, at most twice, as before.
- Up to **8 resumes** per download (waits 2, 5, 10, 20, then 30 s), given
  up after **2 resumes in a row that bring no new byte**. A busy answer
  (429 or 5xx) to a resume is not counted as one: the bytes are kept and
  the same range asked again after 10, 30, 60, 120 and 120 s, then the
  download gives up (`server still busy after 5 waits`). Each request
  keeps the usual 600 s timeouts; there is no other time limit.
- The file must end at exactly the announced size; its sha256 is that of
  the whole file. A server sending more than it announced is refused
  (`size mismatch`). Every refusal leaves the previous file in the slot.
- **Last result** then reads `fetched · … · resumed 2 times`. A failure
  says why it stopped, for example `…; no progress in 2 resume attempts in
  a row, stopped at byte N of M (resumed 2 times)`. The `web` log has one
  line per resume, `fetch resume 1 from byte N of M after
  RemoteProtocolError` (never the URL).

What to do when it still fails: if the reason says `no progress`, the
server stops at the same byte even on a range request; try later, or
upload the file by hand (Upload source). If every attempt restarts from
byte 0 (`fetch resume refused (…)` or `fetch retry` lines, no `fetch
resume` line), the server does not offer ranges for that file.

### 6.15 A feed refresh failed with "HTTP 406 Not Acceptable"

Symptom (feed-status panel, **Last result**; from the release that
brought resumed downloads, §6.14, until this fix): `skipped` with
`download failed: HTTP 406 Not Acceptable`, on a feed that used to
download fine. Seen on the Finnish rail GTFS (Fintraffic Digitraffic).

What it meant: to be able to resume a cut download, VIATOR asks for the
file's own bytes (`Accept-Encoding: identity`). A few servers refuse to
send anything not compressed in transit and answer `406`.

It is now handled (`app/feed_fetch.py`):

- On a `406` to a download request, VIATOR asks once more, from byte 0,
  with `Accept-Encoding: gzip`; the file is checked as usual (format
  check, conditional GET, same-sha256 "unchanged"). The switch uses
  neither a retry nor a resume. A `406` to a resume (range) request is
  not a switch: that server already sent the file's own bytes, so the
  download starts again from byte 0 as for any refused range.
- Such a download is never resumed (its byte count is not an offset into
  the file): a cut starts it again from byte 0, at most twice, as before
  resumes existed. A gzip body that ends before its gzip trailer counts as
  a cut.
- VIATOR unpacks the gzip body itself, 1 MiB at a time, so memory stays
  small whatever the body packs. The unpacked bytes are stopped at
  160 GiB (`CODED_MAX_BYTES`, the station extractor's own limit for one
  unpacked member): `the gzip body unpacks to more than … bytes`; and,
  past the first 64 MiB, at 200 times the packed bytes read (the
  extractor's ratio limit): `the gzip body unpacks to more than 200 times
  its packed size`. As for a plain body sent without a size, nothing else
  bounds the disk.
- Only a single gzip coding is unpacked. A compression VIATOR does not
  unpack (`deflate`, `br`, `zstd`, `compress`, `x-gzip`, `x-compress`, or
  gzip twice, on one header line or several) is refused before its body
  is read: `unsupported content coding 'gzip, gzip' (only a single gzip is
  unpacked)`. VIATOR never asks for those; a server sending one unasked is
  misbehaving. Any other value (`none`, `binary`, `UTF-8`…) names no
  compression: the bytes are kept as sent, as before, and the format check
  judges them.
- Redirects are followed by VIATOR itself, one hop at a time, at most 10
  (`more than 10 redirects`). A redirect's own body is never read, so it
  cannot weigh on memory. `Authorization` is not sent on to another host,
  the SSRF guard checks every hop of a NAP task, and a resume or a
  conditional GET goes through the redirect as before; the fetch state
  keeps the URL the provider names.
- The fetch state remembers it **per URL** (`content_coding: gzip`), so
  later refreshes of the same URL ask in gzip at once, without the wasted
  `406`. It is reset when the URL changes (a resolver that builds a new
  dated URL for each file costs one `406` per new URL), when a file is
  uploaded by hand into that slot (the upload clears the slot's fetch
  state), or when the fetch-state file under `inbox/<sid>/_fetch_state/`
  is deleted; the next refresh then finds it again with one `406`. If a
  remembered server later refuses gzip but serves identity, VIATOR
  switches back the same way and forgets it.
- The `web` log has one line for the switch, `fetch: server refused
  Accept-Encoding identity (HTTP 406), asking for gzip from byte 0`
  (never the URL).

If it still fails with `download failed: HTTP 406 Not Acceptable (refused
with Accept-Encoding identity and gzip)`, the server refuses both: the
cause is elsewhere (another header it wants, or it blocks the address);
upload the file by hand (Upload source) and check the provider's terms.

### 6.16 A refresh "stopped by an unexpected error (timeouterror)" after one task

Symptom (19 Oct, a session of about a hundred feeds): the progress block
(§5.7) said **Stopped by an unexpected error (timeouterror) … 1 / 104 done,
103 not reached**; the `web` log showed dozens of `GET /api/sessions` from
one browser within seconds, many answering 500 with `QueuePool limit of size
5 overflow 10 reached`, then the refresh's own 500 with the same error.

Cause: the Sessions page sent one `GET /api/sessions` per provider card
(each card carries the hidden "From session" picker of the cross-border
source), which took every connection of the database pool; and one task's
unexpected error (that pool timeout, in a NAP lookup) ended the whole
refresh.

Fix (the release after v0.1.44.33): the page sends one request however many
cards ask, only for the **Cross-border filter** cards, and asks again after a
failure or a saved configuration; `GET /api/sessions` hands its connection
back before it builds its answer. An unexpected error in one task (download,
NAP lookup, cross-border filter, the cascade into other sessions) skips that
task only: **Last result** says `unexpected error (<Type>); see the web log`
(the type only, never the error's text), the `web` log has one ERROR line
`refresh.task_failed_unexpectedly key=… type=…`, and the refresh goes on to
**Finished**. A file stored whose rebuild could not be queued says `stored,
but no rebuild was queued (<Type>); start a rebuild by hand`.

What to do: read the ERROR line and the lines just before it (a `QueuePool
limit` means the pool was full again: look for what else was asking), then
refresh that feed with its card's **Refresh**. The pool size was not
changed.

### 6.17 A provider's feed is read twice after a format switch (issue #381)

Symptom (20 Oct): after a provider was switched from NeTEx to GTFS (or the
reverse), the next build's input list showed `<id>.zip` twice, once under
GTFS and once under NeTEx, for a single provider; the same trains can then
appear twice.

Cause: both formats name the file `<id>.zip`; only the folder differs
(`gtfs/` or `netex/`). The orphan sweep compared the name only, so the file
of the old format stayed, and every build reads both folders.

Fix (the release after v0.1.44.33): the sweep compares the folder with the
name. **A format switch now quarantines the old file**:

- **Refresh providers** renames, at its end, every `*.zip` of `gtfs/` and
  `netex/` that is not a current provider's file in its current format. It
  reads the configuration stored at that moment, so a switch saved (and its
  new file uploaded) while the refresh was downloading keeps its new file.
- A **save of the session's configuration** that changes it renames, once
  saved, the file bearing a provider's name in the other format's folder
  (`netex/<id>.zip` for a GTFS provider, and the reverse). The renames are
  recorded in a second audit row, `session.format_switch.quarantined`, after
  the save's own `session.updated`. A refused save renames nothing.
- The file becomes `<id>.zip.orphaned`; when that name is already taken by
  an earlier orphan, `<id>.zip.<UTC time>.orphaned`, so nothing is ever
  overwritten. Rename it back (drop the suffix) to undo. Admin → Storage
  lists every form.
- A removed provider's file still waits for the next refresh, as before. A
  provider list that cannot be read now renames nothing (before, it renamed
  every feed).
- A **Cross-border filter (derived)** provider's file is always GTFS
  (`gtfs/<id>.zip`), whatever format its card shows: the filter reads and
  writes GTFS only. A save refuses another format for a new derived provider;
  one saved before keeps working. When the national provider it reads moves
  to NeTEx, its refresh says "source provider … is not GTFS"; its earlier
  GTFS output stays in place until it is refreshed or removed.

**After switching a provider's format, refresh that provider (its card's
Refresh, or upload its file) before rebuilding.** A save fetches nothing: a
build started in between runs without that provider. A save made while a
build is running can rename a file that build is about to read; that build
fails, and you run it again.

What to do after the deploy: a stale `<id>.zip` left from before the release
is quarantined by one **Refresh providers**, or by hand as issue #381 says
(inside the container that holds the inbox:
`mv /data/inbox/<sid>/netex/<id>.zip /data/inbox/<sid>/netex/<id>.zip.orphaned`).
A save that changes the configuration also renames it, when the file bears a
current provider's name in the other folder; a save that changes nothing, or
a provider no longer in the session, leaves it. Then rebuild the session.

### 6.18 A coverage run ended "failed" after a restart of web (issue #392)

Symptom (21 and 22 Oct): a long coverage run (single session, both
directions) shows **failed** on the coverage page after hours of progress;
its summary carries `orphaned_by_restart: true`. `docker inspect
viator-web-1` shows a recent `StartedAt` while the container was not
recreated. On 22 Oct the `web` log showed the health checks (every 30 s)
coming 39–47 s apart in the minutes before the restart, i.e. each check took
9–17 s against its 10 s limit. Who sent the restart is still being
investigated in issue #392.

Cause: a coverage run runs **inside the web process**, on the same loop that
answers every page and the health check. Its database work (for each pair,
about 550 short queries to record the trips) ran on that loop, so while
several pairs finished together web answered nothing for seconds. A web that
stalls like this can be restarted, and any restart of web ends the run.

Fix (the release after v0.1.44.35): the run does its database work in two
threads of its own and its final step (counts, optional ÖBB check) on a loop
of its own; the health check needs no thread and no database. Measured on a
test run: health answers within about 0.1 s during the run (2–3 s before).
Results, counts and **Stop** behave as before. When web starts and finds runs
that a restart interrupted, its log says which, with one WARNING:

```bash
docker compose -p viator logs web | grep orphans_marked_failed
# network_coverage.orphans_marked_failed count=1 run_ids=['…'] hint='web restarted while …'
```

What you see now, and what to do:

- **Superseded by §6.19**: runs now execute in the worker and resume after a
  restart, and web no longer marks runs failed at startup (the WARNING above
  is gone). A run already marked **failed** with `orphaned_by_restart` stays
  so: start it again from the coverage page.
- To find what restarted web: the WARNING's time is the restart; then
  `docker inspect viator-web-1` (`StartedAt`), the Docker journal at that
  time (`journalctl -u docker --since …`: `stopping restart-manager`,
  `failed to exit within 10s`), and `docker logs viator-autoheal-1`.
  A stop of web while a run is in progress (including its last step) still
  ends with Docker forcing it after 10 s, as before: web waits for the run,
  which does not end by itself. So `failed to exit within 10s` is expected
  for any stop of web during a run; it does not tell who stopped it.
- The health check, its timeout and retries and the autoheal label are
  unchanged.

### 6.19 Coverage runs run in the worker and resume after a restart (issue #392)

Since this release a coverage run no longer runs in web. **Run coverage**
creates the run and returns; the worker (`viator-worker-1`) picks it up within
about 10 s and runs it. A restart of web (deploy, autoheal, manual) does not
touch it. A restart of the worker pauses it, and it continues where it
stopped: the pairs already in the matrix are not asked again, and the counts
stay exact.

What the coverage page shows, in the status pill:

| Pill | Meaning | What to do |
|---|---|---|
| **queued** | Created, waiting for the worker (one run at a time by default; a second run waits for the first) | Nothing. **Stop** cancels it at once |
| **running** | The worker is running it | **Stop** ends it after the pairs in flight, as before |
| **stopping** | Stop clicked; the worker ends it within a few seconds | Wait for **cancelled** |
| **verifying** | Every pair is done; the worker is asking ÖBB about each cell ("Verify externally", §6.21). The page shows how far it is and the time left; the cells fill in as the answers come | Nothing: the run completes when the check ends. Stop does not interrupt the check |
| **resuming** | The worker stopped (a deploy, a restart, a crash) and no worker holds the run yet. The cells stay; "resumed N×" counts the resumes | Nothing after a deploy: it continues once the new worker runs (about 10 s after it starts; about 3 min if the worker was killed). If it lasts longer, see below. **Stop** cancels it at once (no worker needed) |
| **failed · resumed N× · *reason*** | The run failed; the page says why (hover for the whole text): the resume limit, an error in the pair loop, a run that ended without a result | See below |

During a deploy (§5.1) you therefore see the run go **running → resuming →
running**, with the cell count going on from where it was. The run's summary
in the database lists its resumes (`summary.resumes`: when, of which kind,
which worker it replaced, how many pairs were done; `crash_resume_count` and
`release_resume_count` count each kind):

```sql
SELECT status, resume_count, summary->'crash_resume_count' AS crashes,
       summary->'release_resume_count' AS releases, summary->>'failure_reason' AS reason,
       summary->'resumes' AS resumes
FROM network_coverage_runs ORDER BY started_at DESC LIMIT 5;
```

Two kinds of resume: a **release** resume follows a graceful worker stop (a
deploy, `docker compose restart worker`): the worker hands the run back at
SIGTERM. A **crash** resume follows a worker that stopped without handing it
back (killed, out of memory, crashed), once its heartbeat is 3 minutes old.
Only crash resumes count toward `COVERAGE_MAX_RESUMES`. A database outage
while the run starts or while it writes a pair is retried for a few seconds;
past that the worker leaves the run for a crash resume rather than failing
it, and a pair whose write never succeeded is asked again at that resume (the
run is completed only when every pair has its result).

**A run that stays "resuming"** has no worker: check `docker compose -p viator
ps worker` and `docker compose -p viator logs worker | grep coverage_executor`
(`claimed`, `resumed`, `released`, `poll_failed`, `heartbeat_failed`). The
Prometheus alert `CoverageRunHeartbeatStale` fires after 15 min of this, and
`CoverageRunNotClaimed` when a queued run waits 15 min while none runs (no
notification channel is configured yet: see them at `/prometheus/alerts`).

**A run that ends failed with `resume_limit_reached`**: its worker stopped
without handing it back more than `COVERAGE_MAX_RESUMES` times (default 5)
during the run, so it was not resumed again. The page shows the reason, with
the pairs still missing and the last interruption when there was one. Look at
the worker log at the times in `summary.resumes` (an out-of-memory kill, a
crash loop, a database outage), fix that, and start the run again.

**A run that ends failed with "N pairs still had no result row"** (a change
of behaviour since issue #392): one or more pairs could not be written, for a
reason that is not a passing database outage (a data error on that pair's
row, say), so a retry does not help. Before #392 such a run ended
**completed** with those cells silently missing from the matrix. Now a run is
completed only when every pair has its result, so the owner sees:

- once all the other pairs are done, the run stays **running** with its cell
  count stuck short of the total for about 3 minutes (its worker has let it
  go and stopped its heartbeat), may show **resuming** for a few seconds, then
  is taken again by a crash resume that asks only the missing pairs, and so
  on;
- after `COVERAGE_MAX_RESUMES` (default 5) of these, so about 20 minutes
  later, **failed · resumed N× · *reason***, where the reason says how many
  pairs still had no result row and gives the last interruption (*"N pairs have
  no result row yet"*). The cells that were written stay on the page and in
  the export.

What to do: find the pair in the worker log, `docker compose -p viator logs
worker | grep -A 40 "result write failed"`. Each matching line names the run
and the pair (`origin→dest`); the traceback below it ends with the database
error, on its last line. Fix the cause (usually the
hub's data, under **Manage hubs** on the coverage page), then start a new
run. Raising `COVERAGE_MAX_RESUMES` does not help: the same pair fails at
every resume.

Two settings in **Admin → Configuration → Network coverage matrix**, read by
the worker every 10 s: `COVERAGE_MAX_CONCURRENT_RUNS` (default 1: how many
runs run at once; more runs share the engines) and `COVERAGE_MAX_RESUMES`
(default 5, crash resumes only). The other coverage settings are frozen for
a run at its start and stay frozen across resumes.

To stop a run by hand (no web page), `UPDATE network_coverage_runs SET
cancel_requested_at = now() WHERE status = 'running';` does what **Stop**
does. Killing the worker no longer stops a run: it resumes.

### 6.20 The AT NAP login fails with "unable to get local issuer certificate" (issue #407)

Symptom (24 Oct refresh; the ÖBB NeTEx provider skipped, or **Test login**
on /credentials): `credential 'AT NAP credential': login request to
https://user.mobilitaetsverbuende.at/auth/realms/dbp-public/protocol/openid-connect/token
failed: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable
to get local issuer certificate`.

Cause (server side): `user.mobilitaetsverbuende.at` sends its leaf
certificate (`*.mobilitaetsverbuende.at`, issued by "Go Daddy Secure
Certificate Authority - G2") **without** that intermediate certificate.
`openssl s_client -connect user.mobilitaetsverbuende.at:443 -servername
user.mobilitaetsverbuende.at` shows a single certificate and `Verify return
code: 21 (unable to verify the first certificate)`. A browser fetches the
missing intermediate through the certificate's AIA link; Python and httpx
do not. certifi is not at fault. It is reported to Mobilitätsverbünde
Österreich.

Workaround in VIATOR (`app/tls_contexts.py`), verification never weakened:

- `app/data/tls/extra-intermediates.pem` holds the public GoDaddy G2
  intermediate, from GoDaddy's repository
  (`https://certs.godaddy.com/repository/gdig2.crt`), SHA-256
  `97:3A:41:27:6F:FD:01:E0:27:A2:AA:D4:9E:34:C3:78:46:D3:E9:76:FF:6A:62:0B:67:12:E3:38:32:04:1A:A6`,
  valid until 2031-05-03 07:00 UTC (also in NOTICE). The owner downloaded it on the server
  (the DER file, converted to PEM with openssl); `openssl verify` against certifi's roots: OK.
- For the hosts of `INTERMEDIATE_HOSTS` only — `user.mobilitaetsverbuende.at`
  (login) and `data.mobilitaetsverbuende.at` (dataset lookup and download)
  — the TLS context is httpx's default (certifi's roots) plus that
  intermediate. The chain must still end at certifi's "Go Daddy Root
  Certificate Authority - G2" (partial chains are refused) and the host
  name is still checked. Every other host keeps the default context; the
  process-wide trust store is unchanged.
- It applies to the credential login (feed refresh and **Test login**), the
  feed downloads and NAP lookups of a refresh, and NAP catalogue imports
  (`httpx.AsyncClient(..., mounts=tls_contexts.tls_mounts())`). A test fails
  if any code adds `verify=False`.
- `web` logs `tls.extra_intermediate_expiring …` at startup, and daily at
  03:30 UTC from its scheduler, once the bundled certificate is within 60
  days of its expiry. Replace the file then (and
  the fingerprint pinned in `tests/unit/test_tls_contexts.py`).

**After a deploy**: on /credentials, run **Test login** on the AT NAP
credential; it should answer `login OK — token valid for … s`. That is the
first check of VIATOR's own TLS code against the real server (the fix was
verified there with `openssl s_client`).

Every refresh client loads the PEM file (`tls_mounts()`), so moving or
dropping it breaks all refreshes, not only the AT ones.

**Removing it**: once `openssl s_client` above answers `Verify return code:
0 (ok)` for both hosts, the server sends its full chain. Remove the hosts
from `INTERMEDIATE_HOSTS` (and, when the list is empty, the PEM file, its
NOTICE entry and the helper's call sites).

If another host shows the same error, check it the same way; add it to
`INTERMEDIATE_HOSTS` (and its issuing intermediate to the PEM file, from
the CA's own repository) only when the server is confirmed to omit the
intermediate.

### 6.21 The ÖBB check of a coverage run ("Verify externally"): how long, what the page shows

With **Verify externally on completion** ticked, once every pair is done the
worker asks ÖBB HAFAS about **every** cell but the skipped ones (since
PR-196a; it was only the failed cells before), so the alignment heatmap can
score every cell. It asks two cells at a time with a half-second pause, about
**one cell a second**: roughly 1–2 h more per 3 600 pairs, so a full eu19
matrix of 12 882 pairs takes 4 to 7 hours after its last pair. (The checkbox
used to promise "~1–5 min": that was true only of the failed cells of a small
run.) **Since `COVERAGE_VERIFY_MAX_PAGES` (§6.30)** a cell whose VIATOR
journeys run later than ÖBB's first 5 connections asks ÖBB up to 3 pages, each
one request more and the same half-second pause: these figures are those of one
page a cell, and the check now takes longer (an estimate from run 4700065d's
figures, not yet measured: about half as long again with the default of 3).

What the page shows meanwhile:

- the status pill reads **verifying** (§6.19);
- under the run's summary: *Checking every cell with ÖBB HAFAS: N of M cells
  (P %) · started … · about … left*, with a bar. The time left is measured on
  the current attempt's pace and reads *measuring* for its first minute; the
  run list shows *ÖBB N/M* and the same bar;
- the cells fill in as the answers come: each answer is saved on its cell
  within about 5 s (every 25 answers or 5 s, whichever first), so the
  alignment heatmap and the cell modal show it while the check runs. A cell
  not asked yet says so in the modal (*ÖBB not asked yet for this cell*),
  instead of *no itineraries found*, which read as ÖBB having no route;
- once completed: *ÖBB check: M cells in …*.

**A deploy during the check** (or any worker restart) pauses it (**resuming**,
*ÖBB check paused at N of M*), and the new worker goes on with the cells left:
the answers saved stay, and only the cells without one are asked again (at
most the last few seconds' answers, not yet saved, are asked twice). Before
this release nothing was saved until the last cell, so a restart started the
check again from zero, and a run could look stuck at 100 % of its pairs for
hours. **The deploy that ships this change** restarts any check under way from
zero one last time, since the old code had saved none of its answers: let
such a run complete first if its answers matter.

**Stop does not interrupt the check** (the completion phase always completes,
§6.19), and the pill stays **verifying** after a Stop click. To end a check
early, cancel the run by SQL: `UPDATE network_coverage_runs SET status =
'cancelled' WHERE id = '<run id>';`. The worker stops asking ÖBB within
about 5 s, keeps the cancel, and the answers already saved stay on the cells.

Following it in the worker log: one `hafas.trip_search.request` line per page
asked (one to `COVERAGE_VERIFY_MAX_PAGES` per cell, §6.30), and every 500
saved answers `external-verify progress run=… done=… total=…`, which counts
cells:

```bash
docker compose -p viator logs worker --since 10m | grep -c hafas.trip_search.request
docker compose -p viator logs worker | grep "external-verify"
```

About 300–600 requests in 10 minutes is the normal pace (one page a cell gave
as many cells; with later pages, fewer cells for the same count). A *progress write
failed* warning (the database briefly away) loses nothing: those answers go
with the next write, and the final commit writes every answer anyway.

### 6.22 A NeTEx feed's trains are missing from a MOTIS graph: no time zone

Symptom (28 Oct, eu19): no ÖBB train inside Austria (Graz Hbf → Salzburg Hbf
found only the ÖBB trains DB's German file carries), although the rebuild
succeeded and ÖBB's file was in the inbox and in MOTIS's `config.yml`.

Cause: MOTIS takes a NeTEx file's time zone from its
`FrameDefaults/DefaultLocale/TimeZone`, else from the feed's
`default_timezone` in `config.yml`. With neither it **drops the whole file**.
ÖBB's NAP file declares no zone in any of its 432 files, so MOTIS kept no ÖBB
stop. MOTIS writes that error (`ERROR:  not found in timezone database` in
2.11.2) to **`logs/tt.txt` in the build folder**, never to its console, so the
rebuild log did not show it.

Since this change:

- The build gives every NeTEx feed **its provider's country zone** (Country on
  the provider card: AT → Europe/Vienna). A file that declares its own zone
  keeps it. GTFS feeds are left alone: their zone is mandatory.
- The **end of the rebuild log** gives one line per NeTEx feed
  (`[viator] motis time zone: obb.zip → Europe/Vienna, …`, or `… gets no default
  (its provider declares no country)`), then MOTIS's errors:
  `[viator] motis import errors (logs/tt.txt): N` and the most frequent
  messages. After a rebuild, *no such line* means MOTIS dropped nothing.
- The Feed status panel's structure check warns **no time zone
  (FrameDefaults/DefaultLocale/TimeZone)** for such a file, at its next
  download.

So: give every NeTEx provider a **Country**, then rebuild.

**Then, the same day: most ÖBB trains were still missing.** With its zone,
MOTIS read ÖBB's stations but still dropped **247 of its 431 line files**, and
showed the trains it kept as trams without a name, for five forms valid in
NeTEx that MOTIS (2.11.2, and 2.11.4 too) does not read:

| MOTIS error in `logs/tt.txt` | Cause in the file | What the build copy now does |
|---|---|---|
| `utl::zip container size mismatch 7 vs 8` | a course has no passing time for some points of its pattern (it runs through them) | gives the course a pattern of its own with only its points; drops a course it cannot read (passing times out of order, fewer than two), with the meetings that name it, instead of the whole file |
| `"…" key "…" not found` | a pattern names a `Line` defined in another file of the zip | copies the Line in, with its operator, authority and category |
| `ankerl::unordered_dense::map::at(): key not found` | a station's `ParentSiteRef` names a site the file does not define | removes that reference |
| `"std::unique_ptr<bitset<512> >" key "…AvailabilityCondition…" not found` | a stay-seated meeting names a validity condition defined in the `ServiceFrame`, where MOTIS does not look | copies the condition into the file's `ServiceCalendarFrame` |
| *(no error)* every train shown as a **tram** with no line name | the train's pattern names no line (`RouteView/LineRef`), so MOTIS gives it an empty default line | gives the pattern its line: its route's, else the one its trains name, else the file's |

The end of the rebuild log says what was rewritten, for example
`[viator] netex for MOTIS: obb.zip rewritten (… courses given one of …
patterns without the points they skip, … lines copied from another file, …
dangling ParentSiteRef removed)`. The inbox keeps ÖBB's file as published
(OTP reads it as it is). A feed in SBB's layout (shared "base" files) is never
rewritten this way.

To read MOTIS's errors of the live build by hand:

```bash
docker compose -p viator exec worker sh -c 'grep ERROR /data/graphs/motis/<sid>/current/logs/tt.txt | sort | uniq -c | sort -rn | head'
```

To check whether a feed is in the graph, list the stops MOTIS holds around a
station, per feed (the dataset name is the inbox file's name, `obb`):

```bash
docker compose -p viator exec web python3 -c "import json,urllib.request; s=json.load(urllib.request.urlopen('http://motis-<sid>:8080/api/v6/map/stops?min=47.067,15.410&max=47.077,15.424')); print(sorted({x['stopId'].split('_')[0] for x in s}))"
```

`map/stops` lists only the stations some train serves: a feed whose stations
load but whose trains run on no day shows nothing there (see §6.23).

### 6.23 A NeTEx feed loads but no train runs: shared files and per-date calendars (NMBS)

Symptom (29 Oct, eu19): no Belgian train. MOTIS's `logs/tt.txt` showed one
error per NMBS line file (2 182). Once those were gone, MOTIS loaded Belgium's
2 959 stations but wrote **no train**, with no error at all.

Belgium's file (published by enRoute) has three features MOTIS 2.11 does not
read, all valid NeTEx:

| Cause in the file | What MOTIS does | What the build copy now does |
|---|---|---|
| the line files take their stations, operator and day types from two **shared files** without trains (`stops.xml`, `common.xml`) | resolves a reference only in the same file or in a *base file*, which it recognises by SBB's naming (`SCHWEIZ` and `_1_1_` in the name): every line file is dropped | renames the shared files `_1_1_SCHWEIZ_stops.xml`, `_1_1_SCHWEIZ_common.xml`, when a line file names a day type only they define |
| each day type gets an **operating period of zeros**, then **one assignment per date** (5 million in all) | keeps only a day type's first assignment, the empty period: every train runs on no day, silently | rebuilds each day type's dates into one `UicOperatingPeriod`, as for Slovenia |
| the calendar is **1.1 GB** | — | reads a calendar frame over 64 MB from a temporary file, in one pass, without loading it whole (peak 760 MB) |

The same pass applies the repairs of §6.22. On Belgium's file of 22 Oct it
also gave all 51 943 patterns their line and dropped 429 courses whose passing
times are not in the order of their pattern. The end of the rebuild log says:
`[viator] netex for MOTIS: nmbs.zip rewritten (5065213 day-type assignments
rewritten as 59838 UicOperatingPeriod (1 large calendar frames read from
disk); 2 shared files read as base files (stops.xml, common.xml); …)`.
**It takes about 10 minutes** for that file. It runs again only when the file
changes; otherwise the copy is reused.

**Mode and operator.** MOTIS reads a line's mode only from its
`TransportMode`, and a line's operator only from
`additionalOperators/OperatorRef`. The line's operator is what a train shows
when the train itself names none. Measured on 29 Oct across eu19's NeTEx
feeds:

| Feed | What MOTIS showed | What the build copy now does |
|---|---|---|
| NMBS: no `TransportMode` on any of its 2 182 lines | every train as **OTHER** (route type 1700) | gives the line `rail`, or `bus` when its short name is `BUS` (285 replacement-bus lines) |
| NMBS: no operator on its lines or its trains | no operator name | gives each line the file's only operator (NMBS/SNCB) |
| ÖBB: the operator only in the line's own `OperatorRef` (NeTEx's main operator field), and on few trains | no operator on three quarters of the departures | copies it into `additionalOperators`, where MOTIS reads it |

SBB, SI-NAP, Trenitalia, Trenord and Italo also name the line's operator only
in its own `OperatorRef`. SBB's, SI-NAP's, Trenitalia's and Italo's trains
name it too, so they already showed it; the copy fills in the line's for them
as well.

**Trenord** was missing from eu19 altogether: its zip is one file, and 1 384
of its 16 911 courses name points that are not in their pattern, so MOTIS
dropped the whole file (`utl::zip container size mismatch`). The course
repair of §6.22 drops those 1 384 and keeps the other 15 527.

**Slovenia (SI-NAP)** showed every train as a **tram** with no line name: its
patterns name no line, as ÖBB's did (§6.22), but its national file (about
495 MB) was over the size the copy repairs, then 256 MB. Since 29 Oct that
size is 512 MB, which also covers Trenitalia's file (about 426 MB).

An operator is added only when MOTIS will find it, in the same file or in a
base file, because MOTIS drops the whole file on an operator it cannot find.
**A base file itself names only its own operators** (since 29 Nov 2026):
MOTIS reads the base files one by one, each seeing only those read before
it, in an order their names do not fix, and a base file it cannot read stops
the whole import (below). On 27 Nov NMBS's export added 15 files holding one
Line and no train (`line-gr:nmbssncb:132.xml`, …); read as base files beside
`common.xml`, which defines NMBS's only operator, their Lines had been given
that operator, and the eu19 rebuild failed with
`"…netex::operätor" key "nmbssncb" not found` and `motis import failed:
exit 1`. No train runs on those Lines; the line files still get the operator
of `common.xml`. The next rebuild makes the NMBS copy again (converter
version 7), nothing to delete by hand.
A file over 512 MB inside a feed's zip is not repaired, and a feed with base
files of its own (SBB) is never rewritten.

NMBS gives no train numbers, so its trains show number 0.

A base file that MOTIS cannot parse **stops the whole import**
(`failed to parse base` in `logs/tt.txt`, and the rebuild fails, so the graph
being served stays). That is why a shared file is renamed only when line files
depend on it for their day types. If that happens, the error names the file:
take that feed out of the session, rebuild, and look at the file with the
structure check.

### 6.24 A GTFS feed loads but serves no station: padded fields (Renfe Cercanías)

Symptom (29 Oct, eu19): no Renfe Cercanías train, and none of its stations
in MOTIS, although the file was valid for 28 Oct – 26 Nov (140 000 trips) and
MOTIS loaded it without an error.

Cause: Renfe pads every line of every file with spaces, to about 150
characters. MOTIS matches GTFS column names and ids exactly and trims
nothing:
- `calendar.txt`'s header ends in `end_date` followed by spaces, so MOTIS
  finds no `end_date` column and no service runs on any day;
- `routes.txt` gives `10T0001C1  ` where `trips.txt` names `10T0001C1`, so
  no trip finds its route.

Since this change the build gives MOTIS a **trimmed copy** of such a zip
(`graphs/motis/<sid>/_gtfs/`, `app/gtfs_motis_clean.py`): every field of a
padded file loses the spaces around it, other files are copied as they are.
A file counts as padded when one of its first 20 rows is. The end of the
rebuild log says `[viator] gtfs for MOTIS: renfe-cerc.zip rewritten (…
padded fields trimmed in 7 files …)`. The inbox keeps Renfe's file as
published (OTP reads it).

The same copy gives a **time to change where the feed publishes none**
(`app/gtfs_change_times.py`): four minutes, MOTIS's own two and two to spare.
A published time is never changed. Nearly every GTFS feed is copied for this;
the log counts in one line those copied for nothing else: `[viator] gtfs for
MOTIS: <n> feeds rewritten only to give 4 min to change at the <n> stops where they
publish no time`. The copies take about as much disk as the feeds.

**SNCF publishes its times apart** from its feed (`app/sncf_change_times.py`). Put the file's address
in the **MCT URL** of the SNCF provider, refresh it, then rebuild:

```text
https://eu.ftp.opendatasoft.com/sncf/prr/temps_correspondance/INFOTRAINS_Export_IDH.zip
```

- SNCF's line of the rebuild log then ends `SNCF's own times at <n> stops and between <m> pairs of
  stops`. Without it the file is missing: SNCF's stops have the four minutes.
- `SNCF's times to change cannot be read` means SNCF changed its file: the build goes on with four
  minutes.
- A session holds one such file, whichever provider names it: name it once, and SNCF's only.
- A newer file has SNCF's copy alone made again at the next build.
- MOTIS cannot hold every time (15 minutes and more, changes not allowed): the Journey page shows in
  red the changes it proposes under SNCF's time. Why: `docs/multimodal-sessions-design.md` §5.

**A feed whose dates are over** also serves no station, silently. Corsica's
second feed (`collectivitdec-2`) covered 3–9 March 2026 only. Nothing in
VIATOR can fix that: ask the provider, or take the feed out of the session.
To read a GTFS feed's dates:

```bash
docker compose -p viator exec -T worker python3 -c "import csv,io,sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); r=list(csv.DictReader(io.TextIOWrapper(z.open('calendar.txt'),'utf-8-sig'))); print(min(x['start_date'] for x in r), max(x['end_date'] for x in r))" /data/inbox/<sid>/gtfs/<feed>.zip
```

(no `calendar.txt`: read `calendar_dates.txt`'s `date` column instead.)

### 6.25 A plain rebuild runs beside the max-memory one: a refresh's rebuild

Symptom (30 Oct, eu19): after a refresh, the history shows two jobs, a plain
one `running` and the max-memory one the operator asked for `pending`; the
plain one had to be cancelled by hand. Both logs begin `queued at … — new
GTFS uploaded`: the refresh queued them, not the click.

Cause: a refresh stores its files one at a time and queues a rebuild with the
first new one. With `REBUILD_DEBOUNCE_SECONDS` at 60, the worker started that
job while the refresh was still storing files, so it built on half of them,
in normal mode. The next file found no pending job to join and queued a
second one, which the max-memory click upgraded.

Since this change:
- **No rebuild starts while a refresh of its session runs** (the whole
  session's, OSM's, or one provider's; `refresh_progress.running_for`). The
  job stays `pending`, takes every file the refresh stores and a max-memory
  click, and starts at the first tick after the refresh ends. Its log says
  `[viator] waiting for the session's refresh to end (<time>)`, once. A refresh
  whose process died holds nothing back after its 5-minute lease. Another
  session's jobs start as before.
- **"Always for this session"**, under the Max-memory rebuild box of the
  Rebuild section: every rebuild of the session runs in max-memory mode, the
  ones a refresh or an upload queues included (config `build_max_memory`,
  saved at once, true or false only). While it is on, the one-off box reads
  checked and is locked. Its jobs say `(max-memory: the session's setting)` in
  their log and carry the 🧠 max-memory badge. The worker also applies it to
  a job queued before it was turned on.

To see which jobs were held back and why:

```bash
docker compose -p viator exec -T postgres psql -U viator -d viator -c "SELECT created_at, started_at, status, max_memory, left(log, 120) FROM rebuild_jobs ORDER BY created_at DESC LIMIT 5;"
```

### 6.26 An Austrian railway has no train: the national rail file leaves it out (GKB)

Symptom (2 Nov, eu19): from Wien to a station of the Graz-Köflacher Bahn,
ÖBB HAFAS's fastest trips use GKB trains (operator *GKB - Graz-Köflacher Bahn
und Busbetrieb GmbH*, about 4 h, 2 to 5 legs). VIATOR finds none of them: it
detours with ÖBB trains and buses, 5 to 9 legs, 15 min to 3 h longer. The
rebuild log shows no ÖBB course dropped.

Cause: the Austrian file VIATOR reads (`obb.zip`, data set 67) holds only
ÖBB-Personenverkehr, Raaberbahn/GYSEV, Montafonerbahn, WESTbahn and the ÖGEG
heritage railways. Every other railway, and all local transport, is in its
regional authority's data set. The graph is right about the file it was
given.

To check whether a feed names an operator at all (here: `GKB` in eu19's
`obb.zip`; `0 of 431` on 2 Nov):

```bash
docker compose -p viator exec -T worker python3 -c "import glob,sys,zipfile; f=glob.glob('/data/inbox/'+sys.argv[1]+'/**/'+sys.argv[2], recursive=True)[0]; z=zipfile.ZipFile(f); print(f, sum(1 for m in z.namelist() if sys.argv[3].encode() in z.read(m)), 'of', len(z.namelist()), 'files name', sys.argv[3])" <sid> obb.zip GKB
```

`0 of N`: the operator is not in that file; find its regional data set.
More than 0: it is in the file, so look at the rebuild log's
`motis import errors` and §6.22 to §6.24.

Fix: add the region's data set as a new provider of the session (Styria, for
GKB: data set 60). The list of regional data sets and the provider settings
are in `docs/nap-feed-resolvers.md`, "Austria: the regional data sets". Then
search the same journey again.

### 6.27 Deploying canonical journey storage: recorded searches and coverage runs are deleted

The version with #303 PR 4a (`alembic` revision `20261104_1200_canonical_storage`) stores every
journey as a canonical journey. Its migration **deletes every recorded journey search and every
coverage run** (with their results and trips), as the owner decided on 4 Nov: the journey tests
and the coverage runs start again from scratch. Hubs, sessions, settings and users are kept.

Before deploying:

1. Stop every coverage run (Stop on the coverage page, or the SQL of §8 of `CLAUDE.md`): a run the
   worker holds would be deleted mid-run.
2. Download the HTML report of any run you want to keep: the report is the only copy left after
   the migration.

After deploying, start the coverage runs again. A rollback (§7) brings back the code and the old
columns, not the deleted rows.

### 6.28 Coverage scores since #304: the matching engine, and why a cell scored what it did

Since #304 the ÖBB check scores a cell with the journey matching engine
(`docs/journey-matching-engine-design.md`). The tiers and their colours are the same; what makes
a pair changed, so **scores of runs before and after are not comparable**: run again.

- **A pair** is the same train at both ends within ±2 min (`COVERAGE_MATCH_DEPARTURE_TOLERANCE_S`,
  `..._ARRIVAL_...`), with no station that conflicts and none the station data cannot compare
  (`COVERAGE_MATCH_UNRESOLVED_ENDPOINTS` = `reject`), and no different train number unless the
  leg is the same minute at both ends (`COVERAGE_MATCH_TRAIN_NUMBER_CONFLICT`). A line label
  that differs (`17` / `Tram 1`) lowers the score only. "Same service" earns 1.0, "probably the
  same" 0.7.
- **Stations** are compared by the station module's station id when the module places both stops
  (VIATOR's stops through its stop extracts, ÖBB's numbers in `COVERAGE_OEBB_STOP_SERIES`), else
  by their codes, else, for a leg whose times agree, by position: each stop within
  `COVERAGE_MATCH_POSITION_FALLBACK_M` (1 000 m) of the other's. **Deploy the station module's
  version with `POST /internal/v1/stops/stations` (MSMM #83) first**: before it the check finds no
  station id, and only codes and positions are compared.
- **DB's stops are placed by their EVA number** (since 2026-11-18). In eu19's `db` feed (DB's
  NeTEx), MOTIS names a long-distance stop by the ScheduledStopPoint that carries its station's
  EVA number (`DE::ScheduledStopPoint:8100002_DBDB_::`, Salzburg Hbf) and gives it no parent,
  while the feed's extract sends the module its StopPlaces only (`DE::StopPlace:…`): no DB stop
  ever found its station. Run 4ecb4710 (17 Nov) compared 93 % of its cells' legs by position,
  Austrian and German pairs included, as run f7165bd7 already did on 12 Nov. Such a stop is now
  also asked by that number, in the series of `COVERAGE_OEBB_STOP_SERIES` (ÖBB's numbers are
  EVA numbers too), after the feed's own key; the ÖBB side gets the same station, so the leg is
  compared by station id. FlixTrain's points (`…:10343_FX_::`) carry no EVA number and stay
  unplaced. Runs before are not comparable on this point.
- **DB's German stops are placed by their DHID** (since 2026-11-18). DB's NeTEx names its German
  stations by DHID (`de:09162:100`, München Hbf), with no parent and outside the feed's
  extract: run 09d13313 (18 Nov) placed the Austrian stations of the `db` feed with the EVA
  number above and still no German one (Germany–Germany: "could not be compared" 2 802 times
  in 156 cells, as before). A MOTIS or OTP stop whose id, or its parent's, starts with a German
  DHID (`de:<AGS>:<n>`, a quay `de:09162:100:3:5` included) is now also asked by its station's
  DHID (the first three segments) in the series of **`COVERAGE_IFOPT_STOP_SERIES`** (Admin →
  Configuration → Network coverage matrix; default `IFOPT_DHID`, names separated by commas,
  empty = not asked). The module files there the DHID its master gives each station
  (`ifopt_dhid`); a module without that series answers no station, and nothing fails.
- **ÖBB's stop number is not a UIC code** (since 2026-11-12). ÖBB numbers a stop with its own
  EVA number (`extId`). It counts as the station's UIC code only where ÖBB states that same
  number as the UIC in its `gidL` (Zürich HB 8503000); elsewhere it is not one (Paris Gare de
  Lyon 8700012, SNCF 8768600; Milano Centrale 8300046, UIC 8301700). Before, it was read as a UIC:
  against the true code of VIATOR's French, Italian or Belgian feed it made two different
  stations, and the same train at the same minute was refused ("different first or last
  station"). The same fix reads ÖBB's product class (`cls`) for a category the mode table does not
  know (FR, OGV, IRY, RB, RER, and S-Bahn trains filed as `DB`): they were mode OTHER and never
  paired with VIATOR's train. **Scores of runs before 2026-11-12 are not comparable on cells
  touching France, Italy, Belgium, Spain or Portugal, nor on regional trains**: run again.
- **ÖBB's window**: only VIATOR journeys whose first boarding lies within ÖBB's span (its first to
  its last connection, ±2 min) are compared; the others are counted as "after ÖBB's last
  connection", never as VIATOR-only. The span runs over every page of connections the check
  asked (§6.30).
- **Why**: each cell keeps `external_alignment_detail` (counts by verdict, journeys outside ÖBB's
  window, and how often each reason was met: `shorter_transfer`, `line_label_differs`,
  `stations_by_position`, ...). The cell modal, the downloaded report and the share page list it
  under the cell's tier ("VIATOR vs ÖBB: 1 same service, 0 probably the same, 2 VIATOR only, 1 ÖBB
  only", then "the same train first, then different trains", "line labels differ (2 times)"...),
  and a VIATOR trip after ÖBB's last connection says so on its card. The settings are on Admin →
  Configuration → "Coverage matching"; a run uses those of its first execution (frozen with its
  other knobs).

### 6.29 How a journey search pairs VIATOR's journeys with ÖBB's and OJP's (#304)

Since #304 a search with a reference planner ticked compares VIATOR's journeys with each
reference's by the matching engine (`app/journey/matching/`, profile `journey_reference`;
design `docs/journey-matching-engine-design.md`), on the server:

- **What pairs**: first boarding and last alighting within `JOURNEY_MATCH_DEPARTURE_TOLERANCE_S` /
  `JOURNEY_MATCH_ARRIVAL_TOLERANCE_S` (120 s), the same first and last stations (by the station
  module's station when it places both, else codes, else positions within
  `JOURNEY_MATCH_POSITION_FALLBACK_M` of a leg whose times agree), no conflicting train number
  (`JOURNEY_MATCH_TRAIN_NUMBER_CONFLICT`), a score of at least `JOURNEY_MATCH_PROBABLE_MIN_PCT`
  (75); `JOURNEY_MATCH_SAME_SERVICE_MIN_PCT` (90) for "same service". One to one, best first.
  Admin → Configuration → "Journey matching"; read at each search.
- **The page**: the answer carries `comparisons.hafas` / `comparisons.ojp` (pairs, the journeys on
  one side only, the reasons' codes and their sentences). ÖBB's side-by-side grid (ÖBB the only
  reference) puts a pair on one row with a note of what still differs, and an unpaired itinerary on
  its own row with why; it no longer pairs on the exact first boarding minute, and the old "same
  departure and arrival, different train identifiers" warning is one of those notes now. OJP's
  cards keep their tags (`common`, "VIATOR only", "OJP only") and the strip its counts, now of
  journeys paired one to one by the engine, no longer of distinct fingerprints.
- **The station module**: when it is configured, the stops of VIATOR's journeys (by their
  session's feeds) and of ÖBB's (by ÖBB's number in `COVERAGE_OEBB_STOP_SERIES`) are placed with
  the module's server-only bulk call (MSMM decision 68) for the comparison only: the journeys the
  page receives carry no station id. OJP's stops are not asked. The module gets at most 4 s per
  search (`_STATION_BUDGET_S`); past it, or on any failure, the search compares codes and positions
  (`journey.stations_unresolved` in the web log, at WARNING).
- **OTP vs MOTIS**: when both engines answered, the two-column OTP-vs-MOTIS grid's rows are the
  engine's pairs too (`comparisons.engines`, the built-in `journey_engines` profile: the same feeds,
  60 s at both ends; the `JOURNEY_MATCH_*` settings do not apply to it). Each merged result names
  the journey it stands for on each side (`engine_journey_ids`, the shortest of that engine's
  sessions); a pair shares a row, with a note when something still differs, and a journey left
  alone has its own row with why. "Compare excluding walk legs" now only changes the durations
  shown (transit time beside the total): walks never count in a pair.
- **Unchanged**: the three-column layout with OJP and ÖBB together stays unaligned.

### 6.30 The ÖBB check asks more than one page of connections (`COVERAGE_VERIFY_MAX_PAGES`)

One ÖBB `TripSearch` answers its **next 5 connections** from the run's departure time. On run
4700065d (123 hubs, ~7 500 cells) that covered a median of 3.8 h, while VIATOR's journeys in the
same cell covered 6.3 h: in 61 % of the directions VIATOR had journeys after ÖBB's last
connection, and those are not compared (§6.28, "after ÖBB's last connection"), the biggest single
reason for poor agreement.

So the check now asks again: after page 1 it sends one more `TripSearch` between the same two
stations from one minute after ÖBB's last departure, and so on, **until ÖBB's last departure
reaches VIATOR's last first boarding in that cell** (less the 2 min tolerance), or one of these
stops it:

| Stops the paging | Kept in the cell's detail as `oebb_pages.stopped` |
|---|---|
| ÖBB's last departure reached VIATOR's last one (or page 1 already did) | `covered` |
| `COVERAGE_VERIFY_MAX_PAGES` pages asked, page 1 included | `max_pages` |
| A page with no connection: ÖBB has none later | `no_more` |
| A page of connections already seen | `no_progress` |
| The cell's time budget, twice `COVERAGE_VERIFY_TIMEOUT_S` (60 s) from its first request | `budget` |
| A later page failed (timeout, HTTP error): the earlier pages are kept and scored | `error` (+ `oebb_pages.error`) |

A connection seen on an earlier page is not counted twice. ÖBB's verdict on the cell (connections
found, best duration) counts every page, and **the scoring window spans every page** (§6.28). A
cell where VIATOR found nothing, or ÖBB found nothing or could not be asked, asks one page as
before.

- **The setting**: Admin → Configuration → "Network coverage matrix" →
  `COVERAGE_VERIFY_MAX_PAGES`, **3** by default, 1 to 10; **1** asks one page as before. Measured
  on 2 500 cells of run 4700065d, among the directions where VIATOR ran later than ÖBB's first
  page: 3 pages cover 72 %, 4 pages 83 % (median need 2.2 pages). A run uses the value of its
  first execution (frozen with its other knobs); a run frozen before this setting existed keeps
  one page when it resumes.
- **ÖBB's load**: the pause `COVERAGE_VERIFY_SLEEP_MS` (500 ms) is waited before each later page
  too, inside the cell's slot, so `COVERAGE_VERIFY_PARALLELISM` (2) still bounds the requests in
  flight. A later page costs one request (page 1 costs two: the station lookup, then the search).
- **Time**: the check runs after the last pair (§6.21), so the extra pages lengthen it. Not yet
  measured on a full run.
- **On the pages**: a cell asked over several pages says so under its tier ("ÖBB answered over 3
  pages", "…, the most a cell asks for" when the cap stopped it, or "ÖBB's page 3 could not be
  read: its first 2 pages are compared"); the error itself is in the worker log
  (`coverage.oebb_pages stopped at page …`), not on the share page. A VIATOR trip still after the
  last page's connections keeps its "after ÖBB's last connection" mark.

### 6.31 A large coverage run's share link times out (502), or its page is slow

**Symptom** (8 Nov 2026, a run of 123 hubs, ~7,500 cells, checked by ÖBB): the share link
`/share/coverage/<run id>` never opens (120 s without an answer, then `502 Bad Gateway` from the
proxy after ~460 s), while a click on one cell answers at once. The coverage page polls the
same run every 5 s and also loads the database while it is open.

**Cause**: the share page, the run view and the download loaded every column of every cell,
ÖBB's journeys (`external_journeys`, about five a cell) included, although none of the three
draws them for every cell: a cell's journeys are read when it is clicked.

**Since the fix** each page reads only what it draws:

| Page | Reads for every cell |
|---|---|
| Coverage page, run view (`GET /api/admin/network-coverage/runs/<id>`, every 5 s) | the summary: status, times, counts, ÖBB's verdict, the tier and score |
| Share link (`/share/coverage/<id>`) | the summary + why the cell scored so (the lines under its tier) |
| Download HTML report, run of ≤ 500 cells | everything: the summary, why, ÖBB's journeys (the offline side-by-side) |
| Download HTML report, run of > 500 cells | the summary + why (no legs, no ÖBB journeys, as before) |

The pages show the same as before. If a page of a large run is still slow, look at the web
log's request time for `/share/coverage/` and the rows of the run
(`SELECT count(*) FROM network_coverage_results WHERE run_id = '<id>'`): the page grows with
the number of cells, not with their journeys.

### 6.32 Sign-in answers 429 "Rate limit exceeded": the limits, and whose address they count

A few routes count their requests and answer **429** over a limit. Every
counter is kept **per client address**: the address of the connection
nginx accepted, which nginx hands to web in `X-Real-IP`. A client cannot
choose it (web does not read `X-Forwarded-For`), and the same address is
the `actor_ip` written in the audit events.

| Route | Limit |
|---|---|
| Sign-in (`POST /api/auth/login`) | 10 per 15 minutes for one account from one address, and 20 per 15 minutes for one address, all accounts together |
| Registration request, password-reset request | 5 per hour per address, each |
| Registration confirmation, password-reset confirmation | 10 per hour per address, each |
| First administrator (`bootstrap-platform-user`) | 3 per hour per address |
| Share link of a coverage run, its cell details | 60 and 120 per minute per address |

What follows for the people who sign in:

- Someone who mistypes a password ten times waits for the end of the
  quarter of an hour (it starts at the first attempt). The others behind
  the same address (an office) are not affected by that account, and its
  owner is not refused from another address.
- Twenty attempts from one address on several accounts close sign-in to
  everybody behind that address for the rest of the quarter of an hour.
  People already signed in keep their session.
- The counters live in web's memory: `docker compose -p viator restart web`
  clears them all (and nothing else: sessions survive a restart).

**Check, after a deploy that touches nginx or the network, that nginx sees
the clients' own addresses.** The first field of an access-log line is
that address:

```bash
docker compose -p viator logs --tail 50 nginx
```

It must be the public address of whoever made the request. If every line
starts with an address of the Docker network (`172.…`), all those clients
are one client for the limits: they share every counter of the table
above. That happens when connections reach nginx through
a proxy: Docker's own, for IPv6 clients of a Docker network without IPv6,
or one placed in front of nginx. In the second case give nginx the real
address with its realip module (`set_real_ip_from <the proxy>;` and
`real_ip_header …;` in `nginx.conf`), so that `$remote_addr` is the client
again; do not make web read a forwarded header.

This relies on web publishing no port (`docker-compose.yml`): nginx is the
only way in from outside. Keep it so.

### 6.33 A coverage run ends "failed": the routing engine did not answer, or stopped answering

**Why runs check their engine** (22–24 Nov 2026): eu19's MOTIS had stopped (its
container could no longer start) while an AT/DE/FR coverage run waited for it.
The run, resumed 7 times, asked every pair of the stopped engine and wrote only
error cells: hours of a run, and a matrix that looked like a coverage collapse.

**What a run does now**

- **Before its pairs**, and again at each resume that has pairs left, the run asks
  each engine it uses (its session's, or every session of a fanout run) the page
  the engine's container health check asks: MOTIS `/`, OTP `/otp/`. Any HTTP answer
  counts. Without one, it asks again 20 s later, then 20 s later again, so an engine
  that is restarting has 40 s to come back. Still nothing: the run ends **failed**
  without asking a pair, and the page says why:
  `the routing engine did not answer, so the pairs left were not asked: session
  eu19-transit-motis (MOTIS) (3 checks over 40 s). …`
- **During its pairs** (a single-session run): each pair already retries a
  connection error three times (after 5, 15 and 40 s). When
  `COVERAGE_ENGINE_DOWN_PAIRS` pairs in a row (default **10**) still fail on a
  connection error, the run is stopped and ends **failed**:
  `the routing engine of session … stopped answering: 10 pairs in a row failed on a
  connection error (ConnectError) after their retries, so the run was stopped …`.
  The cells asked before stay. An answer, or any other error (a timeout of a slow
  query), starts the count again. A Stop click still ends the run "cancelled".

`COVERAGE_ENGINE_DOWN_PAIRS` is under Admin → Config → Network coverage matrix,
frozen with a run's other settings when it starts; 0 turns off the stop during the
pairs (the check before the pairs stays).

**What to do**

```bash
cd /opt/viator/docker
docker compose -p viator ps | grep <session id>                 # Up (healthy)? Exited? Restarting?
docker compose -p viator logs --tail 100 motis-<session id>     # or otp-<session id>
```

- **Exited, or restarting again and again**: read its log. A MOTIS that exits at
  once with `exec "/motis": stat /motis: no such file` while its image is intact
  has a broken container; create it again:
  `docker compose -p viator up -d --force-recreate motis-<session id>`, then wait
  for `(healthy)` (about 4 minutes for eu19).
- **Up and healthy now**: it was restarting during the run's checks.

Then start a new run: a failed run is not resumed.

### 6.34 A MOTIS rebuild fills the disk at "tt … Parse Files": stay-seated links that loop (ÖBB)

**Symptom** (29 Nov 2026, eu19): the rebuild ends `failed`, with
`motis import failed: exit 137` and `stopped by the worker: the free disk space
fell to 29.6 GB, under BUILD_MIN_FREE_GB=30`. Its last progress line reads
`tt: […] 94% | obb: Parse Files`: the street steps (`osr`, `adr`) are finished,
the import is reading the timetables. Freeing space does not help: the second try
started with 373 GiB free and was stopped the same way after 3 hours, at the same
point. A whole eu19 graph is about 57 GiB.

**Cause**: MOTIS's log `logs/tt.txt` in the build folder grows by about 2 GiB a
minute, with the same block again and again: `ERROR! NOT SORTED:
transport_offset=1, offset=0`, then a longer list of trains each time. MOTIS
reads every `JourneyMeeting` of a NeTEx file, and every
`ServiceJourneyInterchange` that does not say `StaySeated` false, as "the
passenger stays seated" (through coaches passed from one train to another), over
all the files of the feed, then chains those trains. It never checks that it comes
back to a train already in the chain, so a loop of such links never ends. ÖBB's
export of 29 Nov has 1 805 meetings, 67 trains meeting themselves and 64 loops in
all (coaches circulating over several days and coming back to the first train).
The build of 5 Nov, on an earlier ÖBB export, went through.

**What VIATOR does** (since 30 Nov 2026): MOTIS's copy of each NeTEx feed loses
the links that close a loop: a train's link to itself, and in each other loop one
link, the same one at every build. The others stay, and so do the trains. A
passenger may have to change where they would have stayed seated. The rebuild log
says how many: `[viator] netex for MOTIS: obb.zip rewritten (… N stay-seated
links removed that closed a loop)`. The next rebuild makes the copies again
(converter version 8); there is nothing to delete by hand. A file over 512 MB in a
feed's zip, and a feed with base files of its own (SBB), are not checked.

**To check a feed by hand**: an import of that feed alone shows it within
minutes (`Debug working docs/obbtest_run.py` runs ÖBB's `tt` step alone in the
worker, with its own limits); `Debug working docs/diag_obb_seated_links.py` lists
a copy's stay-seated links and the loops left.

### 6.35 A MOTIS rebuild ends `motis import failed: exit 1`: where MOTIS's message is

**Symptom** (16 Dec 2026, eu19): the rebuild ends `failed` after MOTIS has run
for an hour, with `motis import failed: exit 1` and no message saying why. The
job log starts in the middle of a configuration listing.

**Cause**: exit 1 means MOTIS stopped on an error it could describe (a crash is
exit 139, a kill exit 137). It prints the message, `unable to import: …`, then its
whole configuration, one block per feed. With eu19's 105 feeds that listing alone
is longer than the 32 000 characters a job log keeps, so it pushed the message out.
MOTIS's own logs (`logs/<step>.txt`) were in the build's folder, which a failed
build deletes, and the import container is removed when it stops.

**What VIATOR does** (since 17 Dec 2026): the configuration listing is left out
of the job log, and the log ends with:

- `[viator] motis logs, last written last: osr.txt 7.6 MB, adr.txt 8 kB, tt.txt
  4.2 MB`: MOTIS's logs, the one written last being the step that was running;
- `[viator] last lines of logs/tt.txt:` and the last 12 lines of that log, read
  before the folder is deleted;
- `[viator] motis stopped on an error: …`: MOTIS's message, on one line;
- `[viator] motis import failed: exit 1`.

The message usually names the file or the key MOTIS could not read (as
`"…netex::operätor" key "nmbssncb" not found` did for NMBS on 27 Nov, §6.23). A
build that crashed or was killed has no such message: its last progress lines and
the end of its logs say where it was.

### 6.36 A MOTIS rebuild ends `unable to open zip at …`: a timetable zip past 2 GiB

**Symptom** (16 and 17 Dec 2026, eu19): the rebuild fails about 1 h 10 after
MOTIS starts, with `unable to open zip at /inbox/eu19-transit-motis/netex/db.zip,
error=0`, while the timetable step shows `tt 97% | Flex` (that is the end of the
feed read before `db`: MOTIS reads the feeds one by one in the order of their
names). Python and other tools open the same zip without complaint.

**Cause**: DB's NeTEx export of 16 Dec is 2.09 GiB (1.99 GB on 25 Nov). In a zip,
the index at the end gives each file's position in 32 bits. Some zip writers,
Python's among them, give every position past 2 GiB in the ZIP64 form: the
placeholder `0xFFFFFFFF`, with the real position in an extra field of that entry.
That is valid. MOTIS reads zips with its own copy of the miniz library, which
checks `position + size <= archive size` on the 32-bit field before reading the
extra field, takes the placeholder for 4.29 GB, and calls the archive corrupt.
It makes that check only when the entry's compressed size is given in 32 bits:
writers that give both sizes as placeholders too (the ÖBB, NMBS, SBB and Styria
exports of 17 Dec 2026, on every file) are read without trouble. It also refuses
the placeholder `0xFFFF` as a disk number.
`error=0` says nothing: it is the value the failed call returned. Newer MOTIS
versions carry the same copy of miniz; the original miniz project fixed that
check.

**What VIATOR does** (since 17 Dec 2026): before `motis config`, the build reads
the index of each zip MOTIS will read (the published file, or VIATOR's own copy
for MOTIS, §6.23, §6.24). When MOTIS's zip reader would refuse an entry, MOTIS
gets a copy in `graphs/motis/<sid>/_zipindex/<netex|gtfs>/<file>`: the files'
bytes as published, and an index in which only the refused entries change, with
their real position (or disk number) written in the 32-bit field. Each new
position must first point at that file's own header in the zip; if one does
not, the zip is left as it is. No file is unpacked. The copy is made again only when its source changes, and
removed when a new version of the feed no longer needs it. The job log says so
near its end:

- `[viator] zip for MOTIS: db.zip copied with an index MOTIS can open (1603 of
  30943 members' index entries rewritten)`.

This works up to 4 GiB. Past that a position no longer fits in 32 bits, MOTIS
cannot read the zip at all, and the log says
`zip for MOTIS: … not copied: some of its file positions are past 4 GiB`.
No feed is near that today (DB 2.09 GiB). To check a zip by hand (read only, a
few seconds):

```bash
docker compose -p viator exec -T worker python -m app.zip_offsets eu19-transit-motis
```

It lists the session's timetable zips (every session's without a name) and says,
for each, whether MOTIS can open its index, and if not how many entries its zip
reader refuses. On 17 Dec 2026 only DB's had any (1603 of 30943).

### 6.37 What a MOTIS rebuild takes from an earlier one, and how to make it start from nothing

The streets and places of a map take most of a MOTIS build, and depend on the OSM file only. A
rebuild takes them from the session's last build when neither the OSM file nor the version of MOTIS
has changed, and a rebuild after a failure goes on from the stage that failed. The job log says so:

| Line of the job log | Meaning |
|---|---|
| `motis: streets (osr) and places (adr) copied from build <name>, same map (…)` | Taken from a build that is still there |
| `motis: goes on from the build that failed, nothing it reads has changed: … already done` | Every finished stage of the failed build is used |
| `motis: streets (osr) kept from the build that failed, same map` | A timetable or a setting has changed since: only the map's stages are used |
| `motis stage osr: already done, not run again` | MOTIS agreed: it found the stage done (builds in stages only) |
| `motis: kept for the next build: …` | At the end of a failed build: what it leaves to the next |

To use a failed build's timetables too, click Rebuild **without a refresh first**: a refresh that
downloads a new file makes the timetables be read again. They are also read again after two days.

None of these lines: the OSM file was refreshed, MOTIS was upgraded, the earlier build is older than
this feature, or the disk had too little room to keep anything.

To start from nothing, for instance if the streets of a build look wrong: refresh the session's OSM
file. Or, on the server, remove the note that lets the builds be reused, then rebuild:

```bash
G=/var/lib/docker/volumes/viator_graphs/_data/motis/<session>
sudo sh -c "rm -f $G/*/viator-build.json"
```

### 6.38 NeTEx first, GTFS as backup: which file of a provider a MOTIS build reads

Where a provider publishes its timetable in NeTEx and in GTFS, a MOTIS session can hold both: the
NeTEx file as a provider, the GTFS file as **its backup**. A build gives MOTIS the NeTEx file, and
the backup only when it cannot use the NeTEx one. Other engines would read both files: the link and
the French NeTEx format are refused on a session that is not MOTIS.

**To set it up**: Sessions, the session, "Generate providers from the NAPs". Tick the countries and
modes, tick **NeTEx first, GTFS as backup**, choose a saved credential for each account a portal
asks for (below), "Show the list", "Add the ticked feeds". Then "Refresh providers" and Rebuild.
Nothing is removed from the session: a GTFS provider it already has stays, marked "backup of …" on
its card.

**Accounts.** The row "Accounts" has one picker per account a portal asks for, named by its key;
the pointer on a name says what it opens. A picker counts only when its country is ticked.

| Picker | What to choose |
|---|---|
| `AT` | The login of Austria's mobility data portal: one credential opens every Austrian file |
| `SE-NETEX` | The key of Trafiklab's data set **NeTEx Sweden Static data** |
| `SE-GTFS` | The key of Trafiklab's data set **GTFS Sweden 3 Static data** |

Sweden's two files are published by Samtrafiken, whose portal Trafiklab gives **one key per data
set**: the key of one is refused on the file of the other. In a Trafiklab project, "Add API key to
project" for each of the two data sets named above, as the project's list names them; "NeTEx
Regional Static data" (one file per operator) and "GTFS Sverige 2" (the older national GTFS) are
other data sets, whose keys open neither file. Save each key at `/credentials` as a credential of
type `query` with the parameter name `key`. At the portal's first level a key allows 50 downloads a
month of the NeTEx file and 65 of the GTFS one, and a refresh asks for each file once; "Upgrade
quota" on the key is free. Read in Trafiklab's documentation on 2027-01-02, not tried with a key.

| In the list | Meaning |
|---|---|
| Format `NeTEx` | The file MOTIS will read |
| `backup of <id>` | A GTFS file added as the backup of that provider |
| `already in session; it becomes the backup of <id> when that one is added` | A GTFS provider the session has; it is linked only if the NeTEx row stays ticked |
| `several files` | The dataset holds several files of one format: they cannot be paired, the NeTEx ones are left out |
| `⚠ needs an account` | No credential was chosen for its account: choose one above the list, or on the provider afterwards |

**What the job log says** (all near its end):

| Line of the job log | Meaning |
|---|---|
| `backups: N backup files not given to MOTIS, the file they back up is read` | The normal case |
| `backup read: <gtfs> in place of <netex> (<reason>)` | The NeTEx file holds no course MOTIS reads, or MOTIS refused it |
| `backup read: <gtfs>, <id> has no file yet` | The NeTEx provider was never refreshed, or its download failed |
| `netex trial: N files tried alone in M min` | New or changed NeTEx files of 32 MiB at most were each imported alone before the import |
| `netex trial: … stopped before the end` | The trials took 30 minutes, or were stopped: the files left are tried at the next build |
| `motis refused <netex>: <reason>. Its backup <gtfs> is read in its place; the import was run again` | A refusal met during the import itself (a large file) |
| `motis refused <netex>: <reason>. Left out of this build, it has no backup` | The feed is missing from this graph |
| `motis: 4 min to change at a stop whose feed gives no time (timetable.default_transfer_time)…` | The session holds a NeTEx file: its stops get 4 minutes instead of MOTIS's 2 |

MOTIS's answer on a file is kept until the file changes; a refusal is tried again after 7 days. To
have every NeTEx file tried again at the next build, on the server:

```bash
sudo rm -f /var/lib/docker/volumes/viator_graphs/_data/motis/<session>/_trial/verdicts.json
```

**To go back to GTFS for a provider**: remove its NeTEx provider (the × of its card, then "Save
config"). The GTFS provider loses its "backup of" mark and is read at the next build.

**What to know before choosing NeTEx:**

- MOTIS reads no time to change in a NeTEx file. Its stops get 4 minutes, whatever the provider
  publishes; for SNCF, whose own times go with its GTFS file, that is less exact than before.
- The first build with a NeTEx file makes every GTFS copy again (`_gtfs/`), and this applies to
  every MOTIS session that holds a NeTEx file, at its next rebuild.
- A build cannot tell a NeTEx file MOTIS reads without an error and takes no trip from. After the
  first build, check that each NeTEx dataset serves stations: §6.22 gives the command
  (`/api/v6/map/stops`, stop ids `<dataset>_…`, the dataset being the file's name without `.zip`).
  A dataset of `config.yml` that names no stop runs no train: remove its NeTEx provider.
- A provider of format "NeTEx (French profile, MOTIS only)" takes its file by download only.
- The stops of a French-profile file go to the station module like those of any other feed (§11):
  each NeTEx provider added is one more feed there, waiting to be accepted, beside its GTFS backup's.
- Renaming the NeTEx provider's id drops the link of its backup at the next save: both files are
  then read. Remove and add the link through the generated list instead.

## 7. Rollback

If a deploy breaks production, roll back in under a minute:

```bash
ssh otpadmin@vmi3259514.contaboserver.net
cd /opt/viator/docker

# 1. Pin to the previous known-good version.
sudo sed -i 's/^VIATOR_VERSION=.*/VIATOR_VERSION=v0.1.8/' .env

# 2. Pull (probably already in local cache, instant).
sudo docker compose pull web worker

# 3. Recreate.
sudo docker compose up -d --force-recreate web worker

# 4. Verify.
curl -s http://localhost/healthz/version    # → {"version": "v0.1.8"}
```

**Rolling back past the release that moved coverage runs into the worker
(issue #392)**: the old image runs coverage in web again. At its start-up old
web marks every coverage run that is `running` **or** `pending` as `failed`
(`orphaned_by_restart`), and the old worker never runs a queued run. So look
at the coverage page first: let a run finish, or accept that it must be
started again after the rollback. The migration of that release only adds
columns (with defaults), so the old image runs on the new schema; no database
step is needed.

**About database migrations on rollback**: Alembic migrations are forward-
only by default. If `v0.1.9 → v0.1.10` added a column, rolling back to
`v0.1.9` leaves the column orphaned but harmless (the v0.1.9 code just
won't read it). If a release adds a NOT-NULL constraint or drops a
column, you must restore from a Postgres backup taken **before** the
upgrade. Always take a backup before applying a release that touches
the schema (`grep alembic /path/to/release-notes` or check
`alembic/versions/` for new migration files).

---

## 8. Recent versions — what shipped, what's still queued

**v0.1.29 (latest)**: Network coverage — full-day search + trip-count view.

Two operator questions about v0.1.27/28's coverage matrix:

**Q1 — can we test the full day instead of just one departure time?**
**Yes.** Coverage runs now ask OTP for `numItineraries=50` over a
`searchWindow=86400` (24h) per pair, instead of the live-UI's `12 / 6h`
(was `8 / 4h` before v0.1.35.04 — bumped so the OJP comparison surfaces
1-2-transfer alternatives like Bern → Geneva via Neuchâtel that OTP's
Pareto-optimal top-8 used to clip out).
RAPTOR returns the full day's worth of trains in a single call; we
get every alternative OTP can find for that A→B on that day.

Trade-off: per-call latency goes from ~0.5-1s up to ~2-5s (OTP runs
its loop until the window or numItineraries is exhausted). At
concurrency=5 the full 650-pair run grows from ~10-15min to
**~25-35min**. Acceptable — coverage is a deliberate weekly /
release-time tool, not interactive.

The two new constants live in `app/network_coverage/runner.py`:
`_COVERAGE_NUM_ITINERARIES` and `_COVERAGE_SEARCH_WINDOW_SECONDS`.
Bump them per-deployment if your graphs are dense enough that 50
trips truncate (Île-de-France RER pairs might).

**Q2 — can we see trip count per day per cell, not just the shortest?**
**Yes** — once Q1 is in, the count comes for free. Each result row
already has `num_itineraries` from v0.1.27. The matrix now offers a
**view toggle** (top-right of the result panel):

  * **Min duration** — original v0.1.27 behaviour (3h12 per cell)
  * **Trips/day** — count per cell, with a green heatmap that darkens
    as the trip count grows (1-2 = light, 30+ = dark green)
  * **Both** (default for new operators) — `3h12·25` per cell, the
    best of both worlds

The toggle persists in `localStorage` so it survives reloads. Tooltips
always show both numbers + transfers + operators + response_ms,
regardless of view.

**Q3 — does the data support cross-session comparison later?**
**Yes — already supported** via the existing schema chain that v0.1.27
wired in:

  * `network_coverage_results.journey_search_id` FK →
  * `journey_searches.id` (one row per pair search) →
  * `journey_search_executions.raw_response` (full OTP JSON, JSONB) +
  * `journey_trips.legs` (per-itinerary v0.1.26 operator info)

So when you have a second session populated by MERITS data, you can:
1. Promote the new session
2. Run the coverage matrix against it (same 26 hubs)
3. Eyeball both matrices side-by-side via the sidebar (manual diff)

A proper **side-by-side auto-diff view** — pick run A vs run B, render
a delta matrix coloured by agreement (green = both ok / blue = B
better / orange = A better / red = disagree fundamentally) with a
click-cell for full per-itinerary diff — is queued for v0.1.30 once a
second session exists to compare against. Building it before the test
data arrives risks fitting the UI to the wrong comparison story.

**v0.1.28**: Network coverage hub-list expansion (23 → 26).

Operator review of the v0.1.27 hub list flagged two missing Paris
terminals — **Gare d'Austerlitz** (gateway to south-central France via
the historic POLT line, plus Orléans / Bordeaux historic-route services)
and **Saint-Lazare** (Normandie services + dense Île-de-France suburbs).
Both added.

Also added **Batz-sur-Mer** as a small-TER-halt coverage stress test —
it's a local stop on the Le Croisic branch in the Guérande peninsula,
the kind of regional terminal where TGV-anchored sessions often fall
back to "Paris transfer + 2h TER" itineraries that exercise different
parts of the routing graph than direct big-hub pairs do.

New totals:
- **26 hubs** (up from 23): 6 Paris terminals + 19 regional capitals + 1
  small TER halt
- **650 directional pairs** (up from 506) — `n × (n-1)` matrix size
- **325 unordered pairs** (single-direction mode) — `n × (n-1) / 2`
- Wallclock estimate: **~13-18 min** for both-directions on a France-wide
  multi-NAP session at parallelism=5 (up from ~10-15 min for 23 hubs)

The `hub_set` field on each run is now stored as `"fr-major-26"` so
v0.1.27 runs (`"fr-major-23"`) and v0.1.28+ runs are distinguishable in
the database — important for cross-version comparison sanity. Older
runs will still render in the matrix (the UI overlays cells onto
whatever hub list the run was generated against), so no historical
data is lost.

**v0.1.27**: Network coverage matrix admin page.

A new feature for systematically testing how well a session covers the
French rail network. Runs all-pairs A→B journey searches across 23
curated major hubs (4 Paris terminals + 19 regional capitals chosen
from SNCF's "Le Réseau Ferré en France" March-2026 map) and renders a
colour-coded coverage matrix.

**Curated 23-hub list** (in `app/network_coverage/hubs.py`):
- **Paris terminals (4)**: Gare de Lyon, Nord, Est, Montparnasse
- **North/NE (4)**: Lille Flandres, Reims, Strasbourg, Nancy
- **Center-East (3)**: Dijon, Lyon Part-Dieu, Clermont-Ferrand
- **Mediterranean / SE (6)**: Avignon TGV, Aix-en-Provence TGV,
  Marseille Saint-Charles, Nice Ville, Montpellier Saint-Roch, Narbonne
- **South-West (2)**: Toulouse Matabiau, Bordeaux Saint-Jean
- **West / Atlantic (4)**: Le Mans, Nantes, Rennes, Brest

23 × 22 = **506 directional pairs** per run (or 253 if "single-direction"
mode is picked — half the work, but loses asymmetric-data detection).

**Why directional matters**: SNCF declares Paris→Marseille TGV but not
the return on some Sundays; Eurostar timetable order differs A→B vs B→A
on some service days; GTFS-RT delays can affect one direction's
connectivity but not the other. Running both directions surfaces these
asymmetries which would otherwise be silent bugs.

**Mechanism**:
- New admin page at **`/admin/network-coverage`** (platform_admin only,
  shows up in the top nav as "Coverage")
- Operator picks: session, departure datetime (defaults to next Monday
  08:00 — densest weekday TGV service), direction mode
- POST `/api/admin/network-coverage/runs` creates the run, kicks off
  `runner.execute_run` as a FastAPI BackgroundTask
- Bounded parallelism — 5 pairs run simultaneously to keep wallclock
  ~10-15 min for a full 506-pair run while staying gentle on OTP
- UI polls `/api/admin/network-coverage/runs/<id>` every 5 s for live
  progress; matrix renders incrementally as cells fill in

**Schema** (alembic 20260505_1500_network_coverage):
- `network_coverage_runs` — one row per Run click (session, depart_at,
  state, counters, summary JSON)
- `network_coverage_results` — one row per (run, origin, dest)
  (status, response_ms, num_itineraries, best_duration, best_transfers,
  best_operators, FK to journey_searches for click-cell drilldown)

The journey_search FK reuses the existing infrastructure — every
coverage pair also lands a row in `journey_searches` /
`journey_search_executions` / `journey_trips`, so the v0.1.26 trip-card
UI works as the click-cell drilldown for free.

**Multi-session comparison** (the original use case): since every run
is keyed to a session, running the same matrix against multiple
sessions creates a comparison record. Sidebar shows past runs newest-
first across ALL sessions; clicking any past run renders its matrix.
v0.1.28+ will add side-by-side diff view ("which session finds more
Marseille→Bordeaux trips") and time-of-day sweeps.

**Visual conventions on the matrix**:
- Rows = origin, columns = destination (read down then across)
- Cell content = shortest itinerary's duration ("3h12") or status icon
- Green = itinerary returned · amber ∅ = OTP found no route · red ⏱ =
  timeout · red ✗ = error · grey diagonal = same-station no-op
- Region-coloured row/column headers (Paris blue, NE amber, SE pink,
  SW sky, Atlantic green) for visual grouping
- Hover tooltip: "Origin → Destination · 3h12, 0 transfers · SNCF · 412ms"
- Click any populated cell → modal with operator badges + JSON
  inspector + link to re-run live in the journey UI

**API endpoints** (under `/api/admin/network-coverage/`, platform_admin):
- `GET /hubs` — return the 23-hub preset
- `GET /runs?limit=N` — list past runs (for the sidebar)
- `POST /runs` — start a new run (returns run id immediately, work
  proceeds in background)
- `GET /runs/{id}` — fetch run + all results (poll target for the UI)

**Limitations / queued for v0.1.28+**:
- Operator-editable hub list (add Eurostar London / Brussels / Frankfurt
  for cross-border tests)
- Side-by-side diff between two runs (the killer comparison feature)
- Time-of-day sweep (run the same hub set at 06:00 / 08:00 / 14:00 /
  18:00 / 22:00 to catch off-peak service gaps)
- CSV export
- Cancel-running-run button (today the operator has to wait or
  restart the worker)

**v0.1.26**: operator visibility + JSON inspector on journey results.

Operator feedback after v0.1.25's timeout fix unblocked Paris→Marseille
searches: "I can see the route number `631B` and the long name
`Paris-Marseille-Toulon TGV` but I can't tell at a glance whether each
trip is SNCF, Trenitalia, Eurostar etc. — and I can't tell whether
Trenitalia is even appearing in the result set."

Three changes:

1. **Operator/agency visible on every leg** — coloured pill next to
   the route number. Derived from OTP's `route.agency.name` (when the
   feed populates `agency.txt`) with a fallback to the feed_id prefix
   extracted from `trip.gtfsId`. Walk legs skip the badge (no
   operator). Pill colour-coded per feed: SNCF red, Trenitalia red,
   Eurostar amber, RENFE red, IDFM blue, regional rails sky blue,
   ZenBus green — matches operator brand conventions where reasonable.

2. **Per-result-set operator summary** — at the top of the journey
   results, a chip line "Operators in results: SNCF ×8 · TRENITALIA ×1
   · IDFM ×3" (counts = legs, not trips). Answers "is Trenitalia in
   my results?" without expanding every card. Hidden when no transit
   legs are returned. Operators go by the name their feed gives them,
   here and at the top of each trip card: a national feed shows each
   of its operators, and an operator two feeds give has one chip. The
   feed ids are in the chip's tooltip; a leg whose feed names no
   operator shows the feed id.

3. **JSON inspector** — `{}` button top-right of every trip card →
   modal with formatted JSON of the raw OTP itinerary slice. Useful
   for "where did this leg get its operator from", "why is the
   tripHeadsign weird", general transparency. ESC or click-outside
   to close. The full multi-itinerary OTP response is also still
   stored at the execution level in `journey_search_executions.
   raw_response` for SQL-side audit (controlled by
   `STORE_RAW_RESPONSE`).

**Backend changes**: `app/journey/otp_client.py` GraphQL query now
fetches `route { agency { gtfsId name url } gtfsId }` and
`trip { gtfsId tripHeadsign }` in addition to existing fields.
`_normalise` extracts these into per-leg keys: `agency_name`,
`agency_id`, `agency_url`, `feed_id` (derived from `trip.gtfsId`
prefix), `trip_id`, `trip_headsign`, `route_id`. Each trip also
carries an `_raw_itinerary` slice for the JSON inspector — underscore-
prefixed so the recorder skips it when persisting to
`journey_trips.legs`.

**Schema impact**: the new keys are added to `journey_trips.legs`
JSONB on every successful search going forward. Existing rows in
the table predate v0.1.26 and don't have these keys; the UI's leg
renderer treats them all as optional so historical replay works.

**Diagnostic value for the "Trenitalia missing" question**: with
v0.1.26 in place, the result-set operator summary at the top
immediately answers "is Trenitalia in my results?". If it's missing
from the badge line, click `{}` on the closest-time trip card and
look at the legs' `feed_id` / `agency_name` to confirm. If still
missing, root cause is one of:
  * Trenitalia GTFS service-calendar window doesn't cover the search
    date (check the build log's `ServiceCalendar(s) removed` line for
    TRENITALIA — see §6.7).
  * No Paris→Marseille service in their feed (their
    Paris-Lyon-Marseille extension may not be in the version on NAP).
  * The feed's `route_type` is something OTP doesn't classify as RAIL
    and the search modes filter cuts it out.

**v0.1.25**: CI Trivy gate fix — unblocks v0.1.24 OTP image release.

v0.1.24's CI ran into a `trivy-action@v0.36.0` bug: when both
`format: sarif` and `severity: CRITICAL,HIGH` are set on the same step,
the action correctly filters HIGH/CRITICAL for the SARIF output but
applies the `exit-code: 1` to the **unfiltered** finding count. So a
fresh batch of MEDIUM curl/libcurl/sed patches published on 2026-05-05
caused the OTP build to fail the gate even though the diagnostic
table (same image, same config, table format) reported 0 HIGH/CRITICAL
findings. v0.1.24's web image successfully shipped to GHCR; the OTP
image was blocked.

v0.1.25 simplifies `.github/workflows/docker.yml` so the gating step
uses **table format** (which honors severity for exit-code) and the
SARIF generation moves to a separate non-fatal step that purely
feeds the GitHub Security tab + downloadable artifact. The table
output doubles as the human-readable diagnostic — when the gate
fails, the blocking CVEs are visible right above the error in the
job log.

No app code changes; pure CI/build-system fix. Carries the full
v0.1.24 payload (per-session `otp_api_timeout`, OTP 2.9
`accessEgress.maxDurationForMode` schema fix) plus this workflow
change. Deploy v0.1.25 instead of v0.1.24 — same operator-visible
behaviour, plus a working OTP image on GHCR.

**v0.1.24**: per-session OTP API timeout + OTP 2.9 schema fix.

Two related fixes touching `router-config.json`:

1. **Per-session `otp_api_timeout`** — same UI pattern as v0.1.21+
   knobs (osm_scope / otp_timezone / otp_build_heap). Default bumped
   from the pre-v0.1.24 hardcoded `10s` to `30s`. Operator can dial up
   to `60s` / `120s` via the Configure form when bigger graphs need it.

   Why: Paris GdL → Marseille on a 13-provider France-wide graph
   (43,673 stops, 1.18M walk transfers) was returning `0 trips in
   10036ms (timeout)` even though direct TGV exists. OTP wasn't failing
   to find a route — it was running out of its 10s budget while
   exploring TGV+TER+Trenitalia+Eurostar alternatives. 30s comfortably
   accommodates that exploration on the largest sessions; 10s is
   retained as a dropdown option for small single-feed sessions where
   tighter feedback is preferred.

   Caveat documented in OTP 2.9 docs and worth knowing: when the
   `ParallelRouting` feature flag is on, OTP **bypasses
   apiProcessingTimeout entirely**. We don't enable that flag; if a
   future operator does, the knob becomes a no-op.

2. **`maxAccessEgressDurationForMode` rename** — fixes the OTP 2.9
   warning on every build:

   ```
   WARN (NodeAdapter.java:169) Unexpected config parameter:
   'routingDefaults.maxAccessEgressDurationForMode:{"WALK":"20m"}'
   ```

   The field moved in OTP 2.9 (verified against
   <https://docs.opentripplanner.org/en/v2.9.0/RouteRequest/#rd_accessEgress_maxDurationForMode>):

   - **Old**: `routingDefaults.maxAccessEgressDurationForMode` (flat,
     uppercase mode keys like `WALK`).
   - **New**: `routingDefaults.accessEgress.maxDurationForMode` (nested,
     lowercase mode keys like `walk`).

   This wasn't just a cosmetic warning — OTP was silently falling back
   to its **default** access/egress duration (45 min) instead of the
   20 min we'd set. So the v0.1.7 commit message about
   "Cagnes-sur-Mer-style misrouting" was technically not protecting
   anything until v0.1.24. The bundled fallback
   `docker/otp/router-config.json` is updated to match.

**Migration**: existing sessions without `otp_api_timeout` set inherit
the new 30s default — no operator action required, but the value will
appear blank in the UI dropdown until the operator clicks Save (which
records the explicit choice in `session.config.otp_api_timeout`).
Existing graphs keep using whatever timeout was in their already-loaded
router-config; click **Rebuild graph** to regenerate with the new value.

**Footgun discovered post-release** (operator hit it 2026-05-05): the
v0.1.24 `otp_api_timeout` knob has no operator-visible effect unless
the web-app-side `FANOUT_TIMEOUT_MS` (default `10 000` ms in
`platform_config`) is also bumped to ≥ `otp_api_timeout + 2 000 ms`.
The web app's httpx client gives up before OTP returns, surfacing as
`0 trips in 10 041 ms (timeout)` regardless of the OTP-side budget.
Until v0.1.26 ships the auto-coordination fix, **operators bumping
`otp_api_timeout` to 60s must also bump `FANOUT_TIMEOUT_MS` to 60000
via `/admin/config`**. Full diagnostic flowchart in §6.7; reference
table of every timeout in the system in §6.10.

**v0.1.23**: complete rebuild inputs inventory + per-session heap + live elapsed ticker.

Three improvements driven by feedback from the v0.1.20 rebuild panel
landing in operator hands:

1. **The Inputs list now shows every file OTP actually built from**, not
   just the `Upload` table subset. Pre-v0.1.23, refresh-from-URL didn't
   write `Upload` rows, so a NAP-imported session like `nap-fr-rail`
   would record a wildly incomplete `source_uploads` list (operator saw
   "2 files" when the build actually consumed 13). v0.1.23 walks the
   inbox subdirs (`gtfs/`, `netex/`, `osm/`) at snapshot-write time and
   computes SHA-256 of each file directly from disk. Cross-references
   the `Upload` table by sha256 — manually-uploaded files keep their
   `upload_id` and get a green `⤴ uploaded` pill; refresh-fetched files
   get a `⤓ refreshed` pill. Each entry now also surfaces `size_bytes`
   and `stored_path`.

2. **Per-session `otp_build_heap` field** with a UI dropdown next to
   OSM scope and Timezone. Same pattern as v0.1.21's `otp_timezone`:
   top-level config, validated at save via `app/otp_heap.validate_heap`,
   read by the worker each tick (no worker restart needed). Lifts the
   "SSH and edit `.env` and restart worker" workaround that operators
   hit on `nap-fr-rail` after the OOM-during-Phase-2.
   Curated dropdown values: 12g / 16g / 20g / 24g / 28g / 32g / 36g
   with labels indicating typical session shapes ("light: single
   provider, regional OSM" → "heavy: 10+ providers, cross-border").
   Default `12g` keeps legacy sessions building unchanged.
   **Rule of thumb baked into the hint**: ~2 GB per provider on a
   France-wide PBF + 6 GB for the street graph + ~10-15% JVM overhead;
   stay under VPS RAM minus 8 GB headroom.

3. **Live elapsed-time ticker** on the running rebuild card. Pre-v0.1.23
   the card showed "Started 18:46 · Finished: —" with no indication of
   elapsed time — operators couldn't tell a healthy 50-min build from a
   stuck one. The new ticker updates every second client-side
   (independent of the 5s job-list poll) so the duration cell counts
   up smoothly: "running… · 56m 9s". Stops automatically when no
   running jobs are visible to avoid burning CPU on idle pages.

**Side observation surfaced during v0.1.23 testing**: the v0.1.20
panel was reporting `2026-W19_2026-W19 #1` for the `nap-fr-rail`
build — i.e. the GTFS calendars only declared service for ISO week 19
(2026-05-04 → 2026-05-10). That's because the `source_uploads` list
was incomplete: `derive_main_version_from_gtfs` was reading from the
single ZOU GTFS that happened to be in the Upload table, not from
SNCF's nation-wide calendar. v0.1.23 fixes this implicitly by
including every GTFS in the snapshot — the next rebuild will derive
the version from whatever GTFS is alphabetically first in the inbox
(typically `sncf.zip` for FR sessions), so expect a much wider
period like `2026-W14_2026-W39`. Worth a fresh Rebuild to repopulate.

**Migration note**: existing `graph_snapshots` rows from v0.1.20-v0.1.22
keep working; they just don't have `size_bytes` or `source` on their
inputs. The renderer treats those fields as optional. To upgrade a
session's snapshot data, click Rebuild graph once — the v0.1.23 worker
records a fresh row with the complete inputs list.

**v0.1.21**: per-session OTP timezone — fixes Eurostar / multi-tz rebuilds.

OTP 2.9 refuses to build a graph that mixes agencies declaring different
IANA timezones — SNCF's GTFS says `Europe/Paris`, Eurostar's says
`Europe/Brussels`, Trenitalia France says `Europe/Rome`, etc. The build
aborts with:

> The graph contains agencies with different time zones:
> Europe/Paris != Europe/Brussels. Please configure the one to be used
> in the build-config.json

v0.1.21 plumbs the `transitModelTimeZone` field through:

- New session config field **`otp_timezone`** (default `Europe/Paris`).
  Validated at save-time via stdlib `zoneinfo`; bad values rejected with
  a 400 toast next to the dropdown.
- New **Timezone dropdown** in the Configure form, sitting just below
  OSM scope (both are build-time settings stored at the top level of
  `config`). 17 curated entries covering every European country whose
  rail data has appeared in a session — operators can also type any
  IANA name for non-European demos.
- Worker passes `OTP_TIMEZONE` as a docker `-e` to the otp-build
  container (alongside the existing `OTP_HEAP`, `OTP_OSM_SCOPE`).
- Entrypoint (`docker/otp/entrypoint.sh`) injects
  `"transitModelTimeZone": "<value>"` into the generated
  `build-config.json` whenever `OTP_TIMEZONE` is set.

**Migration**: existing sessions that don't have `otp_timezone` set
default to `Europe/Paris` — single-FR-rail sessions keep building
unchanged, no operator action required. Sessions adding non-French
agencies (Eurostar, Trenitalia FR, ICE) need to either keep
`Europe/Paris` (recommended — most VIATOR demos are anchored to FR
station search) or pick a different canonical tz for the graph via
the dropdown.

#### How OTP handles the chosen tz — verified against OTP 2.9 docs and Entur

Cross-checked our design against [OTP 2.9 BuildConfiguration §
transitModelTimeZone](https://docs.opentripplanner.org/en/v2.9.0/BuildConfiguration/#transitModelTimeZone)
and OTP issues [#2602 (How To Handle Time Zones?)](https://github.com/opentripplanner/OpenTripPlanner/issues/2602)
and [#2290 (multi-tz routing not supported)](https://github.com/opentripplanner/OpenTripPlanner/issues/2290).
Reference deployment: [Entur's national Norwegian OTP config](https://github.com/entur/otp2int-deployment-config/blob/main/helm/otp2int/templates/configmap-graph-builder.yaml)
which uses exactly the same single-canonical-tz pattern with
`transitModelTimeZone: Europe/Oslo` for cross-border NeTEx feeds. Our
design (single canonical tz, default `Europe/Paris`, dropdown of
European tz ids) is **the only OTP-supported approach** in 2.9 — no
multi-tz routing in a single graph exists today, and the OTP team
explicitly does not expect to ship one soon.

**What the chosen tz actually does** (verbatim from OTP docs): "stores
the timetables in the transit model, and **interprets times in incoming
requests**." In practice this has five operationally-visible
consequences operators need to understand:

1. **All API times — in and out — are in `otp_timezone`.** A search for
   "London → Paris on Eurostar leaving 08:01 local" with
   `otp_timezone=Europe/Paris` is interpreted by OTP as 08:01
   Europe/Paris (= 07:01 UTC). The St Pancras local-time 08:01
   departure renders as **09:01 Europe/Paris** in the GraphQL
   response. This is by design, not a bug — but it means the
   journey UI's clock is the canonical zone, not the stop's
   geographic zone. If you ever build a "local time at this stop"
   feature you'll need a stop→tz lookup at the UI layer.

2. **`agency.txt agency_timezone` becomes informational only** once
   `transitModelTimeZone` is set. Don't write any downstream consumer
   that reads it for time math — read `transitModelTimeZone` instead.

3. **Changing this field requires a full graph rebuild.** It's a
   build-time setting baked into the generated `streetGraph.obj` +
   `graph.obj`. The v0.1.7 streetGraph cache key
   (`sha256(osm.pbf):scope`) does NOT include the tz, so changing
   `otp_timezone` invalidates only the transit graph (Phase 2,
   ~5 min) — but NOT the streetGraph (Phase 1, ~25 min). So a tz
   swap is a fast cache-hit rebuild.

4. **GTFS-RT alignment**: real-time updaters interpret incoming
   timestamps against `transitModelTimeZone`. A producer publishing
   wall-clock-local timestamps in a different tz from the canonical
   one will be silently re-anchored — usually fine inside continental
   Europe (Paris/Brussels/Amsterdam/Berlin all share the same DST
   rules), risky if the producer publishes UK-local or non-EU. When
   onboarding a new GTFS-RT feed: confirm it publishes either UTC
   epoch OR wall-clock matching the graph tz.

5. **DST: safe inside Schengen rail today, risky if Eurostar London
   segments come into scope.** Europe/London has different DST
   transition dates from Europe/Paris during the spring/autumn
   shoulder. Eurostar trips on those weekends would display times
   with a 1-hour artificial offset for ~2 weeks per year. Today this
   only matters on London-side stops, and only twice yearly. Flag
   for any operator routing actual London journeys.

**Note about Eurostar's GTFS specifically**: their published feed
declares `Europe/Brussels` for ALL stops including London and Paris,
because the operating company's admin entity is Belgian. Setting
`transitModelTimeZone: Europe/Paris` is the right call for an
SNCF-anchored deployment — OTP normalises every stop-time to Paris
at build time; downstream times are consistent and correct so long
as the UI labels them clearly.

**Choosing the tz for a session** — quick rules:
- Single-country session → use that country's tz (FR → Europe/Paris,
  DE → Europe/Berlin, IT → Europe/Rome, etc.).
- Multi-country session anchored to one dominant operator → use the
  dominant operator's tz (e.g. SNCF + Eurostar + Trenitalia FR + ICE
  routing from French stations → `Europe/Paris`).
- Multi-country session with no dominant operator (a hypothetical
  pan-European search demo) → pick the country where most operators'
  passengers physically board, or `UTC` if you really want
  zone-neutral. Operators searching from Brussels would then see
  times labelled UTC; OK if your UI renders that clearly.

If you change `otp_timezone` after a session is already serving,
remember to click **Save config** AND **Rebuild graph** — the running
otp-`<sid>` container won't pick up the new value until promoted, and
the displayed times shift across the whole journey UI for that
session.

**v0.1.20**: rebuild graph panel — current build card + history.

The "Rebuild graph" panel only showed a flat table of jobs with status,
timestamps, and a 1500-char log tail. Operators couldn't tell what
*version* a build was, what *went into* it, whether it was the one
*currently serving*, or whether it was a fast cache-hit build vs. a
slow OSM-rebuild — even though `graph_snapshots` had been silently
recording most of that information schema-wise since spec §6.6.

Two changes:

1. **Worker now writes `graph_snapshots` rows on successful build**
   (`app/worker.py`). The `record_snapshot()` helper that has lived in
   `app/graph_snapshots.py` for months wasn't actually being called —
   v0.1.20 wires it up. Each successful build records:
   - `built_at`, `graph_path`, `feed_signature`
   - `timetable_main_version` / `timetable_update_version` (e.g.
     `2026-W14_2026-W39 #3`) derived from GTFS calendar.txt
   - `service_period_start` / `_end` (the calendar window the schedule
     covers)
   - `is_current` — auto-set to True; previous `is_current=true` row
     for the same session is demoted in the same transaction
     (partial unique index in Postgres enforces "at most one current
     per session")
   - `source_uploads` — list of files that went into the build
     (filename, sha256, kind)

2. **`GET /api/sessions/<sid>/rebuilds` joins the snapshot data** and
   adds `duration_seconds` + `cache_hit` (parsed from log markers
   emitted by the OTP entrypoint at lines 227-235). The admin UI's
   "Rebuild graph" panel now renders:

   - **Current build card** at the top — version label, status pill,
     "✓ serving now" badge if `is_current`, ⚡ cache-hit / ⏰ cache-miss
     pill, duration, full inputs list with feed_signature short-hash,
     and an expandable full log.
   - **History** below — every other rebuild as a collapsible
     `<details>` row (same accordion pattern as the v0.1.19 provider
     cards). Summary line is one row of pills + version + timestamp +
     duration; expand to see inputs and full log.

   Live polling: while any job is in `running` or `pending` state the
   panel re-fetches every 5 s. Polling stops automatically when nothing
   is running, or when the operator collapses the session row.

**Limitation worth knowing**: today's `Upload` table only holds
manually-uploaded files — refresh-from-URL doesn't write rows there.
So a session built purely from refreshed providers (e.g. `nap-fr-rail`
populated via NAP) will record an empty `source_uploads` list. The
build still gets the rest of the snapshot fields (version, period,
is_current, cache_hit). v0.1.21+ may extend the refresh path to
record Upload rows so the inputs list is complete.

**Backfill**: existing sessions that have successful builds from
before v0.1.20 won't have snapshot rows, so the "Current build" card
will fall back to the most recent successful job and label it
`(no snapshot — legacy build)`. **One fresh Rebuild click after the
deploy** populates the table going forward.

**v0.1.19**: per-provider status pills on each provider card.

After bulk-importing 12 providers from the NAP, the admin UI showed
**zero state** on each card — operators couldn't tell which feeds had
actually been pulled into the inbox vs. which were still pending the
next "Refresh providers" click, nor whether previous attempts had
succeeded or failed. v0.1.19 adds a status pill to every provider card's
summary row.

- **Four states**: `ok` (green ✓ + size + age), `stale` (amber ⏰, file
  older than 24 h), `pending` (grey ⏳ "Never fetched"), `error` (red ⚠
  "Last refresh failed").
- **No new tables**: state is derived live from
  `/data/inbox/<sid>/{gtfs,netex}/<feed_id_lower>.zip` (file exists +
  mtime + size) plus the most recent
  `session.sources.refreshed` / `session.provider.refreshed` audit row
  (used to disambiguate "never attempted" from "attempted and failed").
- **New endpoint**: `GET /api/sessions/<sid>/providers/status` returns
  `{<feed_id>: {state, fetched_at, size_bytes, error_hint}}`. The UI
  hits it on session-row expand and after every Refresh click.
- **Freshness window**: 24 h, hard-coded in v0.1.19. Operator-tunable
  later if there's a real ask — most use cases are "fetch daily, alert
  if older."

Pills update live after `Refresh providers` and per-provider
`Refresh this provider` clicks — no page reload needed. Cards added
mid-session via "+ Add provider" gain their pill on save.

**Limitation worth knowing**: when a refresh attempt fails the audit
log only stores task **keys**, not the error reason. The pill shows
"Last refresh failed — click Refresh to see why"; clicking the
per-provider Refresh button returns the actual reason in the toast.
A future v0.1.20+ may move this to a dedicated `provider_fetch_status`
table written by ingestion, with sparkline-grade history; v0.1.19 is
the deliberate "ship the obvious thing first" version.

**v0.1.18**: NAP-import dropdown — bug fix + label rename, bundled.

Two operator-visible problems with the **Import from NAP** modal landed
in one release:

1. **Dropdown was stuck on "Loading…" forever.** Latent bug since v0.1.8:
   `app/templates/admin/sessions.html` called an `escHTML()` helper in
   `napLoadCatalogues` / `napRenderResult` that was **never defined** —
   only its sibling `escAttr()` existed. The browser threw
   `ReferenceError: escHTML is not defined` mid-render and the dropdown
   never populated. v0.1.13's "show errors instead of spinning" fix was a
   different code path, so it didn't catch this one.
   - Fix: define `escHTML()` next to `escAttr()`. Standard HTML-text
     escape (`&<>"'` → entities). No behaviour change for any other code
     path — the function had simply never run before.
   - Trip-wire: new `tests/unit/test_sessions_template_js.py` parses the
     template and asserts every helper referenced in `JS_HELPERS` is
     also defined. Catches the same class of bug at CI time.

2. **Dropdown label said "Catalogue" — nobody knew what it meant.**
   Renamed to **"Available NAP APIs"**. The corner link "manage
   catalogues ↗" became "manage list ↗". Empty / error placeholders
   follow the same vocabulary ("No NAP APIs available yet").
   - **Internal names unchanged on purpose**: the `nap-catalogue` element
     id, the `/api/admin/nap-catalogues` route, the `NAP_CATALOGUES` JS
     module variable, the `/admin/nap-catalogues` admin page route, and
     the `nap_catalogues` DB table all keep their existing names.
     Renaming any of those would force every bookmark, audit-log search,
     and direct-link shortcut to update for zero operator-visible benefit
     beyond what the label change already gives.

Verification after deploy: hard-refresh the **Import from NAP** modal.
The first row should read **"Available NAP APIs"**, the dropdown should
populate with your registered NAPs (e.g. *France NAP
(transport.data.gouv.fr)*), and the DevTools console should be clean.

**v0.1.15**: dynamic nginx upstream — fixes the 502-after-deploy bug.

- nginx now uses Docker's embedded DNS (`127.0.0.11`) with a 10 s cache
  to re-resolve `web` and `otp-<sid>` hostnames at request time,
  instead of caching IPs at config-load time. Recreating the web
  container (every `docker compose up -d web`) used to give it a new
  internal IP that nginx kept missing → 502 Bad Gateway until you ran
  `docker compose restart nginx`. With v0.1.15 you no longer need that
  step — nginx picks up the new container within ~10 s on its own.
- Per-session OTP upstreams (`/otp/<sid>/`) get the same treatment via
  `app/sessions_orchestrator.py::render_nginx`. Restarting an OTP
  container during a session swap stops 502'ing too.

**Behaviour change for deploy procedure**: drop the `docker compose
restart nginx` step from any post-deploy runbooks. The new pattern is
self-healing.

**v0.1.14**: split provider refresh from OSM refresh — fixes the
recurring "I added a GTFS feed and now I'm waiting 30 min for OSM" pain.

- **"Refresh providers"** (renamed from "Refresh all sources") downloads
  every provider URL — timetables, MCT, stations CSVs — but **never** the
  OSM PBF. The streetGraph.obj cache stays valid → next rebuild finishes
  in ~5 min instead of ~30.
- **"⚠ Refresh OSM"** (new, amber-coloured button next to it) re-fetches
  just the PBF. Shows a confirm dialog spelling out the cost ("≈25 min
  added to next build"). You'll click this maybe quarterly when Geofabrik
  ships an OSM with a relevant fix; otherwise leave it alone.
- **Three-generation rotation**: before each OSM refresh, the previous
  PBF is preserved as `osm.pbf.old.1` (existing `.old.1` → `.old.2`,
  oldest dropped at `.old.3`). One-command rollback if a fresh PBF
  regresses: `mv osm.pbf.old.1 osm.pbf` on the VPS, then click Rebuild.
- **Audit trail**: provider and OSM refreshes write distinct audit rows
  (`session.sources.refreshed` vs `session.osm.refreshed`); the OSM one
  flags `invalidates_street_graph_cache: true` so monitoring can alert.

**Behaviour change for CLI callers**: `POST /sources/refresh` no longer
includes the OSM PBF (use the new `POST /sources/osm/refresh` instead).
The UI button rename is the operator-visible part; the API change is
documented in the endpoint docstrings.

**v0.1.13**: NAP UX polish + inline credential creation:

- **Inline credential creation** in the NAP catalogue form — no more
  alt-tabbing between `/credentials` and `/admin/nap-catalogues`.
  The "+ Create new" button next to the credential dropdown opens a
  sub-form; on save the new credential is created (owned by you,
  reusable elsewhere) AND pre-selected in the catalogue form.
- **Stuck "Loading…" bug fixed** in the Import-from-NAP modal.
  Three terminal states now: error (with HTTP code + role hint),
  empty (with link to add one), found N (populates dropdown).
- **Help expander on /credentials** explains the connection between
  credentials and the two places they get used (NAP catalogues +
  provider URLs in sessions). Resolves the most common confusion
  ("I made a credential, where do I use it?").

**v0.1.12**: NAP catalogue picker + accordion + import-time picker:

- **NAP catalogues** (Top nav → **NAPs**, platform_admin only). A new
  table holds pre-configured NAP endpoints — name, URL, default country,
  default modes, optional credential reference. Comes seeded with the
  France NAP. Add Germany Mobilithek / Swiss data.ch / Italian
  trasportiamo.it as your demonstrator expands.
- **Import modal: catalogue dropdown** replaces the old free-text URL
  field. Selecting a catalogue auto-fills country + modes from its
  defaults. Authenticated NAPs (🔒 in the dropdown) have their
  credential applied server-side; the operator never sees the secret.
- **Picker checkboxes in the Preview**. Each row has a tick — header
  checkbox toggles all. Confirm sends only the ticked subset
  (`include_dataset_ids` filter). No more all-or-nothing imports.
- **Provider-card accordion**. Cards default to collapsed (only the
  first one open) — no more wall-of-forms when a session has 10+
  providers. New "Expand all / Collapse all" toolbar at the top of the
  Providers list. Newly-added cards via "+ Add provider" open by
  default (the operator just clicked Add — they want to see the form).
  The × of a card asks before it removes the provider, and names it. The
  removal is saved by **Save config** only: before that, reloading the page
  brings a saved provider back (and drops any other change not saved yet).

**v0.1.11**: worker timing knobs in the UI + header polish:

- **Worker timing** card in Admin → Configuration with two new editable knobs:
    - `REBUILD_DEBOUNCE_SECONDS` (default 1800 = 30 min). Was previously
      `.env`-only as `DEBOUNCE_SECONDS`; the worker now live-reads from
      `platform_config` (30 s cache TTL, no restart needed). **Set to 0
      for "rebuild starts on click"** — main fix for the "I clicked
      Rebuild and nothing happened for half an hour" complaint.
    - `WORKER_TICK_SECONDS` (default 15). Previously hardcoded in
      `app/worker.py`. Lower = rebuilds start sooner after their debounce
      window expires; higher = less DB chatter.
- **Header role badge** showing each user's current role (red =
  platform_admin, amber = content_manager, steel = end_user) on the
  right side of the nav.
- **Version badge** capitalised: `V0.1.11` instead of `v0.1.11` in the UI
  (the canonical lowercase form is preserved at /healthz/version and on
  the OCI image label, so tooling that parses the version is unaffected).
- **Config UI fix**: long parameter labels (e.g. `MASTER_STATIONS_REFRESH_DAYS`)
  no longer truncate to `MASTER_STATIONS_REFRESH_DA…`.

**v0.1.10**: per-user encrypted API credentials. See §9 below for the
operator workflow.

**Still queued**:

1. **Fix `maxAccessEgressDurationForMode` field name** for OTP 2.9 —
   currently silently ignored, so the access/egress walking bound isn't
   enforced. Hits when the destination is far from any transit stop.
2. **Credential picker dropdown in sessions.html** — completes the v0.1.10
   credential UX. Today operators must PATCH the API directly to attach a
   credential id to a provider URL.
3. **`OTP_BUILD_TIMEOUT_MINUTES`** — currently no timeout; a stuck build
   can block the next one indefinitely. Add as a third key in the Worker
   timing card.

When you tackle any of these, the release process is exactly §2.3.

---

## 9. API credentials (v0.1.10)

VIATOR consumed only fully-public feeds until v0.1.10. SNCF GTFS-RT,
Swiss SBB, most German VRRs and many private operator feeds need an HTTP
auth header or API-key query string. v0.1.10 adds a per-user credential
library that you attach to provider URLs.

### 9.1 Add a credential

Top nav → **My credentials** (visible to every logged-in user) →
**＋ New credential**.

Fill in:

| Field | What |
|---|---|
| **Friendly name** | Picker label, must be unique per user. e.g. `SNCF prod key`, `My Trenitalia token` |
| **Auth scheme** | One of: bearer, basic, query, header (see below) |
| **URL parameter / Header name** | Only for `query` (the URL key, e.g. `apikey`) and `header` (the HTTP header name, e.g. `X-API-Key`) |
| **Secret value** | The plaintext. AES-256-GCM-encrypted on save; never shown back to anyone |
| **Note** | Optional reminder, e.g. `expires 2027-01` |

Auth schemes:

- **bearer** — `Authorization: Bearer <token>` header. Most common for
  modern OAuth-y APIs. Plaintext is the token alone (no `Bearer ` prefix
  — VIATOR adds it).
- **basic** — `Authorization: Basic <b64(user:pass)>`. Plaintext format
  is `username:password` (literally, with the colon).
- **query** — appends `?<param>=<value>` to the URL. e.g. SNCF
  GTFS-RT uses `?apikey=...`.
- **header** — custom HTTP header. Plaintext is the value; the param
  field is the header name.

### 9.2 Attach to a provider URL

Admin → Sessions → click into a session → expand a provider card. Each
URL field has a paired "credential" dropdown that lists *your* saved
credentials by name. Pick one (or leave "(none)" for anonymous fetch).

The same credential can be attached to:

- `timetable.url` (the GTFS / NeTEx feed)
- All three `gtfs_rt.*` URLs (one credential covers alerts +
  trip_updates + vehicle_positions — they're virtually always on the
  same domain with the same auth)
- `mct_url`
- `stations_csv_url`

When the session refreshes a URL with a credential attached, VIATOR
decrypts at request time, applies the auth, and stamps `last_used_at`
on the credential.

### 9.3 Rotation, deletion, JWT_SECRET rotation

- **Rotate**: My credentials → click **Rotate secret** on the row →
  paste the new value. The friendly name and any session attachments
  stay intact.
- **Delete**: My credentials → **Delete**. Sessions still pointing at
  the deleted credential will start failing refresh with
  `credential not found` until you detach or re-attach a different
  credential. That's intentional — silent fallback to anonymous would
  be worse.
- **JWT_SECRET rotation**: rotating `JWT_SECRET` in `.env` (rare —
  invalidates every JWT cookie too) breaks AES-GCM authentication on
  every stored credential. Refresh will surface
  `credential X cannot be decrypted (JWT_SECRET rotated)`. The fix is
  to delete affected credentials and have users re-create them. There
  is no recovery key.

### 9.4 What's NOT credential-protected

Audit log records credential.{created,updated,deleted} events including
the credential's id, name, auth_type, and changes — but **never** the
plaintext secret. The audit row's metadata for a rotation looks like
`{"changes": {"secret": {"rotated": true}}}`, no actual value.

The decrypted secret is only ever materialised in two places:
1. Just before an `httpx.AsyncClient` call in
   `app/api/admin/sessions.py::_refresh_one_task`, used immediately, not
   logged.
2. Just before writing `router-config.json` for OTP, in
   `app/worker.py::run_build`, also used immediately.

OTP itself sees the auth (it's what makes the GTFS-RT URLs reachable);
that's unavoidable since OTP fetches them at runtime.

---

## 10. One-page reference

```
RELEASE                       DEPLOY                       VERIFY
───────                       ──────                       ──────
git tag -a vX.Y.Z -m "..."    cd /opt/viator/docker        curl -s http://host/healthz/version
git push origin main          sed -i 's/^VIATOR_VERSION    Browser: v badge in header
git push origin vX.Y.Z         =.*/VIATOR_VERSION=vX.Y.Z   docker inspect viator-web-1 \
gh run watch <id>              /' .env                      --format '{{index .Config.Labels
                              docker compose pull web        "org.opencontainers.image.version"}}'
                                worker otp-build
                              docker compose up -d
                                web worker

ROLLBACK                      BACKUP                       MONITOR
────────                      ──────                       ───────
sed -i 's/^VIATOR_VERSION     pg_dump → off-VPS daily      docker compose logs -f web worker
=.*/VIATOR_VERSION=vX.Y.(Z-1) Restore drill quarterly      df -h /var/lib/docker
/' .env                                                    free -h (during builds)
docker compose up -d                                       certbot renew --dry-run (weekly)
  --force-recreate web worker
```

---

## 11. Station mapping module (optional)

VIATOR can take its journey-page station suggestions from the Multimodal
Station Mapping module (MSMM), a separate service on the same Docker network.
It is optional: **VIATOR works without it.**

Two settings in `/opt/viator/docker/.env`, read by the `web` and `worker`
containers (the worker since MSMM decision 6, 11.3):

| Setting | Value |
|---|---|
| `STATION_MODULE_URL` | the module's address inside the Docker network: `http://msmm-web:8000` |
| `STATION_MODULE_TOKEN` | the module's machine token: the same value as its `MSMM_INTERNAL_TOKEN` |

- **Where the token comes from.** It is generated on the server, on the
  module's side, and copied from the module's `.env` into VIATOR's without
  being shown (step 9 of "Brancher VIATOR sur le module (étape 2)" in the
  module's deployment runbook). It is never typed by
  hand, never committed, never put in GitHub, never pasted elsewhere.
- **Empty means "not used".** The module is used only when **both** settings
  are set. With either one empty, VIATOR makes no call to the module: the
  journey typeahead serves VIATOR's own station list, the journey page shows
  no licence notice, and the menu shows no "Stations (MSMM)" link.
- **When it is used**, every logged-in user's typeahead asks the module first;
  `/journey` shows, under its title, the module's statement and the licence of
  each of its sources; platform administrators get a "Stations (MSMM)" link in
  the menu to the module's screens at `/msmm/`.
- **Signing in from a link.** A page that needs a login sends you to
  `/login?next=<page>`; after signing in you return to that page only when
  its address has no query string (and is a plain path of this site);
  otherwise you land on your role's default page (`/admin/users` for a
  platform administrator, `/journey` for the others). This does not depend
  on the module's settings.
- **If the module fails** (stopped, slow, a wrong token, an error), VIATOR
  falls back to its own station list and drops the notice; after a failure
  that says the module is unreachable or misconfigured, it makes no call to
  the module for 30 seconds. The `web` log says why, one line per fallback:
  `station_module.fallback reason=<word>` (`off`, `timeout`, `network`,
  `status_<n>`, `busy`, `shape`, `paused`), never the token and never the
  typed text. A text the module refuses (its 422) is not a failure and
  falls back to nothing: it is logged as `station_module.refused
  reason=status_422` (11.1). The hub
  station-code buttons (11.2) log their own failures the same way, as
  `station_module.lookup_failed`, `station_module.near_failed` and
  `station_module.admin_search_failed`, and the country check of sessions
  (11.1) as `station_module.countries_failed`; none of them starts the 30
  seconds without calls.
- **After changing either setting**, recreate the `web` **and `worker`**
  containers so they read the new environment, from `/opt/viator/docker`,
  when no graph build is running (the Sessions page shows none "running":
  recreating `worker` stops a build in progress):
  `sudo docker compose up -d --force-recreate web worker`. A
  `docker compose restart` keeps the old environment. A `worker` left on an
  old token is refused (403) once the module drops that token, and then
  builds its MOTIS graphs without waiting for the station build, with a
  warning (11.3). The module's runbook says the same in "Changer le jeton"
  (before its step 3) and "Retirer, côté VIATOR".
- **To stop using the module**, empty `STATION_MODULE_URL` and recreate `web`
  and `worker` the same way.

### 11.1 Who is the reference for a station (MSMM step 3)

- **The station module is the reference** for what a person sees and picks:
  names, positions and codes. **Station edits are made only in the module**,
  on its reference screen (platform administrators only). VIATOR has no
  station edit and no drift queue any more, for content managers and
  administrators alike. A content manager who finds a wrong station tells an
  administrator.
- **VIATOR's `master_stations` stays as the Trainline list**: the fallback
  when the module does not answer, and the key of VIATOR's internal joins
  (the federated planner, `stations_xref`), which stay on Trainline's codes
  for now (VIATOR issue #331). The daily Trainline import (04:00 UTC) keeps
  it fresh, as does **Refresh from Trainline** on the Stations page. No
  station of the module is copied into it.
- **The country check of sessions.** Creating a session with providers,
  saving a session's providers (Save config), the bulk import from a NAP
  and `scripts/session_providers.py --add` check the country each provider
  declares. A country passes when VIATOR's Trainline list has stations in
  it, **or when the station module serves stations in it** (the module's
  design, decision D-R12 B): VIATOR asks the module for the countries of
  its served stations only when the Trainline list lacks one, and keeps the
  answer one minute. Only the countries a save adds are checked: a country
  already among the session's saved providers passed when it was saved,
  and is never refused later because the module is down (the warning that
  the OSM file may not cover a country still looks at every declared
  country).
- **A new country** (one neither knows yet, such as a first Estonian
  feed): the module serves a country only after it has received a feed of
  it from VIATOR and an administrator accepted that feed there, and VIATOR
  sends the feed only once the provider is saved. So, **when VIATOR uses
  the station module, the save is accepted with a warning** (a toast on
  the page, `X-Warnings` in the answer, a line of `warnings` for the bulk
  import): "New country ['EE']: … Its stations will come from the station
  module once the feed is accepted there …". Then: **Refresh** the
  provider (its stop extract is sent to the module), **accept the feed**
  on the module's Timetable feeds screen, let the module's station build
  run (a Rebuild graph asks for one), and the country is served. When the
  module did not answer at the save, the country is taken as new too
  (never as served on a guess). **When VIATOR does not use the module**,
  nothing but the Trainline list could give the country its stations: the
  save is refused as before (409 `missing_master_stations_for_countries`,
  advice: refresh from Trainline).
- **The graph build checks it again, and builds.** Before building a
  session's graph (after the stop extracts were sent and, for MOTIS, the
  module's station build waited for), the worker checks every country the
  session declares the same way. A country neither the Trainline list nor
  the module knows **never stops the build** (the graph reads no station
  list; such a country routes by coordinates, and the module never stops a
  rebuild): the job's log gets, at once, `[viator] warning:
  missing_master_stations_for_countries ['EE']: routes by coordinates until
  the station module serves it; accept the feed in the module and let its
  station build run.`, the job ends **done**, and the worker's log says
  `rebuild.country_unserved session=<sid> countries=EE checked=true`. When
  the module did not answer, the same with "not checked" (`checked=false`):
  up or down, the build goes on. Without the module, the warning says to
  import the country from Trainline. The `web` log says
  `station_module.countries_failed reason=<word>` whenever the module did
  not answer.
- **A lasting notice on the Sessions page.** Each session that declares
  such a country shows "⚠ country not served" beside its name and, in its
  detail, "New country EE: not yet served by the station module. It routes
  by coordinates until its feed is accepted in the module and the module's
  station build has run." It is worked out at each load of the page (the
  declared countries, the Trainline rows, the module's countries: nothing
  is stored) and goes away by itself once the module serves the country.
  The warning of a save that adds such a country also stays in that notice
  after its toast is gone.
- **A text the module would refuse is not sent.** The typeahead and the
  Stations page search a text of 3 to 100 characters that still holds 3
  once the module reads its punctuation (`, ; : . / \ ( ) [ ] { } " ! ? * +
  &`, the quotes « » ‹ › “ ” „ ‟ ‚ ‛, … ¡ ¿ ⁄), hyphens and apostrophes as
  spaces. "St.", "---" or "( )" are answered as a text too short is: no
  call to the module, no Trainline list, no warning in the log (the
  Stations page says what to type). VIATOR mirrors the module's rule
  exactly; should the module still refuse a text, VIATOR answers the same
  way (never with the Trainline list) and logs `station_module.refused
  reason=status_422` at WARNING, never the text. That line means VIATOR's
  copy of the module's rules has drifted from the module's (a module
  release changed them): tell the developers.
- **The Stations page** (`/admin/master/stations`, platform administrators
  and content managers) is a search page: one field (at least 3 letters or
  digits; punctuation, hyphens and apostrophes don't count),
  at most 10 results, no list, no paging, no total. Each search goes to the
  module first and counts on the person's own limits there, the same counters
  as his journey typeahead. Each result says where it comes from: **MSMM**, or
  **Trainline** when the module is not used or did not answer (a notice says
  so). When VIATOR uses the module, a platform administrator gets an "open in
  the module" link on each MSMM result that has a code. Nothing can be
  edited on the page.
- **What an MSMM result shows** (the contract with the module, phase 2),
  besides its name, country, code and position:
  - **VIATOR id**: the module's own identifier of the station, two letters,
    a hyphen and five digits (`ZZ-99999` in the examples). An id is never
    reused for another station (when the module merges two stations, the
    id of the one merged in names the survivor: VIATOR then keeps the
    survivor's id) and is never a station code. A station may have an id and **no code**
    (the module serves such stations from a later release): its Code
    column shows "—", and a journey from or to it is searched by its
    position, as for any station without a code.
  - **Code origin**: where the station's code comes from, in words:
    "corrected by hand in the station module", "copied from MERITS",
    "derived by a proven rule of the station module", "from the Trainline
    list" or "declared by a timetable feed"; "not given by the module" when
    the module gives no origin (a module older than this contract), "no
    code" for a station without one.
  - **Licence**: the licence of the station's name, position and code, one
    line each that has one (such as `odbl:trainline` for a code from the
    Trainline list), each **marked "(share-alike)"** when that value is
    under a share-alike licence (reusing it means sharing alike), then the
    **attribution** a timetable feed asks for, one line each. These texts
    come from third parties: the page shows them as plain text. VIATOR
    leaves out a tag over 100 characters and an attribution text over 500
    characters (four kept at most), and any of them that holds an invisible
    or control character (a control, a text-direction or zero-width mark, a
    byte order mark, a line or paragraph separator); the rest of the licence
    is kept, and a value under a share-alike licence keeps its mark even
    when its tag was left out ("tag unreadable (share-alike)"). "—" when the
    module gives no licence; "given by the module but unreadable" when it
    gives one of which nothing can be read.
  A Trainline result shows none of these ("—").

#### The archive of the edits made in VIATOR

The release that removed VIATOR's station edits runs one database revision
(`20261010_1200_edit_archive`) when the `web` container starts.
**Take a database backup before deploying it** (5.2): it changes rows. In
one transaction it copies every station row an operator had edited
(`source = 'manual'`), with its pending drift row, and every other station
that has a pending drift row, into the table `master_stations_edit_archive`;
then it hands the edited rows back to the Trainline import
(`source = 'trainline'`) and empties the drift queue. Nothing is deleted: the
archive stays, and no screen shows it.

**The next import does not undo every edit.** It overwrites a field only when
Trainline's CSV has a value for it (empty cells are skipped, and a parent is
set only when the CSV names one), and it never deletes a row. So an edit that
filled a field Trainline leaves empty (an operator code such as `db_code` or
`trigramme_sncf`, a position, a parent) stays in the fallback list, now marked
`trainline`; and a row whose code Trainline no longer carries keeps all its
edited values. The revision does not clear them, because Trainline's own
values are not known to it.

The `web` start log gives the count, in one line:
`station edit archive: <n> station row(s) archived in master_stations_edit_archive; ...`.
If it is not 0, list the archive, from `/opt/viator/docker` (read only):

```bash
sudo docker compose exec -T postgres psql -U viator -d viator -c "SELECT a.uic, a.station->>'name' AS edited_name, a.station->>'country_iso' AS country, a.drift_fields, a.archived_at FROM master_stations_edit_archive AS a ORDER BY a.uic"
```

After the first import that follows, this line lists the edited rows with
at least one of `name`, `country_iso`, `latitude`, `longitude`,
`trigramme_sncf`, `db_code`, `parent_uic` that still holds its archived
value, and names those fields (`still_as_edited`). The archive does not say
which fields the operator changed, so a field listed may simply be one
Trainline gives the same value; compare with the module before acting.
Stations that were never edited (a drift row on a non-`manual` station) are
not listed:

```bash
sudo docker compose exec -T postgres psql -U viator -d viator -c "SELECT uic, edited_name, still_as_edited FROM (SELECT a.uic, a.station->>'name' AS edited_name, array_to_string(ARRAY(SELECT f FROM unnest(ARRAY['name','country_iso','latitude','longitude','trigramme_sncf','db_code','parent_uic']) AS f WHERE a.station->f <> 'null'::jsonb AND to_jsonb(s)->f = a.station->f), ', ') AS still_as_edited FROM master_stations_edit_archive AS a JOIN master_stations AS s ON s.uic = a.uic WHERE a.station->>'source' = 'manual') AS t WHERE still_as_edited <> '' ORDER BY uic"
```

For each edit that matters, find the station in the module by its search and
correct it there with a hand correction; or let it go. To undo the whole
step, the revision's downgrade (`alembic downgrade 20261009_1200_hub_uic`
in the `web` container, after reverting the release) writes the archived
values back over what an import wrote since, with each row's own archived
`source` (`manual` for every edited row), recreates the drift rows and drops
the archive. A restored parent that names a station deleted since would make
the downgrade fail and roll back whole; no code deletes a station.

### 11.2 Station codes of the coverage hubs

On the network coverage page, **Manage hubs** shows two buttons when VIATOR
uses the module (platform administrators only):

- **Propose station codes** looks at up to 10 hubs without a code a click,
  in the matrix order (fewer when the name searches below add calls, see
  the limits at the end). For each hub it asks the module for its stations
  **within 300 m of the hub's position** (latitude and longitude) first:
  the module's names often differ from the hubs' own. One station is shown
  with a tick box, not ticked: tick it to keep it; two to five are a choice
  ("Leave it" chosen at first). Each station says where it comes from
  ("by position" or "by name") and how far it stands from the hub (in m
  below a kilometre, else in km).
- **When the position search returns no usable station**, the hub's
  **name** is searched in the module instead (one more call), as the name
  is stored. Example: a hub stored about 560 m from its station is found
  this way. The panel then says "No station returned by the position
  search; found by its name instead". A station found by name is **always
  a choice** ("Leave it" chosen at first), never a single tick box, even
  alone and close by: make sure it is the hub's station before saving. The
  results are listed nearest the hub first, five at most:
  - within 300 m: no warning;
  - farther than 300 m (measured exactly, shown rounded up: a station at
    300.4 m reads "301 m"), each with a warning such as "Warning: Found by
    name, 1.2 km from the hub's position — check before saving": make sure
    it is the hub's station, or correct the hub's position;
  - more than 50 km away: not listed (a station of the same name in another
    town), but the panel says how many were left out ("1 more station found
    by name stands over 50 km ..."): check the hub's position.
- **When the full name finds nothing to list either**, the name is
  **shortened word by word** and searched again: without its last word,
  then without its last two, down to its first word, three more searches
  at most. Words end where the module's search splits them: at a space,
  a hyphen or a dash (-, ‐, ‑, ‒, –, —, −), an apostrophe or quote
  (', ‘, ’, ʼ, ` and ´), or a mark of punctuation the module reads as a
  space (`, ; : . / \ ( ) [ ] { } " ! ? * + &`, « » ‹ › “ ” „ ‟ ‚ ‛, … ¡ ¿
  ⁄; MSMM v0.3.6 or later). So a hub named "Zzcity Saint-Zzname"
  is searched as "Zzcity Saint-Zzname", then "Zzcity Saint", then
  "Zzcity"; "Zzcity, Zzquarter" as "Zzcity, Zzquarter", then "Zzcity".
  When a long name has a mark of punctuation, the text before the first
  one (usually the town) is always among the three: "Zzcity-Zzname, Zzgare
  de Zzsaint-Zzname" is searched as "Zzcity-Zzname, Zzgare de Zzsaint",
  "Zzcity-Zzname, Zzgare de" and "Zzcity-Zzname". The full stop of an
  abbreviation (after a word of 3 letters or fewer, as in "St.") does not
  count, and the text must hold a word of 4 letters or digits or more: for
  "St. Zzname, Zzgare Zznord Zzost Zzwest" the third search is
  "St. Zzname". This finds
  a station the module names differently (for example with "St" for
  "Saint", or a building's name added: "Zzcity-St-Zzname - Building"). A
  shortened form is not sent when it holds fewer than 3 letters or digits
  (a hyphen, an apostrophe, ʼ included, or a mark of punctuation is not one),
  or when it ends with a one-letter word (such as the "d" of
  "Zzcity-d'Zzname"); a form never repeats the full name or another form.
  A name too long to search whole (over 100 characters) is still searched
  shortened. When the module refuses a text as one it does not take, that
  form counts as finding nothing and the next one is tried, so one hub
  never stops every click. Such a refusal is logged at WARNING
  (`station_module.admin_search_failed reason=status_422`): it means the
  rules VIATOR copies from the module have drifted from the module's. The first form that finds a station within 50 km
  stops the shortening; one that only finds stations beyond 50 km does
  not, and those are counted once each in the "over 50 km" sentence.
  The panel says which text found each station ("by the shortened name
  «Zzcity»", and above them "Neither the position search nor the hub's
  full name found a station; the shortened name «Zzcity» found these
  instead, a looser match"). Such a station follows the same rules as one found
  by name: always a choice, nearest first, five at most, a warning beyond
  300 m ("Warning: Found by the shortened name «Zzcity», a looser match,
  1.2 km from the hub's position — check before saving"). A shorter name
  matches more stations: make sure it is the hub's station.
  When nothing is found, the panel says so (and how many shortened forms
  were tried): check the hub's position, or type the code in the hub form.
  A name with fewer than 3 letters or digits is not searched, and the
  panel says so.
  **A hub that never finds anything** (its station is missing from the
  module) is looked at again on each new round of **Propose station
  codes**, at its worst cost (up to 5 calls) every time: deactivate it if
  it is not needed, or type its code in the hub form if you know it.
- **A hub whose stored position is not a usable number** shows "no usable
  position": its position is not sent, but its full name is searched, and
  each station found is listed with a warning that the distance is
  unknown. Its name is **not shortened**: without a distance, the stations
  of a single word could not be ordered or filtered.
- Nothing is stored before **Save ticked codes**, which checks the codes
  with the module first. It also stores the station's **VIATOR id** (the
  module's identifier, 11.1) beside the code, as the hub's
  "· VIATOR id ZZ-99999" on its row: always the current one (when the id
  asked was merged into another station, the one it was merged into). A
  station the module serves without a code is offered by its VIATOR id and
  saved without a code. Typing a code in the hub form clears the VIATOR id
  (it named the station of the code before); the hub form also offers
  **Forget the station module's VIATOR id** for a hub that has one (its
  code stays). A hub changed by someone else while the module was asked
  (a code typed, another station saved) is not saved over: the panel says
  "changed meanwhile (propose again)".
- **Check station codes** re-reads up to 20 hubs a click: by their VIATOR
  id when they have one (the module then names the code it gives that
  station, which may differ from the hub's own: the hub keeps its code),
  else by their code. Every hub checked is listed, with the **origin of its
  code** and the **licence** of its station (share-alike marked, the
  attribution texts), **read from the module at that moment**, never
  stored. It changes no code. It writes only VIATOR ids: an id the module
  says was merged into another moves to that one (the panel says so), and
  a hub without an id takes the one the module serves its code under. A
  hub changed meanwhile is not written ("changed while the module was
  asked … check it again"). When the module no longer answers a hub's id
  and the hub has a code, the code is asked in a second lookup (up to 20
  more calls on your limits) and shown, with "The station module no longer
  answers VIATOR id …": the hub keeps the id; confirm the station again or
  forget the id. When that second lookup fails (a limit, a timeout, an
  error), the hub is shown as not answered, with the time to wait the
  module gives, never as not served, and nothing is written for it. When the module does not answer, the panel says so and
  the hubs work as before (the coverage runner never asks the module).
  With a module older than this contract the check and the save ask by
  code only, as before; when a hub has an id, that module refuses the first
  lookup (a 422) and the codes are asked again: two lookups a click, each
  key counted.

Each hub looked at is one call on your own limits at the module, and also on
the module's limits for this call (by default 30 a minute and 200 a day for
one person, 500 a day for everybody); each name search (the full name, and
each shortened form) is one more call on your own limits (by default 60 a
minute and 2,000 a day), not on this call's. One hub thus costs 1 to 5
calls (1 position + 1 full name + 3 shortened names; a hub without a usable
position only its full name's search). A click looks at the next hub only
when that hub's worst case still fits in 15 calls: it looks at 10 hubs when
their positions find stations (10 calls), and at 3 when every search finds
nothing (15 calls); when it stops before 10 hubs the panel says so ("Looked
at 3 hubs this time …"): click "Propose for the next hubs" for more. So four
**Propose** clicks in a row fit in your 60 a minute even at their worst
(before the shortening a click could make 20 calls, so three filled the
minute); a **Check** click is still up to 20 calls. Clicks whose positions
find stations make 10 calls of this call each: three pass in a minute,
and a fourth waits for this call's own limit (as before). With its **Save ticked
codes** (one call a code) a click is at most 25 calls. At a
limit the click stops and keeps what it found, without trying the
remaining shortened forms, and says how long to wait
(in seconds, minutes or hours). When the limit is one of this call's own, only **Propose
station codes** (and its "next" button) waits, for the time the module
gives, or until midnight UTC for a daily one ("try again tomorrow
(UTC)"); you can still save the codes already shown and check stored
codes, and your searches go on. When it is a limit of every call, all the
buttons wait for the time the module gives. This needs a module that
answers this call (MSMM v0.3.4 or later); with an older one the button
says so ("needs MSMM v0.3.4 or later") and proposes nothing.

#### Adding or editing a hub by picking its station (#398)

When VIATOR uses the module, **+ Add hub** (and the ✏️ of a hub) opens with
**Pick the station in the station module** at the top:

1. **Country**: the module's countries (the list it serves stations in);
   when the module does not answer, VIATOR's own list, and the dialog says
   so. Every country VIATOR bundles has its name, here and in the hubs
   list's country headers (`BG · Bulgaria`, `RS · Serbia`, `XK · Kosovo`).
   The country of the hub (or of the "+ Add" you clicked) is chosen at
   first. A hub saved with a code the list does not hold (`UK` instead of
   `GB`, say) gets no country chosen: the dialog says so, and you pick one.
   On ✏️ the picker is greyed out until the hub's fields are loaded.
2. **City or station name**, 3 characters or more. A short pause in typing
   (or Enter) searches the module in that country and lists at most 10
   stations, each with its country, code (or "no code"), VIATOR id and
   position. Tab or the arrow keys (from the name field) move through the
   list; Enter or a click picks one. The same text in the same country is
   not searched twice in a row.
3. **Picking a station fills in** the name, a short label (12 characters at
   most), a slug (new hub only: lowercase and hyphens, made unique among
   every hub, the soft-deleted ones included, by adding `-2`, `-3`, …), the
   latitude, the longitude, the country and the station code. Check the
   short label and the slug; both stay editable before you save, and the
   slug cannot change once saved (as before). Tier, transport modes and
   sort order stay yours to set.

   **A name in Cyrillic or Greek script** (#411) stays the module's name;
   the list shows its Latin letters beside it (`СОФИЯ · SOFIA`), and the
   short label and the slug are made from them (`sofia`). The Cyrillic
   rules follow the station's country: Bulgarian (the official Streamlined
   System: `щ` sht, `ъ` a, a final `-ия` ia), Russian (BGN/PCGN without
   apostrophes: `х` kh, `щ` shch), Ukrainian (the official national system:
   `г` h, `и` y, `ї` yi/i), Serbian (the Serbian Latin alphabet, its
   accents dropped in the slug: `ђ` dj) and Macedonian (the official
   romanisation: `ѓ` gj, `ќ` kj); any other country's Cyrillic takes the
   Russian rules. Greek follows ELOT 743 (`ΑΘΗΝΑ` gives `athina`). Latin
   letters with no accent to strip also have their usual ASCII form in
   the slug (`ß` ss, `ł` l, `ø` o, `æ` ae, `þ` th, `ı` i). When a name
   gives no Latin letter or digit at all, the proposed slug is only
   `hub` (numbered), and the dialog asks you to type one. When some of its
   letters have no Latin form here (a Kazakh `қ`, say), the dialog says the
   slug and the short label lack them; when it gives no short label at
   all, it asks you to type one.

   **A hub saved with a bad slug** (such as `hub` or `hub-2`, saved before
   #411 for a Cyrillic or Greek name): a slug never changes once saved.
   Soft-delete the hub (🗑: it leaves the matrix and new runs, past runs
   still show it, and its slug stays taken), then add it again with
   **+ Add hub** and pick its station: the new hub gets the proposed slug
   (`sofia`). The new hub starts with no history: past runs keep their
   results under the old slug (`hub`). Do not restore (↺) the old hub
   afterwards: the station would then appear twice in the matrix, since
   nothing stops two hubs from holding one station. The same holds for a
   station saved before #411 under a slug that lost a letter such as `ł`
   or `ø` (`krakow-g-owny`): picked again, it now proposes `krakow-glowny`,
   with no `-2` to warn that it is already a hub.
4. **Save** stores the hub, then its station exactly as **Save ticked
   codes** does: one lookup in the module, the code marked "from the
   station module" and the station's current VIATOR id. When that lookup
   fails (a limit, the module down, a station no longer served), the hub
   is saved without its station and a message says so (an edited hub keeps
   its previous code): use **Propose station codes** later. Typing another code over the picked one makes it
   a code typed by hand, as before.

**All fields by hand (special cases)**, folded under the picker, is the
former form: open it to type or correct any field; it opens by itself when
a required field is empty. Without the module the dialog shows only that
form.

The picker's calls count on your own limits at the module: one search per
pause in typing, and one lookup when you save. A country the module does
not list is never sent to it. A module without the
`country` field (before MSMM issue #69 is released) refuses it: VIATOR
then searches again without it (two calls), keeps only the stations of the
chosen country among the module's ten, and says "the list may be
incomplete". At a limit the dialog says how long to wait and searches
nothing until then; a text the module does not take is answered "try other
words". There is no list of a whole country and no paging.

#### Deploying the contract's phase 2 (VIATOR, MSMM referential pull request 10)

- **Take a database backup before deploying it** (5.2): the `web`
  container runs one revision when it starts,
  `20261015_1200_hub_station_id`, which adds a column `station_id` (empty)
  to `network_coverage_hubs`, with a check of its form. It writes no row.
  To go back, `alembic downgrade 20261010_1200_edit_archive` drops the
  column and the ids stored since; the hubs and their codes stay. A hub
  saved with an id and no code would be left with neither (unresolved):
  none can exist before the module serves stations without a code (its
  phase 3, a later release).
- **The journey typeahead** still gets the five fields of a station only;
  the VIATOR id, origin and licence are for the Stations page and the hubs.
- **Order.** This VIATOR version works with the module before and after
  its contract's phase 1 (MSMM referential pull request 9): before, the
  results have no VIATOR id, no origin and no licence ("—", "not given by
  the module"), and the hubs keep codes only; after, they show. It can be
  deployed before or after that module release. No new setting.

### 11.3 A station build before each MOTIS graph build (MSMM decision 6)

Before it builds the graph of a **MOTIS** session, the worker asks the
module for a station build and waits until that build has ended, so that
the graph is never built while the module's station reference changes
(the module's design, 21.18; its runbook, « Les constructions demandées
par VIATOR »). OTP builds do not wait.

- **What the module answers.** A station build already queued or running
  is the one VIATOR waits for, never a second one. When the module's five
  input files have not changed since its last successful build, it answers
  "up to date" at once and nothing is built. Otherwise it starts one build
  at once. These builds show on the module's Sources screen with the
  reason "requested by VIATOR's backend".
- **How long.** The worker asks the module every 10 s, for 30 minutes at
  most from its first request; each call is cut after 5 s. The MOTIS build
  then starts. While the worker waits, the rebuild job is `running`, and
  the worker does nothing else (it runs one job at a time): a wait can
  delay the next rebuild, and the **promotion of another session to
  serving** (Promote takes effect when the worker is free), by up to 30
  minutes. Before this wait the worker sends the session's stop extracts
  (11.5, at most 5 minutes), so **a MOTIS rebuild can be `running` for up
  to about 35 minutes before its build container starts** (5 minutes of
  upload, then up to 30 of station-build wait), and can delay the next
  rebuild or a promotion that long.
- **The graph is always built.** When the module is unreachable, refuses
  (no input files, a build asked for less than 30 minutes ago, a token
  refused, a module older than these calls), reports a failed build, or
  takes more than 30 minutes, the worker builds the graph all the same, on
  the station reference the module last committed. A passing failure (the
  module restarting, a 503, a call over 5 s) is asked again 10 s later
  within the 30 minutes.
- **Where you see it.** On the Sessions page, the rebuild card and the
  history show one pill for the station build: "Waiting for the station
  module build", "Station build done", "Station build up to date", or
  "Station module unavailable — graph built on the last station build".
  The job's log has the line behind it, with the module's build number
  and, for "unavailable", the reason word:
  `[viator] station-build=unavailable reason=no_inputs · …`. The
  `worker` log has one line per wait: `station_build.ready
  state=<done|up_to_date> build_id=<n>`, or at WARNING
  `station_build.unavailable reason=<word> [build_id=<n>]`, where the word
  is `failed`, `no_inputs`, `build_interval`, `token` (a 403), `unknown_build`
  (a 404 on the build's state), `unreachable` (the request failed twice),
  `timeout` (30 minutes), `shape` (an answer of the wrong form),
  `status_<n>` (any other refusal of the request, such as `status_404` for a
  module older than these calls) or `error`. Never the token.
- **Cancel.** "✕ Cancel" on a job that waits stops it within about 15 s (the
  current 10 s pause and a call of at most 5 s); no graph is built, and the
  job's log says that no build container was started.
- **After a worker restart** during a wait, the job is closed as failed at
  the next start (as for a build) and shows no station pill.
- **Without the module** (`STATION_MODULE_URL` or `STATION_MODULE_TOKEN`
  empty in the worker's environment) there is no wait and no pill: the
  worker logs `station_build.skipped reason=off` at INFO (not a warning:
  the module is optional) and builds.
- **Deploy order.** The module's version with these calls (MSMM PR #35)
  first, then this VIATOR version. A VIATOR deployed first gets a 404 from
  the older module, logs `station_build.unavailable reason=status_404`
  and builds its graphs as before.
- **On the server**, nothing beyond the usual deploy: the worker reads the
  same two settings as `web` from the same `.env`, and
  `bin/viator-deploy.sh` recreates `web` and `worker` on every deploy. To
  check after the deploy, from `/opt/viator/docker`:
  `grep -c STATION_MODULE docker-compose.yml` answers `4` (two lines for
  `web`, two for `worker`), and
  `docker exec viator-worker-1 python -c "from app import station_module; print(station_module.enabled())"`
  answers `True` (it shows neither the address nor the token).

### 11.4 The stop extracts for the station module (MSMM referential)

The station module builds its own station referential (the VIATOR station
id) from the stops of the timetables VIATOR downloads (the module's design,
section 22). VIATOR never sends an archive: for each version of each feed it
writes a small **stop extract** and sends it to the module (11.5). Writing
the extracts changes no graph build.

- **What it is.** One gzip CSV file per feed version: one row per
  station-level stop at which a rail trip calls (the GTFS parent station, or
  the NeTEx root StopPlace), with its name, position, country, rail modes,
  number of rail calls, operators and every code seen at the station or its
  platforms (`stop_id=…`, `@id=…`, keyList entries, `Quay/@id=…`). Buses,
  trams, metros and rail replacement buses are left out. The file carries
  the feed's key in the module (from the provider's configuration: its NAP
  resolver, its URL, or `upload:` and the sha256 of the uploaded file; a
  cross-border filter provider has none and writes none) and the sha256 of
  the file VIATOR downloaded.
- **The country of a stop (extractor version 3, 22 October).** The country
  whose boundary holds the stop's position, any European country and Turkey
  (Serbia, North Macedonia, Montenegro, Bosnia and Herzegovina, Albania,
  Kosovo, Ukraine, Moldova, Belarus, Russia, the microstates…), not only the
  countries offered for the OSM crop. A stop on a coast, an estuary or an
  island the bundled boundaries miss (they are Natural Earth's 1:50m, a
  coarse scale: coasts up to some 9 km off in western Scotland, borders up
  to some 3 km) takes the country of the nearest boundary within 10 km;
  farther out, none. Before, such stops had no country, and the module made
  each one a review item "A stop in no country".
- **By a border between two OSM-crop countries: finer lines (extractor
  version 5, #404).** Within 10 km of a land border between two of the
  countries offered for the OSM crop, a second, finer boundary file decides
  first (`app/data/country_borders_v1_patch.geojson`: the U.S. State
  Department's border lines, through geoBoundaries, on Natural Earth's
  1:10m land; its lines lie a median 50 m from the national ones, some
  380 m at worst). A stop there takes the country whose fine polygon holds
  it, and **no country only within 0.5 km of the other country's line**
  (before: 3 km of the coarse line). So Kehl is German, Menton, Wissembourg
  and Vallorcine French, Irun Spanish, Riksgränsen Swedish, Venlo Dutch,
  Valga Estonian, Borkum German (the coarse file put it in the
  Netherlands), and Basel Bad Bf Swiss: it stands on Swiss soil (run by
  DB). Konstanz, Kreuzlingen, Hendaye, Chiasso, Brennero, Lauterbourg,
  Bad Nieuweschans, Büsingen, Baarle-Nassau and the Moselle stations of
  Schengen and Remich lie within 0.5 km and have no country, as before; the
  module matches them by name as in version 4. Towards a country outside
  the OSM-crop list the coarse rules stay: no country inside its coarse
  boundary nor within 3 km of it (Záhony, by Ukraine, has none).
  Gibraltar is not treated as the United Kingdom: the airport and La Línea
  keep no country. On a lake or an estuary the fine file follows the
  State Department's lines (Lake Constance, the Moselle, the Flensburg
  Fjord, the Vennbahn enclaves are in it); the open water of the Dollard,
  more than 2 km from the coast, keeps the coarse rules below. **After
  deploying it, press Refresh (all providers) on each session again**
  (version 5: every extract is made once more), **then rebuild the station
  referential in the module** so that the border stations it held back or
  matched by name take their new country.
- Still **no country**, on purpose, for:
  - **a stop within 3 km of any other border** (extractor version 4, 25 October;
    since version 5 not between two OSM-crop countries, above):
    the 1:50m lines put border stations on the wrong side (Kehl in France,
    Menton in Italy, Hendaye in Spain, Wissembourg in Germany, Vallorcine in
    Switzerland), and the module held them back as "in another country".
    The module (from its version with the same rule) matches a stop without
    a country to the station of agreeing name within 300 m, whose country it
    takes; a border stop it cannot match stays a review item "A stop in no
    country". **After
    deploying it, press Refresh (all providers) on each session again**:
    every extract is made once more (a new extractor version). The rules
    below hold as before inside that band;
  - a stop whose country would be one of these newly added countries while
    a border of an OSM-crop country passes within 3 km: the 1:50m line
    cannot tell the side, and a wrong country is worse than none (the module
    mints its id with that country). So Narva (Estonia), Záhony (Hungary),
    Medyka (Poland), Idomeni, Pythio and Kastanies (Greece), Tovarnik and
    Metković (Croatia), Cap-d'Ail (France) stay without a country, as
    before; so do Chop (Ukraine), Gevgelija (North Macedonia) and Monaco on
    the other side, and a position inside the 1:50m Vatican (all of that
    polygon lies within 3 km of Italy's line). That polygon lies about 1 km
    west of the real Vatican: Città del Vaticano station and St Peter's fall
    inside Italy's polygon and are `IT`. Kapıkule (Turkey), Ungheni and
    Giurgiulești (Moldova), and part of Mamonovo (Russia, at the edge of the
    band: Poland's line 2.9 to 3.6 km away) get no country under this rule
    either: they had none before version 3 too, so in the module each stays
    a review item "A stop in no country", for an administrator to answer.
    Negotin, Zaječar and Subotica (Serbia) are Serbian;
  - a stop in a country beyond the bundled ones' land borders (Georgia,
    Armenia, Azerbaijan, Syria, Iraq, Iran, Kazakhstan, Mongolia, China,
    North Korea, Japan, Brazil, Suriname, Gibraltar): bundled only to be
    known as none of ours; and a station of a bundled country that its
    1:50m line puts there (Nusaybin, Turkey, in the 1:50m Syria);
  - a stop on a coast the boundaries miss when the line of one of those
    countries passes within 3 km beyond the nearest boundary (a rule added
    after version 3, #395, without a new version: it needs no Refresh at
    deploy). The gap between Gibraltar's boundary and Spain's (Gibraltar
    airport, La Línea; neither has a rail station) has no country;
    Algeciras stays Spanish. The rule touches eight more places, none in an
    OSM-crop country: French Guiana's coast by Brazil and Suriname, Turkey's
    coasts by Georgia and by Syria (Hatay), Russia's Black Sea coast by
    Georgia (Adler, the Psou), its Caspian coast by Azerbaijan, the Volga
    delta by Kazakhstan, the Tumen mouth by North Korea and Kunashir by
    Japan. Two real stations go from Russia to no country there, Adler and
    Imeretinsky Kurort (Sochi); no feed of Russia exists. The rule does not
    reach a stop inside a bundled boundary: Albina (Suriname) lies inside
    the 1:50m French Guiana, 3.0 to 3.3 km from Suriname's line, and is
    `FR` (it has no rail station).

  **Crimea is Ukraine** (`UA`, Sevastopol included): the EU position
  (Natural Earth's points of view for Ukraine and the EU members it covers
  draw it so; its default view, de facto, gave Russia). Kosovo is
  `XK`, a user-assigned code the module accepts. **Northern Cyprus is an
  open question for the owner**, not decided yet: the boundaries carry no
  polygon for it, so a stop within 10 km of the 1:50m Cyprus is `CY`
  (Famagusta, northern Nicosia), one farther (Kyrenia) has none.

  **After deploying this version**, what you will see:
  - **Refresh (all providers) on each session, one session after the
    other.** It is the only thing that makes the new extracts: every extract
    is made again once (a new extractor version), sent, and reaches the
    module as a new version of its feed. A refresh also fetches every
    timetable as usual, and one that downloads a new file queues that
    session's rebuild: if a coverage run on that session matters, refresh
    after it ends (the extract itself does not touch the hubs or a running
    coverage run: they keep the crop's countries).
  - **Until a session is refreshed**, its rebuilds (OTP or MOTIS) show
    `skipped not_cached` for every feed in the Station module column:
    before a rebuild only an extract already made is sent, and none is made
    yet for the new version. This is expected, nothing is wrong.
  - **One extraction at a time on the whole server**, smallest files first,
    and each session's sending stops after 30 minutes: a session with large
    national NeTEx feeds shows `budget`, `busy` or `not_cached` for them
    after its first refresh. Refresh it again later (or let the next rebuild
    send them), until the column says `sent` or `already held` for every
    feed (11.5). A feed shared by several sessions is extracted once per
    session.
  - **The module's build gives the stops their country.** The module has
    no schedule and an extract starts no build there: its next build runs
    when a MOTIS session is rebuilt (VIATOR asks for it first, 11.3) or when
    an administrator presses Rebuild in the module. The open "A stop in no
    country" items of stops that now have a country become obsolete.
  - **Countries already given by hand in the module.** The module applies
    an administrator's country to a "no country" stop only while the
    extract gives that stop none. Stops that keep no country (the border
    cases above) keep the administrator's answer. A stop that now gets a
    country from the extract takes that one, and the answer is no longer
    applied (it stays in the item's history).
- **When.** After "Refresh" (all providers or one) that fetched a timetable
  or found it unchanged, and after an upload attached to an upload
  provider, queued once the page has its answer for one thread of the `web`
  process that does nothing else (a queue of at most 64 sessions; a
  session already waiting is not queued twice). The refresh answer does not
  wait for it, no page waits for it, and a MOTIS build never waits for it
  either.
- **How, safely.** Each extraction runs in a separate child process of the
  `web` container, one at a time on the server, with at most 2 GiB of
  memory, 3 hours of processor time and 4 hours in all (40 and 45 minutes
  before 25 November 2026), at a lower priority, and it dies with the web
  process. A broken, hostile or oversized
  archive can only end that child: the log says which limit it passed
  (`reason=memory_limit`, `cpu_limit` or `wall_clock_limit`, see "Which
  limit, and what to do" below; or `input_too_large`) and the web process
  carries on. At the module's
  200,000-row cap the child was measured at about 830 MiB (GTFS) and
  730 MiB (NeTEx): the 2 GiB cap leaves some 2.4 times that.
- **National feeds.** Nothing is unpacked to disk: the archive is read as a
  stream, so a national feed costs processor time only. A NeTEx reads at
  about 60 MB of unpacked XML a second (the passing times, calendars and
  links, most of the bytes, are skipped without being parsed), a GTFS at
  about 0.7 million stop times a second (measured on synthetic national
  shapes, one core; `scripts/bench_station_extract.py`); memory stays at a
  few hundred MiB. **Real national NeTEx exports read slower**: on
  25 November 2026 SBB's (0.68 GB zipped, 39.7 GB unpacked) and DB's
  (1.99 GB, 77.9 GB) each ran out of the 40 minutes of the time, each
  child alone on a core of an idle server, so they read under 16.5 and
  32.5 MB a second. In June the same exports unpacked to 23.6 and 58.8 GB;
  in late November they carry the next timetable year too. Read on one
  workstation core, June's took 27.7 minutes (SBB's, 14 MB a second) and
  28.9 minutes (DB's, 34 MB a second): at those paces November's take some
  47 and 38 minutes, on the server a little more. Hence the
  3 hours: they read DB's 77.9 GB down to 7 MB a second and SBB's 39.7 GB
  down to 4 MB a second. A national export can thus take one to two hours
  in the background after its refresh; nothing waits for it (a graph build
  takes only the extracts already made, the refresh's pass sends it when it
  is ready). The extracts are made from the smallest timetable file to the
  largest, so the small feeds of a session are ready within minutes of a
  refresh, before the national ones; while a national one is being made,
  another feed's extraction (a provider card's refresh, an upload) waits
  for it.
- **Memory of the `web` container (a proposal for the owner, not set by
  this release).** The `web` service has no `mem_limit` today. The
  extraction adds at most its 2 GiB cap to what `web` already uses (peaks
  measured: 86 MiB for an ordinary feed, about 830 MiB at the 200,000-row
  cap). If a limit is set, take the `web`
  container's usual peak (`docker stats`) plus 2 GiB, and not less than
  4 GiB.
- **Where.** `/data/inbox/<sid>/_extracts/<PROVIDER>.<archive sha256>.<16 hex>.csv.gz`,
  beside `_fetch_state/`, out of the timetable folders the builds read. The
  same archive with the same extractor version is never extracted twice (the
  cache); one file is kept per provider, the newest. Deleting the folder is
  safe: the next refresh writes them again.
- **What is cleaned.** The module refuses a whole file for one bad value, so
  VIATOR drops or cleans before writing: codes whose name has a space or a
  non-ASCII letter, values holding `|` or a control character, values over
  200 characters, duplicates, more than 500 codes for a station (names over
  200 characters are cut); a station without a name or a position is left
  out. The `web` log has one line per provider, with `sid=<session>` and
  `provider=<id>`: `station extract ready: … rows=<n> bytes=<n>
  dropped=<reason>:<count>,…` (what was cleaned or dropped), `station
  extract skipped: … reason=skipped` (no file or no feed key yet),
  `reason=in_flight` (the same archive is being extracted),
  `reason=snapshot_failed` (the timetable file could not be hard-linked into
  `_extracts/`: another disk, a permission) or `reason=slot_changed` (a
  refresh replaced the file meanwhile; the next one extracts it),
  `reason=archive_changed` (the file in the slot is not yet the one its
  download state describes: a refresh is between writing the file and
  saving its state; the next one extracts it), `reason=archive_unverified`
  (a NeTEx file re-wrapped from `.xml.gz` or `.xml` whose download state was
  written by an earlier VIATOR: it is extracted after its next changed
  download, or after deleting that provider's file in `_fetch_state/` and
  refreshing), or
  `station extract not queued: … reason=queue_full`; never a name or code.
- **When there is none.** A file that would pass one of the module's limits
  (200,000 rows, 256 MiB unpacked, 32 MiB of gzip) is not written; the `web`
  log says `station extract not written: sid=… provider=… reason=<word>` at
  WARNING, where the word is `too_many_rows`, `too_large`, `line_too_long`,
  `cell_too_long`, `input_too_large` (the archive passes one of the bounds
  of what VIATOR reads: its size — a file in it that unpacks to more than
  200 times its packed size, the files read together past 200 times the
  archive, or past 160 GiB, which only a zip bomb or a damaged file does;
  real timetables pack 5 to 30 times, a national feed of tens of GB is
  read —, a record or text over 1 MiB, nesting past 64, or counts: more
  stations, assignments, Quays or journey groups than VIATOR keeps),
  `memory_limit`, `cpu_limit`, `wall_clock_limit` (the child passed that
  limit), `stopped` (the child was killed from outside), `crashed` (the
  child died of its own fault), `busy` (another extraction held the server too
  long),
  `no_rail_stop` (no rail station in the feed), `no_stop_place` (a NeTEx
  file whose rail journeys call but which defines no stop place, as some
  timetable-only exports do), `bad_archive` (the file cannot be read as its
  declared format, a file in it is packed otherwise than deflate (bzip2,
  lzma), or a NeTEx file declares an XML entity, which VIATOR refuses),
  `unsupported_format` or `error`. The refresh and the graph are
  never affected. A cached file found damaged (after a crash) is made again.
- **A failure is remembered.** When the same file would fail again the same
  way (`bad_archive`, `input_too_large`, `no_stop_place`, `no_rail_stop`,
  a module limit, `memory_limit` or `cpu_limit`; `wall_clock_limit` and
  `crashed` the second time in a row), VIATOR
  keeps the reason in `_extracts/<PROVIDER>.<sha256>.<16 hex>.csv.gz.failed`
  and does not read that file again: every later pass shows the same reason
  at once. It is read again when a new file is downloaded, when the
  provider's timetable format is corrected (GTFS ↔ NeTEx), when a VIATOR
  release changes the extractor's version, one of its bounds or the code of
  its readers, or after you delete that `.failed` file. A child stopped by
  its wall clock (a busy server) is tried once more, and remembered the
  second time in a row (a child killed or failing otherwise in between
  starts the count again); `busy` and `error` are never remembered: the next
  pass tries again.
- **Which limit, and what to do.** The Sessions page's station-module
  column and the `web` log give one word per limit (VIATOR releases before
  15 October said `resource_limit` for all of them):
  - `memory_limit` — the extraction needed more than its 2 GiB. Since the
    fix of 15 October the NeTEx reader keeps about 250 bytes per scheduled
    stop point and assignment and a few hundred MiB for a national feed,
    so this should no longer happen with a real timetable. If it does: note the provider and the file size, do not raise
    the limit, report it (a reader to fix). It is remembered: the same file
    is not read again until a new file, or a VIATOR release changing the
    reader, which retries it at the next refresh with nothing to delete.
  - `cpu_limit` — more than 3 hours of processor time (SBB's national
    NeTEx read under 16.5 MB of XML a second on 25 November 2026, so at
    that pace this means some 170 GB unpacked or more, past the readers'
    own 160 GiB bound, or a reader fault). Remembered, like `memory_limit`. Report it with the
    file size, zipped and unpacked (the sum of the sizes the zip's
    directory gives its members).
  - `wall_clock_limit` — 4 hours in all, before the processor time ran
    out: the server was busy (a graph build at the same time). Tried once
    more at the next pass; remembered only the second time in a row. If it
    stays, refresh again at a quiet time.
  - `stopped` — the child was killed from outside: the kernel's
    out-of-memory killer (the server short of memory; the child asks to be
    its first choice, before the database or a build) or someone by hand.
    A restart of `web` cannot leave this word: the child dies with it and
    nothing is recorded. Never remembered: the next pass tries again. If
    it repeats, look at the server's memory (`docker stats`, `dmesg` for
    the OOM killer).
  - `crashed` — the child died of its own fault (a signal such as SIGSEGV
    or SIGABRT, named in the log's detail; no core file is written). Tried
    once more; remembered the second time in a row. Report it with the
    provider and the signal: a reader or library to fix.
  - `input_too_large` — not a limit of the child but a bound of what VIATOR
    reads (sizes, counts: more than 4 million assignments or called points,
    2 million Quays or StopPlaces, 1 million journey groups or (pattern,
    group) pairs, …), refused at
    once. Report it: raising a bound is a decision, with measures (an
    export that gives every journey its own stop points reaches 4 million
    assignments near 3 GB of unpacked XML, measured at 951 MiB; the caps
    of assignments and called points were raised from 2 to 4 million by
    the owner's decision of 16 October, the child's 2 GiB unchanged).
- **A feed that names no mode: "This feed is rail when the file names no
  mode".** Some national exports name no mode anywhere: no
  `TransportMode` on their Lines, journeys or stop places, no
  `StopPlaceType` (a national railway's NeTEx export, for one). The extractor
  cannot tell their stations are rail and the feed ends `no_rail_stop`,
  its census showing `kept none:…`, `stop_place_modes none:…` and
  `stop_place_types none:…`. Tick the provider card's checkbox **This
  feed is rail when the file names no mode** (`timetable.default_mode:
  "rail"`), Save config, then Refresh the provider. A journey that gives
  no mode, on itself and on its Line, then counts at a stop place that
  gives no mode and no type as main rail (suburban rail when its submode
  says so); for GTFS, a route without a `route_type`. **Safe for a feed of
  one rail operator**: every journey in it is a train. **Never for a feed
  that mixes modes** (a regional network with buses, a multimodal NAP
  aggregate): its buses would be taken for trains wherever the file says
  nothing. A mode the file does give always wins: a journey, Line or stop
  place that says bus, tram, coach, metro or `other` stays not rail, and so
  does one that gives a submode of another mode (a `BusSubmode`, a
  `TramSubmode`, …) or a stop place typed `busStation`. The values that
  name no mode (`unknown`, `all`, `anyMode`, and the deprecated `urbanRail`)
  count as no mode here too: a journey or stop place that says `urbanRail`
  becomes rail by default at a stop place that gives nothing else. The
  checkbox is hidden on a cross-border derived card (it gives no stop
  extract). Such an extract carries its own extractor version
  (`viator-stop-extract-5+rail-default`): it is made again at the next
  refresh even when the file is unchanged (a remembered `no_rail_stop` is
  not reused) and reaches the module as a new version of the feed. When it
  is sent, the station-module column says what the setting made rail,
  `rail by default: <n> calls at <m> stop places` (nothing when it made
  nothing rail); a feed that still has no rail station shows `saw: rail
  by default: <n> calls at <m> stop places, …` first.
- **A box ticked by mistake.** Unticking it makes the plain extract
  again at the next refresh, but in the module the version made rail by
  default ranks above the plain one of the same file (the module prefers
  the newer extractor of one file), so it stays the active one until the
  feed's next file. To be rid of it sooner, in the module's **Timetable
  feeds** screen: if that version is **held** (it differed too much from
  the active one), **reject** it; if it already became the active one,
  either wait for the feed's next file (the plain extract of a newer file
  wins) or **retire** the feed there (its stations leave the module's next
  build; a decision taken in the module, by hand).
- **After this release: remembered failures are tried once more.** The
  readers' code changed, so every remembered failure (`no_rail_stop`,
  `memory_limit`, `cpu_limit`, …) counts no longer and each such feed is
  read again once, one at a time in the background; a large national
  NeTEx can hold the extraction child up to 4 hours. Extracts already
  made and cached are not made again (`EXTRACTOR_VERSION` is unchanged).
- **After the release of 25 November 2026 (3 hours of processor time):
  SBB and DB again.** The limits changed, so every remembered failure
  counts no longer, `cpu_limit` included: the next Refresh of the session
  (or of the SBB and DB cards) reads those two exports again, one after
  the other, nothing to delete by hand. Expect each to take one to two
  hours in the background: the refresh block's station-module pass runs
  until both are sent. The other feeds whose failure was remembered
  (`no_rail_stop`, …) are read again once too, a few seconds to minutes
  each.
- **NeTEx exports that put a Quay id in `StopPlaceRef`.** Some exports
  (the Belgian one, for one) give each stop assignment a `StopPlaceRef`
  that names a Quay, not a StopPlace, and no `QuayRef`. The extractor reads
  such a ref through the Quay's StopPlace, as it reads a `QuayRef`; a
  `StopPlaceRef` that names a StopPlace keeps its meaning. The
  station-module column says so on a sent extract, `places read through a
  quay: <n>` (the called places so read; after `rail by default: …` when
  both apply; `via quay: <n>` when the line is short of room), and the
  census of a feed that still has no rail station shows it before the
  lines and journeys (`places_via_quay` in the log). A feed remembered
  `no_rail_stop` for this reason is read again at the next refresh after
  the release: the reader's code changed, so its remembered failure counts
  no longer. The extractor version is not raised for this change: only an
  archive mixing StopPlaceRef→Quay with other assignments that already had
  an extract keeps it until its next file.
- **A feed without a rail station: what the extractor saw.** For
  `no_rail_stop` and `no_stop_place` the station-module column shows, under
  the reason's sentence, a line `saw: …` of at most 100 characters (kept
  with the remembered failure, so it stays on every later pass), and the
  `web` log has the whole census once, when the file is read:
  `station extract census: provider=<id> format=<format> reason=<word>
  <name>=<value> …`. Counts and mode words only, never a name, an id or a
  URL: a value that is not one word of letters (`rail`, `bus`, `unknown`)
  is counted as `unreadable`, and at most 8 distinct values are kept per
  count (the rest as `other_values`). How to read it:
  - NeTEx, `saw: 3,210 lines (bus 3,000, none 210), 41,002 journeys (0 kept),
    0 stations, …`: `lines` the Lines and their own `TransportMode`
    (`none`: no mode given); `journeys` the ServiceJourneys and how many
    were kept, that is rail, or without any mode yet (their stop place
    then decides: a stop place whose mode is rail, or that gives none and
    is a `railStation`); `without a line` the kept journeys whose Line is
    not known (no `LineRef`, or one the file does not define, and none
    through their pattern or route); `stop places (… rail)` the StopPlaces
    and how many call themselves rail; `stations (not written: no_position
    2)` stations found whose rows could not be written, and why. In the
    log: `line_modes`, `journey_modes`, `kept` (by the mode they end with:
    `rail`, `suburban`, `none`), `no_line_ref`, `line_undefined`,
    `line_from_pattern`, `patterns`/`patterns_used`, `points` (scheduled
    stop points with calls), `assignments`, `stop_places`,
    `stop_place_modes`, `stop_place_types`, `rail_stop_places`,
    `places_called`, `places_via_quay` (called places whose
    `StopPlaceRef` names a Quay, read through its StopPlace), `stations`,
    `dropped`; `unread` when the step that
    counts it did not run (no journey kept for it).
  - GTFS, `saw: 40 routes (route_type 3: 38, 700: 2), 0 rail routes, 0
    stations`: the routes by `route_type` (rail is 2 and 100 to 117), then
    the rail routes, the stations, the rail trips and the stops they call
    at. A bus-only feed reads like this, and is right.
  - What it tells: journeys with a mode other than rail (`kept` 0, the
    modes in `journey_modes` or `line_modes`) — the feed is not a rail
    feed, or says rail with a word VIATOR does not read (report it with the
    census); journeys kept but `0 rail` stop places and `0 stations` —
    neither the journeys nor the stop places say rail; stations found but
    not written — the reason is in `not written` (a position in a system
    VIATOR does not read, for one).
  - A NeTEx `TransportMode` that gives no information on the mode —
    `unknown`, `all`, `anyMode` and the deprecated `urbanRail` (metro or
    rail, the stop place tells) — counts as none (the stop place decides),
    and the deprecated `intercityRail` as rail (since 16 October, extractor
    version 2; before, such journeys were dropped as not rail; unlike the
    module's offline chain, where `intercityRail` maps to nothing and the
    stop place decides); `other` (a
    mode outside NeTEx's list) stays not rail. The new extractor version
    makes every feed's extract again once, smallest files first, and sends
    each to the module as a new version; a remembered `no_rail_stop` is
    read again at the next refresh, nothing to delete.
  - **How long that takes.** One extraction at a time, in the background:
    a large national NeTEx takes minutes each (some 60 MB of XML a second),
    some hours in all for a session with several national feeds. Since 27
    October the pass of a refresh waits for each one (11.5), so **one
    Refresh providers sends every feed**: the small ones first, the
    national ones as their extracts are made; the refresh block says
    **Complete** when the last one is with the module. (Before, a pass
    stopped after 30 minutes and a national feed waited for a later
    refresh, `skipped budget`.) In the
    module a feed it already knows keeps its state (an accepted feed stays
    accepted: the intake never changes the state of a known feed); the new
    version passes the module's guard and becomes the active one, or is
    held for review there when it differs enough: far fewer stations
    (below 80 % of the active version's; a smaller drop passes), a
    station only this feed supported gone, or another set of operators. A feed new to the module (one that never gave an extract,
    such as a national feed that ended `no_rail_stop`) arrives `pending` and
    waits for an administrator's acceptance in the module.
  - **When the census is not enough** (a NeTEx feed that should have rail
    stations), run the census script on the feed's zip, on your own machine
    or the server, with any Python 3.9 or later and nothing else installed
    (it only reads the zip, a few megabytes of memory, a minute or two for
    a large national file):

    ```bash
    python3 scripts/netex_mode_census.py <the feed's zip> > census.txt
    ```

    and send back the whole `census.txt`. It lists, per member (numbered,
    never named), its size and the counts of the elements the extractor
    reads; where each `TransportMode`, `...Submode`, `VehicleMode` and
    `StopPlaceType` appears (the element holding it) with its values; and
    how journeys, patterns and routes reach their Line (`LineRef`,
    `RouteRef`, `RouteView/LineRef`, ... and how many elements of each
    kind hold each). Element names, counts and mode words only; a document
    that declares an XML entity is refused.
- **Checking by hand.** `scripts/check_extract_with_msmm.py --msmm <MSMM
  checkout> --feed-key <key> <file>` runs the module's own check on an
  extract (it prints OK or the refusal word, never a value).

### 11.5 The stop extracts sent to the module (MSMM station referential)

The module builds its own station referential from the timetables of every
VIATOR session (the module's design, section 22). VIATOR never sends a
timetable: for each feed it sends a small **stop extract**, one row per
rail station of that feed (its name, position, the codes and operators the
feed gives), made by `app/station_extract.py` from the file in the
provider's slot.

- **What is sent, and when.** At the end of every refresh of a session's
  sources (Refresh, or Refresh on one provider card), whatever the engine,
  OTP or MOTIS, after the refresh has answered; and again by the worker at
  the start of every rebuild, OTP or MOTIS. For a MOTIS session that is
  **before** the station build it waits for (11.3), so that build sees the
  new extracts. For each provider with a feed key, VIATOR first asks the
  module whether it already holds the extract of that file by this version
  of the extractor (one short `HEAD` call per feed); only when it does not
  is the extract sent. After a refresh it is made if needed (or taken from
  its cache, `inbox/<sid>/_extracts/`; one extraction at a time, in a
  process with limited memory and time, 11.4). **Before a rebuild only an
  extract already made is sent**: no extraction starts there, so none can
  run during the graph build; a feed without one shows "skipped
  not_cached" (*waiting for its extract; sent at the next pass*) and is
  sent by the next pass once its extract is made. A file already sent is never sent again; a new download, or a
  new version of the extractor, is. A derived (cross-border filter)
  provider sends nothing: its national feed is sent by its own session.
- **How long.** Before a rebuild the sending takes at most 5 minutes; the
  graph build then starts whatever happened (for MOTIS, after the station
  build wait of 11.3: about 35 minutes in all at worst). Each call is cut
  after 10 s (`HEAD`) or 120 s (the upload), and no upload starts with less
  than 30 s left. A module that does not answer at all costs one feed's
  tries (at most 40 s): the feeds after it are marked "module unavailable"
  without a call; so does a 404 to an upload (a module without the intake
  calls). **After a refresh nothing waits on it, and it waits for
  everything** (since 27 October): each extraction however long (one at
  a time on the machine, each bounded by the extractor's own limits,
  11.4), the module's busy answers and its half-hour window (up to 31
  minutes a wait), and a module that does not answer for a few minutes
  (its deploy: tried again every 30 s, twelve times). Its only time
  limit is 12 hours, a ceiling against a pass that never ends. The feeds
  whose extract is ready go first, then the others from the smallest
  file to the largest. The passes wait in the `web` process's memory,
  one after the other: a pass waiting behind a long one keeps its record
  alive (it reads queued, not interrupted), and one that a restart of
  `web` cut short is queued again when `web` starts (the refresh block
  says *queued again after a restart of the web process*): a deploy
  never asks for a second Refresh.
- **The graph is always built.** The module unreachable, older than these
  calls (it answers 404), busy, refusing an extract, too slow: VIATOR logs a
  warning and goes on. When the module says it is busy (503) or that its
  limit of 60 extracts in the half hour is reached (429), VIATOR waits the
  time the module gives and sends again: before a rebuild only when that
  time is at most 120 s and fits in the 5 minutes (each wait at least 1 s,
  at most six for one upload), otherwise the next refresh or rebuild sends
  it; after a refresh up to 31 minutes a wait (at most 48 for one upload).
- **The module keeps new feeds pending.** An extract of a feed the module
  has never seen creates that feed as **pending**: the module uses it only
  once an administrator has accepted it there (with its licence), on the
  module's "Timetable feeds" screen. Sending it from VIATOR accepts
  nothing.
- **Where you see it.** In the feed-status panel of the session (Sessions
  page), the column **Station module** shows, per provider, the last try
  and how long ago:

  | Text | Meaning |
  |---|---|
  | sent | the module recorded the extract as a new version |
  | already held | the module already had this file's extract (nothing sent, or the upload answered "unchanged") |
  | refused `<reason>` | the module refused the extract, with its reason word (`row`, `header`, `duplicate_stop`, `size`, `token` for a token the module refuses (`STATION_MODULE_TOKEN` is not its `MSMM_INTERNAL_TOKEN`), `source_taken`, …): see the module's runbook; the next refresh or rebuild tries again, and the module refuses it the same way until the file, the extractor or the module changes |
  | skipped | nothing sent: no file in the slot yet (`no_archive`), no feed key (`no_feed_key`, a derived provider), no extract could be made (`too_large`, `no_rail_stop`, `input_too_large`, `memory_limit`, `cpu_limit` or `wall_clock_limit` when the extraction passed that limit, `stopped` when it was ended from outside, `busy` when another extraction held the machine too long, …), not yet made before a rebuild (`not_cached`: sent by the next pass once made), the file in the slot not the one its download recorded (`no_snapshot`, `archive_changed`: a refresh replaced it meanwhile; sent by the next pass), or the time was spent (`budget`) |
  | module unavailable | the module did not take it: unreachable (`network`), too slow (`timeout`), busy, its half-hour limit reached (`extract_window`), a 404 (a module older than these calls), a 5xx, a redirect or another unexpected answer (a wrong `STATION_MODULE_URL` or a proxy in the way), an answer of the wrong form (`shape`); sent again at the next refresh or rebuild |

  Beside a "skipped" or "module unavailable" text the reason word is shown
  (for example `skipped input_too_large`), and under it a short sentence
  saying what it means (for example *the archive passes a reading bound:
  size, record length, nesting or counts*, *waiting for its extract; sent
  at the next pass*). The sentences are fixed texts of VIATOR, never a
  file name, an address or a value of the feed.

  The rebuild job's log has one line per rebuild:
  `[viator] station-extracts: sent=1 held=4 …`. The `web` and `worker`
  logs have one WARNING per refusal or failure,
  `station_extract.<refused|unavailable|skipped> provider=<id> reason=<word>`,
  and one INFO line per pass, `station_extract.done feeds=… sent=…`. Never
  the token, the session id, a feed key or a value of the extract.
- **Cancel.** "✕ Cancel" on a rebuild that is sending stops it before the
  next feed or at the end of the current pause (a wait the module asked for
  can last up to 120 s; a call under way, at most 120 s, finishes first):
  no graph is built, and the job's log says that no build container was
  started. While a refresh's pass waits for an extraction, the cancel is
  looked at every second.
- **Without the module** (`STATION_MODULE_URL` or `STATION_MODULE_TOKEN`
  empty) nothing is sent: one INFO line `station_extract.skipped
  reason=off`, nothing in the column.
- **Deploy order.** The module's version with the intake calls (MSMM
  PR #42) first, then this VIATOR version. A VIATOR deployed first gets a
  404 from the older module: it logs
  `station_extract.unavailable provider=<id> reason=status_404`, shows
  "module unavailable" and builds its graphs as before. Nothing else
  changes on the server: no migration, no new setting.

### 11.6 The ÖBB stops of the coverage cell modal, named by the module

The ÖBB column of a coverage cell lists ÖBB HAFAS's itineraries. Each stop
there is ÖBB's own stop number (HAFAS's `extId`: 8100042 for Bischofshofen,
8100173 for Graz Hbf, 8000105 for Frankfurt(Main)Hbf; a bus stop has its own,
904050) with ÖBB's own name. To check the station mapping against the stations
VIATOR's engine names in the left column, the modal asks the module which
station each number is linked to and shows that station's name:

- `POST /api/admin/network-coverage/oebb-stops/resolve` with `{"codes": [...]}`
  (at most 40 numbers, in the body), then one call of the module per number and
  series not answered in the last 6 hours: `POST /internal/v1/stops/resolve
  {"series", "code"}`. Each call is **one call on your module limits**: a
  number found in the first series costs one, a number outside Germany and
  Austria one a series (two with the default), so a first look at a cell far
  from Austria can reach your 60 a minute; the stations seen on most cells
  (Wien, München, Frankfurt) are answered from VIATOR's cache. The first
  refusal (the limit, the module unreachable) stops the rest: those stops keep
  ÖBB's own name, and the next look asks only what is left.
- The series are the setting **`COVERAGE_OEBB_STOP_SERIES`** (Admin →
  Configuration → Network coverage matrix): names separated by commas, asked
  in that order, `DELFI_stop_key,Trainline_EVA` by default (since 14 Nov
  2026; one name alone is one series, as before). A number is asked in the
  next series **only when the one before has no station for it** (the
  module's decision 72): a number of several stations in a series is answered
  there. The module files ÖBB's stop numbers in both: they are EVA numbers;
  in `DELFI_stop_key` for Germany and Austria, which the German DELFI feed
  uses as its stop keys and the module's links tie to ÖBB's stations through
  ÖBB's GeoNetz; in `Trainline_EVA` for the other countries, Trainline's
  `db_id`/`obb_id` of the station (the module's design 22.19, MSMM #86).
  Whether a given number is there (ÖBB's 8700012 for Paris Gare de Lyon,
  8300046 for Milano Centrale, measured on ÖBB on 12 Nov) is known only once
  the module's master is rebuilt with it: MSMM #86 measured nothing yet, so
  look one up before reading a ⚠ as a gap. ÖBB's own NAP feed does not
  carry them: it files its stops under their NeTEx ids (series
  `OeBB_NAP_stop_key`, `at:45:52099`), which ÖBB HAFAS never returns. Change
  the setting if the module ever files the EVA numbers under another series
  (empty = no series). A module without `Trainline_EVA` (before MSMM #86 is
  deployed) answers that series with no station: the modal then shows ⚠ as
  before, nothing fails.
- The coverage check's scoring and `/journey`'s comparison place ÖBB's stops
  by **ÖBB's stop list first** (§11.7), then by the same series in the same
  order (the module's call for many stops, `station_resolver`: the stop list
  for every number, the first series for the numbers it leaves without a
  station, the next one only for those the first leaves). The modal itself
  still asks the series only (by `resolve`, which names the station).
- What the modal shows: the module's station name (underlined dotted), and on
  hover ÖBB's number and name, the module's station, its MERITS code, how it
  matched (`code`, or a link with its tier) and the series it was found in.
  **⚠** after ÖBB's own name = no station of the module carries that number in
  any of the series (the hover names them). A module
  station whose MERITS code differs from the hub's or from VIATOR's is a
  mapping to look at (Graz Hbf: the module's MERITS code is 8103171, while
  ÖBB HAFAS gives `U×8103172` for its station).

Nothing is written: no migration. The worker log has no line for it; the web
log has `station_module.resolve_failed reason=<word>` when a call fails (never
a number).

### 11.7 ÖBB's stop list: the places ÖBB's planner answered, sent to the module

ÖBB's NAP timetable carries no HAFAS number, and `DELFI_stop_key` answers ÖBB's
numbers in Germany and Austria only. So VIATOR keeps the places ÖBB HAFAS
answered in the coverage runs and sends them to the module as a **stop list**,
a feed of its own, which the module matches to its stations and does nothing
else with (the module's design 22.20, the owner's decisions 69 to 73 of 13 Nov
2026). VIATOR then asks an ÖBB stop by that list first.

- **What is listed** (`app/network_coverage/hafas_places.py`, table
  `hafas_places`): one row per HAFAS place of type station (`A=1` in its lid)
  where a train of ÖBB's answers starts or ends a leg: its number (`extId`), its
  name and position as HAFAS last gave them, the UIC code its `gidL` states
  (`U×…`, when one was seen), the train calls seen there, when first and last,
  and the operators of those legs. A bus stop beside a station (a HAFAS station
  too) is never listed. The coverage check asks ÖBB **without pass lists**
  (`getPasslist: false`), so only the stations where a train is boarded, left
  or changed are seen, never the stops in between (way b of decision 70, ÖBB's
  international trains, will add those). ÖBB journeys stored before this
  change keep a UIC only where ÖBB states the number itself as one (DE, AT,
  CH mostly); since it, every stated UIC is kept (`codes.HAFAS_UIC`).
- **When**: the worker's thread `hafas-stop-list` adds every ended run with the
  ÖBB check (completed, cancelled or failed) once (`hafas_place_runs`), first
  all the runs already stored, then the new ones every 10 minutes. The list
  never shrinks: a run that asked other pairs adds to it, a run deleted keeps
  its places. Then it sends the list when the module does not hold its version
  yet: the stop extract of §11.4 (`stop_key` the number, `codes`
  `extId=<number>` and `uic=<code>`, `modes` `RAIL_MAIN`, `n_calls` the calls
  seen, `iso2_point` from the position, provider `OEBB_HAFAS`, country `AT`),
  by the two calls of §11.5 (`HEAD`, then `PUT` when it lacks it). Its feed key
  is `hafas:36f5256aac2ac2c0` (the first 16 hex digits of the sha256 of
  `fahrplan.oebb.at/bin/mgate.exe`, the module's `hafas_identity`), its version
  the sha256 of the places. Without the module configured the list is kept and
  nothing is sent.
- **Operators**: every row carries one operator, `ÖBB`. The module holds a new
  version of a feed for review when its set of operators changes (its 22.4);
  with the operators of the legs, most new versions of a growing list would
  wait for an administrator, and a stop list has no rule for them to scope
  (the module's 22.20, "Left open", 1). The table keeps the legs' operators.
- **What the owner does once**: accept the feed `hafas:36f5256aac2ac2c0`
  (provider `OEBB_HAFAS`) on the module's **Timetable feeds** screen, with its
  licence and attribution (decision 69). Until then it is `pending`: the module
  matches nothing of it and the lookup falls back on the series, as before.
  Stops the module cannot match automatically go to its review queue
  (decision 73).
- **The lookup**: for an ÖBB stop, `{"feed": "hafas:36f5256aac2ac2c0",
  "stops": [numbers]}` first, then `COVERAGE_OEBB_STOP_SERIES` in its order,
  each asked only for the numbers the one before places nowhere (a number of
  several stations is not settled by the next). The list is asked only when
  the setting names a series (an empty setting leaves ÖBB's stops out). Each
  number asked costs one key of the module's 100,000 a day, so a number the
  list does not place costs one more than before; answers are kept 6 hours.
- **By hand** (counts only, never a number with its station):
  `docker compose -p viator exec -T worker python -m app.hafas_stop_list --totals`
  prints the runs added, the places, the calls, the places outside Germany and
  Austria (by the country of the position), those with a UIC code, and the
  places by country. Without `--totals` it first adds the ended runs and sends
  the list, and prints the outcome (`sent`, `held`, `refused <word>`...).
- **Logs** (worker): `hafas_places.collected runs= calls= listed= failed=`,
  `hafas_places.run_failed error=<type>` (that run is tried again at the next
  pass), `hafas_stop_list.<state> places= reason=`, and the sender's
  `station_extract.*` lines with provider `OEBB_HAFAS`. Never a number, a name
  or a position.

Revision `20261116_1200_hafas_places` creates the two tables, empty; the first
pass of the worker fills them from the runs stored. Its downgrade drops them
(the next upgrade rebuilds the list from the runs still stored).

---

## Index of related guides

- [`docker/INSTALL.md`](../docker/INSTALL.md) — first-time VPS install
- [`docker/README.md`](../docker/README.md) — container stack reference
- [`VIATOR-strategy.md`](../VIATOR-strategy.md) — why this exists, roadmap
- [`VIATOR-technical-spec.md`](../VIATOR-technical-spec.md) — engineering spec
- [`docs/nap-fr-rail.md`](nap-fr-rail.md) — operator walkthrough (France rail)
- [`branding/VIATOR-brand-brief.md`](../branding/VIATOR-brand-brief.md) — brand identity
