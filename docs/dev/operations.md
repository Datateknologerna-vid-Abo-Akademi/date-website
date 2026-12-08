# Operations & Maintenance Notes

## Purpose

This guide collects the repo's maintenance scripts and the situations where they should be used. Use it together with the main README for day-to-day operational work.

## Environment Assumptions

Most scripts assume:

- you run them from the repository root or via their documented path
- Docker is installed and available in `PATH`
- you are not running the script from inside a container
- `.env` exists in the repository root

Unless a script says otherwise, prefer running it from a Bash-compatible shell.

## Admin Theme

Set `USE_UNFOLD=True` in `.env` to run Django admin with the Unfold theme. Leave it unset or set it to `False` to use the classic Django admin.

Changing this value requires restarting or recreating the Django containers, because admin apps, widgets, templates, and static assets are selected when Django starts.

In stock admin, the wide inline tables for events, polls, gallery, exams, documents, and functionaries stack their fields below 768 px. `stock_admin_inlines.js` copies the table headings into each row, including the empty form Django clones when adding a row. The desktop layout and the stock table fallback without JavaScript are unchanged.

The Unfold admin loads `date/static/date/css/admin.css`. It carries the small layout fixes that only apply to the themed admin, including the rule that lets the CKEditor toolbar wrap: the content field is a flex item, and without the rule its single-row toolbar set the minimum width and pushed the page wider than a 1080p screen.

Unfold keeps create actions next to the object they affect. Model lists and edit pages show a labeled **Add &lt;model&gt;** button beside the page title, while the admin dashboard uses explicit **View all** and **Add** links for each model. The global header is reserved for site-wide controls such as environment, language, site access, theme, and account actions.

Search forms use a visible label and submit button, with model-specific search guidance kept below the field instead of hidden in its placeholder. Change forms include an explicit close action, and public-page links use Unfold's **View on site** object action instead of being inserted into an arbitrary form section.

## Visual Checks

### `scripts/visual_check.py`

Dependency bumps that touch the admin (Django itself, `django-unfold`) can regress layout without failing a test: a test can assert `200` on a changelist while the page behind it is visibly broken. This script renders a set of pages, screenshots them with headless Chromium, and pixel-diffs two runs, so a bump can be checked by eye before it merges.

It has to run inside the checkout whose versions you are testing, because the installed dependencies are what is under test. Comparing two versions means running it once per checkout, for example two `git worktree` copies:

```bash
cd ../date-website-main && python scripts/visual_check.py capture --out /tmp/base --unfold
cd ../date-website-bump && python scripts/visual_check.py capture --out /tmp/bump --unfold
python scripts/visual_check.py compare --base /tmp/base --candidate /tmp/bump --out /tmp/diff
```

- `capture` boots `core.settings.test`, creates a superuser, collects static into the output directory (never into the checkout), serves the site through a request replay of the Django test client, and screenshots every page at a narrow and a tall viewport. Nothing needs PostgreSQL, Redis, or a browser login.
- Pages default to the admin dashboard, the public document archive, and the changelist and add form of a few representative models. Add `--model app.Model` or `--url label=/path` for anything else, and `--no-unfold` to capture the classic admin used by the `kk` and `biocum` variants.
- `compare` reports the changed percentage per screenshot and writes side-by-side and diff images, which is what you actually look at.

Read the numbers against the wording: a diff is a difference, not a defect. Django minor releases change admin layout deliberately (6.1 moved form labels above their inputs), and an Unfold minor release can restyle the sidebar, which shifts every page. Run `capture` twice on the same checkout to see the noise floor first: pages with a live timestamp such as an add form always differ slightly.

## Logging

Application logging is configured by `LOGGING` in `core/settings/common.py`. Output goes through `core.redaction.RedactingFormatter`, which strips private keys and service-account values, and Django error reports use `core.redaction.DateExceptionReporterFilter` for the same settings.

### Benign asyncio shielded-future cancellations

Python 3.14 makes `asyncio.shield()` report an exception that nobody retrieves through the event loop exception handler, which logs it on the `asyncio` logger at ERROR. Our ASGI stack cancels the in-flight request task when a client disconnects, and asgiref's sync bridge is often awaiting `asyncio.shield(...)` at that moment. The shielded future then finishes with `asyncio.CancelledError`, so the log gets a `CancelledError exception in shielded future` record whose traceback is the whole inner request. A scanner probe such as `/.env` that is dropped while Django is building the 404 is enough to produce one.

