# Deployment Notes

## Environments

The Railway project has two environments:

| Environment | Trigger | Purpose |
|---|---|---|
| `staging` | Auto-deploys on every push to `main` | Pre-production testing |
| `production` | Deploys only when a `v*` tag is pushed to GitHub | Live site |

Each environment has its own Postgres database, R2 image bucket, and secrets.
The two must never share `PASSWORD_PEPPER` (different DBs require different
peppers) or `SECRET_KEY`.

Production uses two R2 buckets:

| Bucket | Used by | Public access |
|---|---|---|
| `pleskal-images` | web-service, scrape-cron | Yes, serves event images |
| `pleskal-backups` | backup-cron | **No**: no `r2.dev` URL, no custom domain |

### Staging environment specifics

- Only the web service is provisioned — there are no cron services in staging
- `DEBUG=false` (mirror production behaviour)
- `SENTRY_ENVIRONMENT=staging` so errors are tagged separately in Sentry
- `RESEND_API_KEY` **unset** — emails fall back to the console backend so staging
  never sends mail to real users or syncs contacts to the Resend CRM segment
- Run scrapers manually against staging when testing scraper changes:
  ```bash
  railway run --environment staging --service web-service python manage.py run_scrapers --dry-run
  ```
- `SITE_DOMAIN` / `ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` point at the staging
  Railway subdomain

### Production environment specifics

- GitHub auto-deploy is **disabled** on the production service. Deploys only
  happen via the `Deploy to production` GitHub Actions workflow on tag push.
- `SENTRY_ENVIRONMENT=production`
- `APP_VERSION` is set automatically by the deploy workflow from the git tag
  (e.g. `v1.4.0`) and used as the Sentry `release` tag, so errors group by
  deploy version.
- Scraper and backup cron services run on schedule (see below).

## Railway service settings

These are set on each service in Railway (service → **Settings**), not in the
repo. Keep this table in step with them.