The record is not an application error, but it is costly: log-based alerting counts the inner exception as an unhandled traceback and it hides real failures. `core.redaction.ShieldedFutureCancellationFilter` drops only that record, and the `asyncio` logger in `LOGGING` keeps a console handler at INFO so genuine asyncio problems stay visible with normal formatting:

- `Task exception was never retrieved`
- transport failures
- slow-callback warnings

A shielded future that finishes with anything other than `asyncio.CancelledError` is still logged in full, because a never-retrieved exception there is a real problem.

Keep the filter attached to the `asyncio` logger itself. A filter on an ancestor logger does not gate records that propagate up to it, and asyncio emits these records on `asyncio` directly.

## Fixture Reset and Local Seed Data

### `date-cleaninit` / `scripts/clean_init.sh`

Use this when you want to reset local development data to a known starting point.

What it does:

- warns before destructive actions
- optionally deletes uploaded media under `media/archive` and `media/pdfs`
- uses the repository `.env` through Docker Compose
- rebuilds and starts the database service
- recreates the PostgreSQL database from scratch
- runs migrations
- loads fixture data through `scripts/load_all_fixtures.sh`
- resets the passwords for `admin`, `freshman`, and `member` to `admin`

Use this for:

- onboarding a new developer
- recovering from broken local test data
- smoke-testing content-heavy features against a predictable fixture set

Do not use this on environments that contain real data.

### `scripts/load_all_fixtures.sh`

This is the fixture loader used by `clean_init.sh`.

It loads:

- `fixtures/members.json`
- `fixtures/ads.json`
- generated dynamic fixtures from `scripts/generate_dynamic_fixtures.py`

Treat the generated fixture output as disposable development data.

## Multi-Association Dev Stack

### `docker-compose.dev-all.yml` / `date-all-*` aliases

Use this when you need to run all associations simultaneously for style comparison or cross-association testing.

The default shared-data mode gives every association the same fixture-backed
PostgreSQL database and Redis instance. Use it for side-by-side visual
comparison. The isolated overlay gives each association its own PostgreSQL
database and Redis logical database when separate state is required.

| Association | URL                   |
|-------------|-----------------------|
| biocum      | http://localhost:8001 |
| date        | http://localhost:8002 |
| kk          | http://localhost:8003 |
| pulterit    | http://localhost:8004 |
| sf          | http://localhost:8005 |
| impuls      | http://localhost:8006 |
| hf          | http://localhost:8007 |

The database is exposed on host port `5433` to avoid conflicting with the regular dev stack on `5432`.

#### Helpers (after `source env.sh` or adding them to your shell config)

The helpers use the nearest `date-website` checkout from your current directory, falling back to `DATE_WEBSITE_DIR` when you are outside a checkout.

```bash
date-all-start       # start all containers (rebuild with date-all-rebuild)
date-all-stop        # tear everything down
date-all-cleaninit   # reset to fixture data against the dev-all stack

date-all-isolated-start                  # start all isolated variants
date-all-isolated-rebuild                # rebuild and start all isolated variants
date-all-isolated-start-variant kk       # start one isolated variant
date-all-isolated-manage kk <cmd>        # manage one isolated variant
date-all-isolated-cleaninit              # reset the isolated DaTe database
date-all-isolated-stop                   # tear down the isolated stack
```

#### How it works

In shared-data mode, an `init` container runs once on startup. It waits for
PostgreSQL, migrates the distinct `date`, `kk`, and `sf` app sets, and compiles
translations. This ensures association-only apps have tables while all sites
continue to use the same fixture data. All web containers wait for `init` to
complete before accepting requests.

The isolated overlay creates a database for every association and migrates each
one independently. Its `all` profile starts every variant. A variant profile,
such as `kk`, starts only that web container.

`collectstatic` is intentionally skipped: debug mode serves static files
directly from each association's `STATICFILES_DIRS` via the WhiteNoise finder.

The `web` service (port 8002) is named `web` specifically so `clean_init.sh` can target it when running `date-all-cleaninit`.

#### Notes

- Static files are served from source, so CSS/JS edits are picked up without a restart.
- After pulling code with new migrations, recreate the relevant stack. `init` does not re-run once it has succeeded.
- The `date-all-cleaninit` alias passes `COMPOSE_FILE_PATH=docker-compose.dev-all.yml` directly to `clean_init.sh` so it targets the dev-all stack.
- `date-all-isolated-cleaninit` resets only the DaTe database. Other isolated databases intentionally remain independent.

## Backups and Database Upgrades

### `scripts/backup_postgres.sh`

Use this for routine PostgreSQL backups.

Typical usage:

```bash
./scripts/backup_postgres.sh [dev|prod|path/to/env] [output_dir]
```

Behavior:

- resolves an environment file with `scripts/lib/date_env.sh`
- keeps the old `./scripts/backup_postgres.sh [output_dir]` form for local ad-hoc backups
- starts the `db` service if needed
- waits for PostgreSQL readiness
- creates a plain SQL dump
- writes a JSON manifest next to the dump
- includes a SHA-256 checksum in the manifest

Use this before risky schema or infrastructure work, and especially before any major PostgreSQL version upgrade.

For Kubernetes deployments, the Helm chart provides a PostgreSQL backup CronJob that can upload compressed dumps to Backblaze B2. See [Kubernetes and k3s Deployment Notes](kubernetes.md) for the k3s backup workflow.

### `update-postgres.sh`

Use this only for major PostgreSQL version upgrades.

It:

- validates the target env file
- runs `scripts/backup_postgres.sh`
- verifies the current PostgreSQL data directory is on a mounted volume before removing anything
- tears down volumes
- updates `DATE_POSTGRESQL_VERSION`
- recreates the database container
- recreates the target database through `template1`, which also works when `DB_DATABASE=postgres`
- restores the SQL dump
- validates that the restored database is usable and still contains the expected schema footprint

The Compose db service also wraps the upstream Postgres entrypoint so existing volumes that were initialized with the legacy `/var/lib/postgresql/data` layout are moved into the configured `PGDATA` subdirectory on first boot.

This script is destructive if used incorrectly. Read the warnings in the README before running it.

## Project Variant Checks

### `scripts/check_project_variants.py`

Use this after shared settings, template/static path, URL configuration, or
cross-association app changes.

```bash
uv run python scripts/check_project_variants.py
```

It runs `manage.py check` for `date`, `kk`, `biocum`, `pulterit`, `sf`,
`impuls`, and `hf`. Pass one or more project names as arguments to narrow the

## Translation Maintenance

### `scripts/validate_translations.py`

Use this to validate locale completeness before merging translation-heavy work.

```bash
python scripts/validate_translations.py
```

It checks each required locale catalog for:

- missing `django.po` files
- fuzzy entries
- untranslated entries

This is useful after `makemessages`, after large translation edits, and before release branches.

## Privacy Maintenance

### `redact_harassment_logs`

Admin log entries for harassment reports used to store the beginning of the report text in `django_admin_log.object_repr`, because the report model returned its own message from `__str__`. The release that stopped that ships a migration which rewrites the rows that already existed, so every row written before the deploy is covered.

A deploy migrates before the application rolls, and the standby shares the database with the live release, so a pod still running the older image can write one more content-bearing row after the migration has passed. Run the command once the old pods are gone:

```bash
python manage.py redact_harassment_logs
```

It replaces report text in the log with a label such as `Trakasserianmälan #12`, keeps the report id, and reports how many entries it changed. It is safe to run repeatedly and reports `0` when the log is already clean. Backup dumps taken before the deploy still contain the text; decide separately whether those need to expire earlier than the normal retention.

## Event Maintenance

### `backfill_event_background_colors`

Event pages tint their background with the dominant colour of the event's background picture. The colour is recorded when a picture is uploaded, so pictures uploaded before that release have none, and their pages keep the plain page background. Run the command once after the release is live to fill those in:

```bash
python manage.py backfill_event_background_colors --dry-run
python manage.py backfill_event_background_colors
```