| Setting | web-service (staging + production) | scrape-cron | backup-cron | digest-cron |
|---|---|---|---|---|
| **Dockerfile path** | `/Dockerfile` | `/Dockerfile` | `/Dockerfile` | `/Dockerfile` |
| **Start command** | none (the Dockerfile's `CMD`) | `python manage.py run_scrapers` | `python scripts/backup_db.py` | `python manage.py weekly_digest` |
| **Pre-deploy command** | `python manage.py migrate --noinput && python manage.py createcachetable` | none | none | none |
| **Healthcheck** | `/health/`, 30 s timeout | none | none | none |
| **Restart policy** | On failure, 1 retry | Never | Never | Never |
| **Cron schedule (UTC)** | none | `0 4 * * *` | `0 3 * * *` | `0 8 * * 1` |

- The cron services share the web service's Dockerfile, so one without a start
  command would run the web server instead of its job.
- Without its pre-deploy command, `web-service` would go live without running
  new migrations.
- Changing a variable redeploys the service from the head of `main`, not from
  the released tag. In production, pass `--skip-deploys` to `railway variables
  --set` and let the next release pick the change up, unless `main` is ready to
  go live.

## Cutting a release

1. Merge changes to `main`. Staging auto-deploys; smoke-test there.
2. From a clean `main`, create an annotated tag:
   ```bash
   git pull origin main
   git tag -a v1.4.0 -m "Release 1.4.0"
   git push origin v1.4.0
   ```
3. The `Deploy to production` workflow triggers on the tag push and waits for
   manual approval (GitHub Environment: `production`). Approve it from the
   Actions tab and the workflow runs `railway up` against the production
   service.
4. If the deploy fails, fix forward on `main` and cut a new tag (e.g.
   `v1.4.1`). Do not re-tag the same commit.

### Required GitHub secrets

| Secret | Source |
|---|---|
| `RAILWAY_TOKEN` | Railway Account Settings → Tokens → project token, scoped to the production environment |
| `RAILWAY_PROD_SERVICE_ID` | Production web service Settings page (UUID) |
| `RAILWAY_PROD_SCRAPE_CRON_SERVICE_ID` | Production scrape-cron service Settings page (UUID) |
| `RAILWAY_PROD_BACKUP_CRON_SERVICE_ID` | Production backup-cron service Settings page (UUID) |

### Required GitHub configuration

- **Tag protection rule** for pattern `v*` (Settings → Tags) — restricts who can
  create release tags
- **Environment** named `production` (Settings → Environments) with a required
  reviewer — gates each prod deploy behind a manual approval click
- **Branch protection** on `main` — require CI to pass before merge so staging
  never auto-deploys broken code

## Rollback

To roll back production to a previous release, push the older tag to a fresh
tag name (Railway will rebuild from that commit):

```bash
git tag -a v1.3.9-rollback v1.3.9^{} -m "Rollback to v1.3.9"
git push origin v1.3.9-rollback
```

Approve the workflow run in GitHub Actions. Alternatively, redeploy the previous
successful build directly from the Railway dashboard (Deployments → Redeploy).

## One-off post-deploy steps

Steps to run once after the release that introduces a change, per environment
(staging first, then production). Remove an entry once both environments are
done.

### List thumbnails (`events.0008_event_thumbnail`)

The event list now shows a ~360px thumbnail (`Event.thumbnail`, stored in R2
under `events/thumbs/`) instead of the full 1200px image. New and changed
images get their thumbnail when the event is saved; events that existed before
the release need a one-off backfill. Until then their cards fall back to the
full image, so nothing looks broken in the meantime.

1. **Deploy.** The migration only adds a nullable column (instant, no table
   rewrite) and runs in the usual `preDeployCommand`. The static thumbnails of
   the default images ship in the Docker image.
2. **Preview** what will be generated (writes nothing):
   ```bash
   railway run --environment staging --service web-service python manage.py backfill_thumbnails --dry-run
   ```
3. **Run the backfill.** It reads each distinct image from R2 once, uploads its
   thumbnail and attaches it to every event using that image. It doesn't bump
   `updated_at`, so calendar subscribers and the sitemap see no change:
   ```bash
   railway run --environment staging --service web-service python manage.py backfill_thumbnails
   ```
   Use `--limit N` to do it in batches. It is safe to re-run or interrupt,
   because it only picks up events still missing a thumbnail. The run ends with
   `Generated N thumbnail(s); M failed.` A failure (e.g. an image file missing
   from R2) is logged as `[failed] <image name>`. Those events keep showing
   the full image, and the backfill retries them on every run.
4. **Production:** repeat steps 2–3 with `--environment production`, or let the
   next daily `scrape-cron` run do it, since `run_scrapers` now runs
   `backfill_thumbnails` as a step. Staging has no cron, so run it there by
   hand.
5. **Verify.** Open the event list and check that the card images load from
   `…/events/thumbs/<hash>.webp` (browser dev tools → Network). The backfill
   should report `Generated 0 thumbnail(s); 0 failed.` on a second run.

If `railway run` can't resolve `postgres.railway.internal`, run the same
commands from a shell inside the service (see the scraper section below).

**Rollback:** safe. Older releases ignore the `thumbnail` column, and the files
under `events/thumbs/` are only orphaned, not referenced by anything else.

### Client IP

Rate limits, login lockouts and unique-visitor counts need each visitor's own
IP address. `config.ratelimit.get_client_ip` reads `X-Real-IP`: Railway's edge
overwrites it on every request and, behind Cloudflare, sets it to the visitor's
address. The last `X-Forwarded-For` entry is a proxy shared by many visitors.
If another proxy is ever put between Railway's edge and the app, revisit this.

### Media domain

Event images live in the R2 image bucket. Serve them from a custom domain connected
to the bucket (R2 → bucket → **Settings** → **Custom Domains**, e.g.
`media.pleskal.dk`) and set `CDN_DOMAIN` to it on every service. The bucket's
`*.r2.dev` URL is meant for development: Cloudflare rate-limits it and never
caches it. `manage.py check` (run by `migrate` in preDeploy) warns
(`pleskal.W001`) while `CDN_DOMAIN` is unset or an `r2.dev` host. Changing it
changes image URLs and the CSP's `img-src`, so redeploy the web service after.

### Edge caching (optional)

Anonymous pages set no cookie (the CSRF token is only rendered for logged-in
users), and static files, including `static/css/site.css`, are fingerprinted
and cached for a year. Cloudflare still caches no HTML by default. To let it:

1. Set `EDGE_CACHE_SECONDS` (e.g. `60`) on the web service. Anonymous
   GET 200 HTML responses that set no cookie then carry
   `Cache-Control: public, max-age=0, s-maxage=60`.
2. Add a Cloudflare **Cache Rule** for `pleskal.dk`: *Eligible for cache*,
   edge TTL *Use cache-control header if present*, **bypassing** requests
   that have a `sessionid` cookie, have an `HX-Request` header (HTMX
   partials share the page URL), or whose path starts with `/accounts/`,
   `/admin/`, `/claim/`, `/events/submit/`, `/stats/`, `/feed/` or `/health/`.

Edits then reach anonymous visitors up to `EDGE_CACHE_SECONDS` later, and
page views served from the edge aren't counted by the analytics middleware
(nor rate-limited). Leave it at `0` to keep every view counted.

### gunicorn threads

The web service now runs `--workers 2 --threads 4`. It holds up to 8
persistent Postgres connections (one per thread, reused for `CONN_MAX_AGE`).
That is well under Railway Postgres's default `max_connections` of 100. After
the deploy, check the service's **Metrics** tab. If memory climbs noticeably
(several image uploads processed at once), drop to `--threads 2` in the
`Dockerfile` `CMD`.

---

## Monitoring

| What | How | Where it alerts |
|---|---|---|
| Uncaught errors, slow requests | Sentry (`SENTRY_DSN`), release-tagged via `APP_VERSION` | Sentry alert rules |
| Site and database reachable | UptimeRobot polling `https://pleskal.dk/health/db/` | UptimeRobot |
| Cron jobs ran, finished, and succeeded | Sentry Crons check-ins | Sentry alert rules |
| CPU / memory / logs | Railway service **Metrics** and **Logs** tabs | — |

### Health endpoints

- `/health/` — shallow, always `200 ok`. Used by Railway's deploy
  healthcheck, so a database blip can't block a deploy.
- `/health/db/` — also runs `SELECT 1`; returns `503` when the database is
  unreachable. Point the UptimeRobot monitor here.

### Cron monitors

Railway doesn't alert when a cron job fails, and a job that never starts sends
no errors at all. Each cron job therefore checks in with Sentry Crons at start
and finish; Sentry opens an issue when a run fails, runs past its max runtime,
or doesn't check in within 30 minutes of its schedule:

| Monitor slug | Job | Default schedule (UTC) | Max runtime |
|---|---|---|---|
| `run-scrapers` | `manage.py run_scrapers` | `0 6 * * *` | 60 min |
| `weekly-digest` | `manage.py weekly_digest` | `0 8 * * 1` | 10 min |
| `backup-db` | `scripts/backup_db.py` | `0 3 * * *` | 30 min |

- Monitors are created in Sentry automatically on the first check-in; no setup
  is needed there beyond making sure alerts for cron issues reach you.
- Each cron service needs `SENTRY_DSN` and `SENTRY_ENVIRONMENT` set, or it
  never checks in.
- The schedule Sentry expects must match the service's Railway cron schedule.
  If a Railway schedule differs from the default above, set
  `SENTRY_CRON_SCHEDULE` on that service to the same cron expression.
- Only full, real runs check in: `run_scrapers --dry-run` / `--only` and
  `weekly_digest --dry-run` don't, so manual previews never count as, or fail,
  the scheduled run.
- A `run_scrapers` run where any source fails exits non-zero and so checks in
  as failed, in addition to the per-source Sentry issue.

---

## Event scrapers cron job (Railway, production only)

The `run_scrapers` management command scrapes all external sources
(dansehallerne, dansehallerne\_workshops, hautscene, sydhavnteater, kbhdanser,
toastercph) and imports events into the database in a single run. It runs as a
scheduled Cron Job service in the **production** environment only.

### Setup

1. In the Railway dashboard, click **+ New** → **Cron Job** inside the production
   environment.
2. Connect the same GitHub repo and `main` branch as the web service.
3. Configure:

| Setting | Value |
|---|---|
| **Dockerfile path** | `/Dockerfile` |
| **Start command** | `python manage.py run_scrapers` |
| **Restart policy** | Never |
| **Cron schedule** | `0 4 * * *` (daily at 04:00 UTC / 05:00–06:00 CET/CEST) |

   `run_scrapers` already calls all `import_*` commands internally: it scrapes
   each source, writes a temp JSON file, and invokes the corresponding
   importer. It then backfills missing geocoding, translations and list
   thumbnails (`backfill_thumbnails`, skipped with `--skip-images`) and runs
   `purge_expired_events`, which deletes past **scraped** events older than
   `SCRAPED_EVENT_RETENTION_DAYS` (default 90). This cron is the only thing
   enforcing that, so set the variable on this service if you override it.
   User-published events are never deleted; the web service hides them from
   the event list after `USER_EVENT_HIDE_AFTER_DAYS` (default 730).

4. Under **Variables**, reference the same environment variables as the web
   service. Required: `DATABASE_URL`, `SECRET_KEY`, `PASSWORD_PEPPER`.
   Optional: `R2_*` vars (if scraper images should upload to R2).
   Strongly recommended: `SENTRY_DSN` and `SENTRY_ENVIRONMENT` — Railway env
   vars are per-service, and Railway does not alert on a cron exiting non-zero,
   so Sentry is the only channel that surfaces a scraper failure (`run_scrapers`
   captures per-source exceptions tagged with the scraper name, and checks in
   with Sentry Crons — see [Cron monitors](#cron-monitors)).

Sentry expects this job at 06:00 UTC by default, so also set
`SENTRY_CRON_SCHEDULE` to `0 4 * * *` on this service (see
[Cron monitors](#cron-monitors)).

The staging environment has no scraper cron service. Test scraper changes
manually against staging via the web service:

```bash
railway run --environment staging --service web-service python manage.py run_scrapers --dry-run
railway run --environment staging --service web-service python manage.py run_scrapers --only hautscene
railway run --environment staging --service web-service python manage.py run_scrapers --skip-images
```

If `railway run` fails to resolve `postgres.railway.internal`, use
`railway shell` instead — internal DNS only works from inside Railway's network.

### Notes

- Each source runs independently; a failure in one does not block the others.
- The command exits with code 1 if any source fails, which Railway will flag as
  a failed run (without alerting) and Sentry Crons records as a failed check-in.
- Logs appear in the Railway service's **Logs** tab.
- To run twice daily instead, change the schedule to `0 4,16 * * *`.

---

## Database backup cron job (Railway, production only)

`scripts/backup_db.py` dumps the database with `pg_dump`, compresses it and
uploads it to R2 as `backups/pleskal_<timestamp>.sql.gz`. It then deletes
backups older than `DB_BACKUP_RETENTION_DAYS` from the same bucket.

### Setup

1. In Cloudflare, create an R2 bucket for backups only. Leave its public
   `r2.dev` URL disabled and don't connect a custom domain.
2. In the Railway production environment, add a service from the same GitHub
   repo and configure:

| Setting | Value |
|---|---|
| **Dockerfile path** | `/Dockerfile` |
| **Start command** | `python scripts/backup_db.py` |
| **Restart policy** | Never |
| **Cron schedule** | `0 3 * * *` (daily at 03:00 UTC) |

3. Under **Variables**, set:
   - `DATABASE_URL`: reference the Postgres service.
   - `R2_BUCKET_NAME`: `pleskal-backups`. Set it on this service itself; don't
     reference the web service's value, which is the public image bucket.
   - `R2_ACCESS_KEY`, `R2_SECRET_KEY`, `R2_ENDPOINT_URL`: a key with **Object
     Read & Write** on the backup bucket, ideally limited to that bucket.
   - `DB_BACKUP_RETENTION_DAYS`: `10` in production (the script's default is
     30).
   - Recommended: `SENTRY_DSN` and `SENTRY_ENVIRONMENT` (see
     [Cron monitors](#cron-monitors)).
4. Run the job once from the Railway dashboard and check that the file appears
   in `pleskal-backups`.

---

## Weekly digest cron job (Railway, production only)

The `weekly_digest` management command emails growth and activity stats,
including the last 7 full days of cookieless site traffic (see `analytics/`;
the full dashboard is at `/stats/` for staff users), to `ADMINS`. Schedule it in Railway as a Cron Job service in the production
environment (separate from the web process), the same way as the scrape and
backup crons:

1. Add a new service in the production environment.
2. Connect the same GitHub repo and `main` branch as the web service.
3. Configure:

| Setting | Value |
|---|---|
| **Dockerfile path** | `/Dockerfile` |
| **Start command** | `python manage.py weekly_digest` |
| **Restart policy** | Never |
| **Cron schedule** | `0 8 * * 1` (every Monday at 08:00 UTC) |

4. Under **Variables**, reference the same environment variables as the web
   service. Required: `DATABASE_URL`, `SECRET_KEY`, `PASSWORD_PEPPER`,
   `ADMINS`, `RESEND_API_KEY`. Recommended: `SENTRY_DSN` and
   `SENTRY_ENVIRONMENT`, so the job checks in with Sentry Crons (see
   [Cron monitors](#cron-monitors)).

The command requires `ADMINS` and `RESEND_API_KEY` to be set. Run a one-off
test before scheduling:

```bash
python manage.py weekly_digest --dry-run   # prints to stdout, no email sent
python manage.py weekly_digest             # sends immediately
```

## Password hashing & disaster recovery

Passwords are hashed, not encrypted — they are never stored in a recoverable form.
On login, the same one-way derivation is re-run and the result is compared to the
stored hash. Nothing is ever "decrypted".

The derivation pipeline is:

```
raw_password → HMAC-SHA256(PASSWORD_PEPPER, raw_password) → Argon2id → stored hash
```

Argon2id runs with 19 MiB, 2 passes, 1 lane (OWASP's recommendation; Django's
default 100 MiB per verification could exhaust the container under a few
concurrent logins), and at most 2 hashes run at once per process
(`accounts/hashers.py`). Hashes made with the older 100 MiB parameters still
verify and are re-hashed with the new ones at each user's next login.

### What to back up

| Secret | Where it lives | If lost |
|---|---|---|
| Database (password hashes) | DB backup | Passwords cannot be verified at all |
| `PASSWORD_PEPPER` | Env var / secrets manager | Passwords cannot be verified even with the DB |
| `SECRET_KEY` | Env var / secrets manager | Sessions invalidated, CSRF tokens broken |

To restore on a new machine you need both the DB backup **and** the secret
environment variables. Store them in a secrets manager (e.g. AWS Secrets Manager,
HashiCorp Vault, or Railway environment variables) that is independent of the
application server.

### Generating secrets

```bash
# PASSWORD_PEPPER — 32-byte hex string
python -c "import secrets; print(secrets.token_hex(32))"

# SECRET_KEY — Django secret key
python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

### If PASSWORD_PEPPER is permanently lost

Existing password hashes become unverifiable. User accounts and all their data
survive in the database, but users will need to reset their passwords via the
forgot-password flow (which authenticates via email, not the stored hash).