It reads each picture from storage (local or S3), skips events that already have a colour, and reports pictures it could not read, such as files that are missing from storage. It writes with `QuerySet.update()`, so it does not change `modified_time` and does not resize the stored picture. The update only applies while the event still has no colour and still holds the picture that was read, so an editor replacing the picture while the command runs keeps the new picture's colour; such events are reported as skipped. It is safe to run repeatedly.

## Data Import / Export Helpers

These scripts are more task-specific and should usually be run only by someone familiar with the target app and data shape:

- `python manage.py import_wordpress_export <xml_path>`
- `scripts/import_alumni.py`
- `scripts/export_subscription_status.py`
- `scripts/export_ctf_guesses.py`
- `scripts/merge_events.py`
- `scripts/bulk_send_confirmation.py`
- `scripts/resend_signup_emails.py`
- `scripts/mass_upload.py`
- `scripts/s3_upload.py`
- `scripts/s3_populate_db.py`
- `scripts/create_album.py`

Before using one of these on shared or production-like data:

- inspect the script first
- verify the target environment file
- confirm whether the script is idempotent
- make a backup if the script mutates stored data

### `import_wordpress_export`

Use this management command as a one-off migration helper for moving the SF association site from WordPress into the existing Django content apps. It is not intended to be a reusable generic WordPress importer; several defaults and parsing rules assume the SF export shape and `sfklubben.fi` upload paths.

It maps SF WordPress posts to `news.Post`, WordPress pages to `staticpages.StaticPage`, and the A&O/Politicus publication pages to `publications.PDFFile` rows grouped into their own publication collections. Other uploaded PDFs are copied as media and stay linked from imported pages, navigation, or app-specific importers such as `exambank`; they are not imported as publications. Local development writes to `MEDIA_ROOT`; when `USE_S3=True`, imported media uses the configured public media storage so links in imported CKEditor content remain public.

Typical SF import:

```bash
PROJECT_NAME=sf python manage.py import_wordpress_export sf-klubben.WordPress.2026-05-09.xml \
  --media-dir sfklubben-export-local/assets/sfklubben.fi \
  --author wp-import \
  --import-nav \
  --replace-nav \
  --import-gallery-redirects \
  --replace-gallery-redirects \
  --import-functionaries
```

Run `--dry-run` first to inspect planned counts. The command matches rows by slug; existing rows are skipped unless `--update-existing` is passed. Publications import reads Issuu links from the exported A&O page (`/ao/`) and stores them as external redirects with the table cover image as `cover_image` when that uploaded image is available. It also reads the exported Politicus page (`/politicus/`), stores Issuu years as external redirects, and stores older linked PDF years as local PDF-backed publications when the target PDF is available in imported media. A&O and Politicus each get their own publication collection and collection logo from the WordPress media library; pass `--skip-publications` to skip those rows. Navigation import reads the WordPress `actual` menu by default; use `--nav-menu <slug>` to import another exported menu. Gallery redirect import reads Google Photos/Drive links from the exported `bildgalleriet` and `gamla-bilder` pages and creates redirect-only `gallery.Album` rows. By default the importer also fetches each share URL's `og:image` preview and stores it as the album thumbnail; pass `--skip-gallery-thumbnails` to suppress those network calls (e.g. for offline imports). Albums that already have a thumbnail are left untouched, and fetch failures are logged and counted in the report rather than aborting the import. Pass `--import-exam-archive` to read the WordPress `tentarkiv` rtbs_tabs payload (a PHP-serialized list of subject tabs) and create one `exambank.ExamArchive` per tab, with one `exambank.ExamFile` per linked PDF (resolved to its already-imported storage path). Combine with `--replace-exam-archive` to clear existing exam archives first. Pass `--import-functionaries` to parse the WordPress `funktionarer` page into board `functionaries.FunctionaryRole` rows and name-only `functionaries.Functionary` rows; it preserves any existing matching member-linked functionary entries. Combine with `--replace-functionaries` only when you intentionally want to clear all existing functionaries first. It writes a JSON report next to the XML by default.

### `import_impuls_static_archive`

Use this one-off migration helper for the Impuls static WordPress archive stored in the repository root under `impuls/`. Unlike the SF importer, this reads the captured static tree: it prefers REST page JSON under `wp-json/wp/v2/pages/`, falls back to canonical HTML pages, parses the current blog listing into `news.Post` rows, imports referenced uploads into public media storage, and can recreate the captured WordPress navigation.

Run a dry-run first:

```bash
PROJECT_NAME=impuls python manage.py import_impuls_static_archive --dry-run --import-nav
```

Then import into a disposable or backed-up target database:

```bash
PROJECT_NAME=impuls python manage.py import_impuls_static_archive \
  --import-nav \
  --replace-nav \
  --author wp-import
```

The command matches pages and posts by slug. Existing rows are skipped unless `--update-existing` is passed. It writes `impuls/impuls-import-report.json` by default after a non-dry run.

## GDPR Requests

Two management commands support GDPR access and erasure requests, and the same logic is exposed to superusers through the member admin (`/admin/members/member/gdpr/`, see `docs/public/admin/members.md`). Both resolve a person by email address, case-insensitively, including people who only signed up for events without a member account.

### `manage.py gdpr_export <email>`

Exports the supported data for an email address from the current site database. Prefer the admin download. If using the CLI, write to a new file with `-o` (created with `0600` permissions). Do not print exports in shared terminals, pod or CI logs, or paste them into support tickets:

```bash
python manage.py gdpr_export user@example.com -o export.json
```

The export covers the member profile (including account metadata such as groups and last login), subscription payments, event signups with preferences and avec relationships, authored events/news, functionary roles, CTF solves and guesses, poll votes, billing invoices, and alumni token creation dates. Credentials (password hashes, 2FA secrets, raw alumni token values) are not included.

### Handling and delivering an export

1. Verify the requester's identity and select the correct association before exporting.
2. Keep the JSON on approved encrypted storage with access limited to the people handling the request. Review it before release and redact third-party information as appropriate.
3. Send it through an approved secure transfer that restricts access to the verified requester. Do not send the raw JSON as a normal email attachment or use a public link.
4. After delivery, remove working copies, including browser downloads and any copies created during transfer. Retain only the request and delivery record required by the association's policy, not the payload.

### `manage.py gdpr_delete <email>`

Anonymizes or deletes personal data for an email address. Always preview first:

```bash
python manage.py gdpr_delete user@example.com --dry-run
python manage.py gdpr_delete user@example.com
```

Erasure policy:

- The member row is kept but anonymized (username becomes `anonymized_<id>`, email/names/contact fields cleared, account deactivated, password unusable, groups and superuser status removed). It is not deleted because authored content, poll votes, and subscription records reference it.
- Event attendee rows are kept but anonymized (name, email, and preferences cleared), since billing invoices cascade from them and are accounting records.
- Functionary names are anonymized; the role/year history is kept.
- CTF guesses, 2FA devices (including passkeys), and alumni tokens are deleted.
- Poll votes, authored content, and invoices are retained.

### Data handled separately

- Harassment reports and recipient settings are not queried or changed here. Reports are case records, not member records. Refer requests involving them to the board or designated case handler for a disclosure decision and any necessary third-party redaction. Follow the separate case process for deleting reports once the case is processed.
- The alumni records and audit history held in Google Sheets are outside this tool. Handle them separately where applicable.

## Recommended Operator Checklist

### After splitting apps

Before running `manage.py remove_stale_contenttypes` after this split, grant the replacement permissions for the new apps:

- `gallery.*` for photo albums and photos
- `exambank.*` for exam archives and files
- `instagram.*` for Instagram URLs
- `harassment.*` for harassment reports and recipients
- `functionaries.*` for functionary roles and assignments

The admin keeps temporary fallbacks to the old `archive`, `social`, and `members` permissions while the stale content types still exist. This includes gallery and exam-bank collections/files, Instagram URLs, harassment reports/recipients, and functionary roles/assignments. Those fallbacks disappear once stale content types and their permissions are removed.

### Before destructive operations

1. Confirm which env file you are targeting.
2. Make a backup.
3. Verify whether the script mutates local-only data, shared data, or production data.
4. Make sure containers are using the expected compose file.

### After maintenance work

1. Restart the relevant services.
2. Run a minimal smoke test on the public site and admin.
3. If translations were touched, run the translation validator and preview one translated locale.
4. Update the docs if the workflow changed.
