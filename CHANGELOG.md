# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.23.0] — 2026-12-21

### Added

- **The Celery worker reloads on code changes.** runserver reloads itself,
  the worker did not, so background jobs kept running old code after an edit.
  run-site now polls the project's `*.py` files (skipping `.git`, `.venv`,
  virtualenvs, `node_modules`, `__pycache__` and static/build output) and,
  once a burst of changes settles, restarts the worker and beat: SIGTERM, up
  to 10 s for the warm shutdown, then SIGKILL, then the same command again.
  On by default; turn it off with `[celery].reload = false` or
  `--no-celery-reload` (`--celery-reload` forces it on).

### Fixed

- **A Celery process that exits no longer tears down the whole stack.** Any
  managed process exiting used to end the session, so killing the worker by
  hand to restart it also stopped runserver and removed the PostgreSQL/Redis
  containers, volumes included — a restored database was lost. The worker and
  beat are now supervised: they are restarted after a short backoff (1 s,
  doubling up to 30 s) while web and the database stay up. After 5 exits in a
  row within 10 s of starting, run-site gives up on that process with a clear
  message and keeps the rest running. The web process still ends the session
  when it exits.

## [0.22.1] — 2026-12-07

### Fixed

- **`--no-browser` now means no browser at all.** It used to suppress only
  run-site's homepage tab; django-dev-helpers still opened its autologin tab
  from the runserver process. Whenever run-site decides not to open a browser
  (`--no-browser`, `[django].open_browser = false`, headless session), it now
  exports `DEV_HELPERS_BROWSER_OPENED=1` to runserver, which dev-helpers
  already honours.

## [0.22.0] — 2026-11-05

### Changed

- **Default PostgreSQL image is now `postgres:18`** (was `postgres:16`), in
  `config.py`, the examples and the quickstart. Projects that set
  `[postgres].image` are unaffected. A container kept by `--reuse` is attached
  by name and keeps its own image and volume, so it stays on its old major
  until you remove it (`docker rm -f <slug>-runsite-pg`).
- CI runs the `test-site` matrix against PostgreSQL 17 and 18.

## [0.21.2] — 2026-11-05

### Fixed

- **Baseline init-script no longer fails on Linux hosts.** With
  `fix_search_path` enabled, the `sed`-filtered temp copy of the baseline was
  created by `mkstemp` with mode `0600` and bind-mounted into the PostgreSQL
  container, where the entrypoint reads it as the `postgres` user (a different
  uid) — initdb failed with `Permission denied` and the container exited.
  Docker Desktop on macOS ignores host permissions on bind mounts, which hid
  the bug there. The copy is now `0644`.

## [0.21.1] — 2026-11-01

### Changed

- Import container classes from `testcontainers.community.*`. The top-level
  `testcontainers.postgres` and `testcontainers.redis` modules are deprecated
  shims since testcontainers 4.15.0, which is now the minimum supported version.

## [0.21.0] — 2026-09-13

### Added

- **`migrate` re-runs automatically when migrations change.** runserver's
  autoreloader picks up new code, but the schema used to stay wherever the
  startup `migrate` left it — a `git pull`, branch switch or `makemigrations`
  mid-session meant a manual `migrate` (or a full restart). run-site now polls
  `*/migrations/*.py` under the project root (stdlib only, skipping hidden dirs,
  virtualenvs, `site-packages` and `node_modules`) and, once a burst of changes
  settles, runs `manage.py migrate --noinput` in the background with its output
  under the `migrate` prefix. A failing migrate is reported and the server keeps
  running. On by default via the new `[django].migrate_on_change` knob; disable
  with `migrate_on_change = false` or `--no-migrate-on-change` (`--no-migrate`
  and `migrate = false` turn it off too).

## [0.20.2] — 2026-08-07

### Added

- **Django 6.1 support.** The `test-site` CI matrix now exercises the
  `examples/test_site` fixture against Django 6.1 alongside 5.2 LTS and 6.0,
  and `Framework :: Django :: 6.1` was added to the package classifiers.
  Django 6.1 requires Python >= 3.12, so — mirroring the existing 6.0 rule —
  the `3.11 × 6.1` combination is excluded from the matrix. The CLI itself
  stays Django-free, so nothing in `run_site` changed.

## [0.20.1] — 2026-07-12

### Fixed

- **Ctrl+C could hang forever, orphaning runserver + celery.** `terminate_all`
  ended its SIGKILL escalation with an *unbounded* `proc.exited.wait()`, on the
  assumption that "the uncatchable SIGKILL always lands." It doesn't: `os.killpg`
  can transiently fail with `EPERM` when the target process group holds a
  process the kernel won't let us signal — most often a zombie child of the
  runserver's autoreloader caught mid-reap, which drops the signal for the whole
  group. A single dropped SIGKILL then left the wait blocking indefinitely,
  so `run-site` never returned on Ctrl+C (had to be `kill -9`'d) and left the
  runserver (with its daphne child) and celery orphaned — leaking stale
  containers and dotfiles into the next run. The SIGKILL escalation now
  **retries** the group-kill (landing on the *whole* group once the zombie
  clears, so nothing is orphaned) and is **bounded** by `KILL_SECONDS` (3s) with
  a direct-`os.kill` fallback, guaranteeing shutdown always completes.

## [0.20.0] — 2026-07-07

### Added

- **Browser tab reuse across restarts.** With `django-dev-helpers`' new
  live-reload, a restart now **refreshes the already-open homepage tab** instead
  of opening a new one. After the server is up, run-site queries dev-helpers'
  `/__dev_reload__/clients` endpoint and, when a live tab is already connected,
  skips opening a duplicate. Two new `[django]` knobs: `reuse_browser_tab`
  (default `true`) and `browser_reuse_grace` (default `2.0`, seconds). The check
  uses only `urllib` (the CLI stays Django-free) and is backward-compatible —
  when dev-helpers or its live-reload is absent the endpoint 404s and run-site
  opens a fresh tab exactly as before. Set `reuse_browser_tab = false` to keep
  the old behavior.

## [0.19.0] — 2026-07-06

### Added

- **Shutdown report** — on teardown (Ctrl+C) run-site now prints what
  happened to the container stack: which containers and anonymous volumes
  were removed (`[docker] postgres: removed container
  myproj-runsite-pg-3f9a2c (a1b2c3d4e5f6)` / `removed anonymous volume
  4f5e6d7c8b9a…`), or — with `--reuse` / `remove_volumes = false` — what
  was left behind and why (`left running (reuse)`, `kept volume …
  (remove_volumes=false)`).
- **Deterministic container names in every mode.** Fresh (non-reuse) runs
  no longer get Docker's random names (`sharp_ptolemy`): containers are
  named `{project_slug}-runsite-pg-{suffix}` /
  `{project_slug}-runsite-redis-{suffix}` with a random per-run suffix
  shared by both services, so `docker ps` shows which pair belongs to
  which run and concurrent instances of the same project never collide.
  Reuse-mode names are unchanged (`{project_slug}-runsite-pg`).

## [0.18.0] — 2026-07-06

### Added

- **`[containers].remove_volumes`** — new config knob (default `true`)
  controlling whether the anonymous Docker volumes attached to the PG/Redis
  test containers are deleted together with the containers when run-site
  tears the stack down. `docker rm -v` semantics: Docker removes exactly the
  anonymous volumes it attached to run-site's own containers; named volumes
  and bind mounts are never touched. Set to `false` only for post-mortem
  inspection of a container's data — keeping data between runs is what
  `--reuse` is for. The knob only governs run-site's own teardown: after a
  hard kill (SIGKILL, closed terminal) Ryuk removes the containers
  *including* their anonymous volumes regardless; combine with
  `ryuk = false` for volumes that must survive that too.

### Fixed

- **Every non-reuse run leaked two anonymous Docker volumes.** The
  `postgres` and `redis` images declare `VOLUME` directives
  (`/var/lib/postgresql/data`, `/data`), and the shutdown path removed the
  containers without `-v`, so their anonymous volumes were orphaned on every
  graceful (Ctrl+C) shutdown and silently accumulated on disk. Containers
  are now removed together with their anonymous volumes by default (see
  `[containers].remove_volumes` above). Historical orphans are unlabeled and
  cannot be attributed to run-site — clean them up once with
  `docker volume prune` (note: touches *all* dangling anonymous volumes on
  the machine).
- A failure in the graceful `container.stop()` during shutdown no longer
  silently skips container removal — removal proceeds with `force=True` and
  the failure is logged.

## [0.17.0] — 2026-06-29

### Added

- **`[dump].fix_search_path`** — opt-in flag that streams the dump through
  `sed` during restore to rewrite pg_dump's hardened empty `search_path`
  (`set_config('search_path', '', false)`) back to `public`. Fixes restores
  that fail with `operator does not exist: public.hstore = public.hstore` on
  PG 16+ (e.g. an `hstore` comparison in a trigger `WHEN` clause). Covers
  plain `.sql` (post-start and `init-script`, where a filtered temp copy is
  mounted), gzipped `.sql.gz`, and binary `pg_restore` archives; for binary
  archives it streams `pg_restore -f - | sed | psql`, which disables parallel
  `-j` restore. The on-disk dump is never modified. CLI overrides:
  `--fix-search-path` / `--no-fix-search-path`.
- **Live progress bar for dump restores** — when [`pv`](https://www.ivarch.com/programs/pv.shtml)
  is installed and run-site's output is an interactive terminal, post-start
  restores of plain `.sql` and gzipped `.sql.gz` dumps show a `pv` progress
  bar (the dump is streamed `pv file | … | psql`). Automatic, zero-config, and
  silently absent when `pv` is missing or output is non-interactive (CI,
  piped, headless). Binary `pg_restore` archives and `init-script` restores do
  not show a bar.

### Changed

- The post-start restore pipeline is now an N-stage pipe internally, so
  `gunzip`, `pv`, and `sed` can be composed between the dump source and
  `psql`.

## [0.16.4] — 2026-06-29

### Fixed

- **`run-site` still crashed at container startup with
  `docker.errors.DockerException: ... FileNotFoundError(2, 'No such file or
  directory')` on OrbStack / colima / a stopped Docker Desktop**, even after
  v0.16.3 taught the daemon *check* to honor the active `docker context`. The
  container *launch* path runs through `testcontainers`, which builds its own
  client via `docker.from_env()` — and `from_env()`, unlike the `docker` CLI,
  ignores the active context. So `PostgresContainer(...)` construction resolved
  the platform-default `/var/run/docker.sock` (absent, or a dangling symlink
  left behind by Docker Desktop) and died, even though `docker ps` worked.
  `run-site` now exports `DOCKER_HOST` from the active context before any
  testcontainers client is built, so the SDK client **and** Ryuk's socket
  bind-mount resolve the same endpoint the CLI uses. An explicit `DOCKER_HOST`
  still wins; with no resolvable context it falls back to the default socket.

## [0.16.3] — 2026-06-29

### Fixed

- **`Docker daemon is not reachable` even though `docker ps` worked**, on
  setups where the daemon lives on a non-default socket (OrbStack, colima,
  Docker Desktop). The availability check used `docker.from_env()`, which
  honors `DOCKER_HOST` but — unlike the `docker` CLI — ignores the active
  `docker context`. It now mirrors the CLI's precedence: `DOCKER_HOST` first,
  then the active context endpoint, then `from_env()` as a fallback.

## [0.16.2] — 2026-06-29

### Added

- **Sourceable `.run-site-env.sh` export** so a second terminal can pick up a
  running stack's environment (database / Redis endpoints) with `source`.

## [0.16.1] — 2026-06-05

### Fixed

- **`RuntimeError: reentrant call inside <_io.BufferedWriter>` on terminal
  resize.** The sticky banner's `SIGWINCH` handler redrew the banner by
  writing ANSI sequences directly to stdout. Signal handlers run
  synchronously on the main thread, so a second resize landing mid-write
  re-entered the in-progress `BufferedWriter` write and crashed `run-site`
  (an `RLock` does not help — the same thread already holds it). The handler
  now performs **no I/O**: it only flags a redraw via an `Event`, and a
  dedicated `sticky-redraw` worker thread does the actual redraw off the
  signal/main thread, where a concurrent write merely blocks on the stream
  lock instead of re-entering it. Bursts of resize events coalesce.

## [0.16.0] — 2026-06-01

### Added

- **Restore `pg_dump` directory-format dumps packaged as `.tar.gz`/`.tgz`.**
  A directory dump (`pg_dump -Fd`) that was `tar | gzip`-ed for transport is
  now unwrapped to a temp directory and restored via the container's
  `pg_restore` (which auto-detects the archive format). Previously such a
  file was misread as gzipped SQL and piped into `psql`, failing with
  `Piped restore failed: left=-13 right=3`.

### Changed

- **Dump format is detected by content (magic bytes), not just the filename.**
  `detect_format` now inspects the leading bytes — gzip wrapper, `PGDMP`
  custom-dump magic, or a `tar` header — and falls back to the extension only
  when the content is inconclusive. This fixes archives with non-canonical
  names (e.g. `*.tar.gz`, `backup.bin`) being routed to the wrong loader. The
  three `pg_restore` archive formats (custom / directory / tar) are no longer
  distinguished internally; `pg_restore` identifies the specific format.

## [0.15.0] — 2026-05-25

### Added

- **Container and dump lifecycle messages during startup.** Previously,
  the first thing the user saw after launching `run-site` was a long
  silence — testcontainers booted Postgres and Redis, then `pg_restore`
  replayed the dump, all with no visible output until `[migrate] running
  migrations…` finally appeared. For multi-GB dumps that silence could
  stretch past a minute.

  Both phases now stream messages through the existing log multiplexer:

  ```
  [docker] postgres: starting image=postgres:16…
  [docker] postgres: ready @ 127.0.0.1:54321 (3.4s)
  [docker] redis: starting image=redis:7-alpine…
  [docker] redis: ready @ 127.0.0.1:49153 (1.1s)
  [dump] copying db-backup-20260428.pg_dump (412.7 MB) into container…
  [dump] restoring db-backup-20260428.pg_dump via pg_restore (this may take a while)…
  [migrate] running migrations…
  ```

  `--reuse` runs surface `reusing existing container <id12> @ host:port`
  in place of the `starting…` / `ready…` pair.

- New `progress` keyword argument on `start_containers()` and
  `execute_post_start()` — `Callable[[stream, color, line], None]`
  matching `mux.write`. Defaults to a no-op so library/test callers
  keep the previous silent behavior.

### Notes

- Image pulls on first run still happen inside the testcontainers
  launcher and remain silent — the `starting image=…` line precedes
  any pull. Pre-pull-with-progress would require dropping below
  testcontainers into the raw Docker SDK; not in this release.
- `pg_restore -v` per-table output is still captured by
  `subprocess.run`; you see start/end progress lines but not the
  per-object stream.

## [0.8.0] — 2026-05-12

### Fixed

- **Celery worker no longer fails with `ImproperlyConfigured: Requested
  settings, but settings are not configured.`** Run-site now injects
  `DJANGO_SETTINGS_MODULE` into every subprocess environment, discovered
  from the project's `manage.py` via `discover_settings_module()`.
  Previously, `manage.py`-driven subprocesses (migrate, runserver) worked
  because `manage.py` does `os.environ.setdefault("DJANGO_SETTINGS_MODULE",
  ...)` itself, but `python -m celery -A <app> worker` skips `manage.py`
  entirely — so any celery app that does `app.config_from_object(
  "django.conf:settings")` without its own `setdefault` would crash at
  startup. The new behavior uses `setdefault` semantics, so a user-exported
  `DJANGO_SETTINGS_MODULE` still wins.

## [0.7.0] — 2026-05-12

### Changed

- **`[postgres].enabled` and `[redis].enabled` now default to `"auto"`**
  (matching `[sqlite].enabled`). On every run, run-site scans the
  project's settings module and only starts the Postgres / Redis
  container when settings actually reference that backend
  (`django.db.backends.postgresql`, `postgres://`, `django_redis`,
  `redis://`, `CELERY_BROKER_URL`, …). Projects that don't use one of
  these services now boot without the corresponding container — and
  with neither Postgres nor Redis enabled, the Docker availability
  check is skipped entirely.

  **Breaking:** if your `settings.py` doesn't statically reference a
  service that you still want booted (e.g. for a fixture import step
  before settings change), set `enabled = true` explicitly in
  `runsite.toml`.

### Fixed

- `--version` test no longer asserts a hardcoded version string; reads
  the package's `__version__` so it tracks releases automatically.

## [0.6.0] — 2026-05-11

### Added

- **Managed SQLite mode.** New `[sqlite]` section + `--sqlite` / `--no-sqlite`
  CLI flags. With `--reuse`, run-site keeps the file at
  `<project_root>/.run-site/<slug>.sqlite3` (or an explicit
  `[sqlite].path`) across runs. Without `--reuse`, the DB is a random
  temp file removed on exit — mirroring the ephemeral testcontainer
  behavior. `database_url` is exposed to the project as
  `sqlite:///<abspath>` via the standard `[env]` mapping.
- **Tri-state `enabled`.** `[postgres].enabled`, `[redis].enabled`, and
  `[sqlite].enabled` now accept `true | false | "auto"`. The
  `"auto"` value statically scans your project's settings module
  (following one level of `from .base import *`) for engine strings
  (`django.db.backends.{postgresql,sqlite3}`), URL schemes
  (`postgres://`, `sqlite:///`), and Redis hints (`django_redis`,
  `RedisCache`, `redis://`, `CELERY_BROKER_URL`). Defaults: postgres
  and redis stay `true` (backward compatible); sqlite is `"auto"`.
- **`.gitignore` warning.** When run-site creates the persistent
  `.run-site/` directory for a `--reuse` SQLite file, it checks
  `.gitignore` and warns if `.run-site` isn't listed.
- Sidecar gains a `[sqlite]` block (path + url + ephemeral flag) when
  SQLite mode is active, alongside the existing `[postgres]` / `[redis]`
  blocks.

### Fixed

- `--from-dump` / `[dump].default_path` requested under SQLite mode now
  fails fast with a clear message (mirroring the existing
  `--no-postgres` + dump refusal).

## [0.5.0] — 2026-05-11

### Added

- **Optional services.** New `[postgres].enabled` and `[redis].enabled`
  config keys (with matching `--no-postgres` / `--no-redis` CLI flags) let
  you skip the corresponding testcontainer entirely. A disabled service
  pulls no image, starts no container, omits its `DEV_HELPERS_*` env
  vars, drops its `database_url` / `redis_url` / `db_*` / `redis_*`
  mappings from the project `[env]` lookup, and removes its block from
  the runtime sidecar. With both Postgres and Redis disabled, the Docker
  availability check is skipped too — useful for SQLite-only,
  cache-less stacks on machines without Docker running.
- `examples/runsite.sqlite.toml` — ready-to-copy SQLite/no-Docker config.
- The banner gracefully marks disabled services as `disabled` and tailors
  the `Lifecycle:` line to only the services it actually started (or
  hides it entirely when nothing was started).
- `runsite.toml` is now fully optional: with no config file at all,
  `run-site run` falls back to documented defaults for every section
  (Postgres + Redis testcontainers, `manage.py` auto-detected,
  `runserver` on `127.0.0.1`, `admin / admin` superuser, slug derived
  from the project root). Add config only to override.
- Auto-derived `project_slug` is now sanitized to `[A-Za-z0-9_.-]+`
  (falling back to `runsite` for empty / unusable directory names), so
  project roots with spaces or other oddities don't break validation
  when the user never sets `project_slug` explicitly.

### Changed

- **PyPI distribution renamed** `run-site` → `django-run-site`. The
  installed CLI command (`run-site`) and the Python import name
  (`run_site`) are **unchanged** — only the dist name on PyPI moves, so
  installation goes from `uv tool install run-site` to
  `uv tool install django-run-site`. Existing users on `run-site` should
  uninstall it and install `django-run-site`; everything they invoke
  afterwards (the `run-site` command, `from run_site import …`,
  `[tool.run-site]` in `pyproject.toml`) keeps working as before.
- `uv tool run run-site …` recipes in the docs now use the explicit
  `uv tool run --from django-run-site run-site …` form, since the
  distribution name and CLI command name differ.

### Fixed

- Asking for a dump load (`--from-dump` / `[dump].default_path`) with
  Postgres disabled now fails fast with a clear message instead of
  attempting to load against a container that was never started.
- Container teardown on partial-start failures no longer crashes when the
  half-started service has no container id yet.
- Sidecar URL rendering URL-encodes the Postgres user/password, matching
  the contract `build_subprocess_env` already uses, so values with `@`,
  `/`, `:`, or spaces produce a parseable connection URL.

## [0.4.0] — 2026-05-07

First release under the (then-new) PyPI name **`run-site`** — note: a
later Unreleased version renames the distribution again to
**`django-run-site`** (see above). The Python module is `run_site` and
the repo continues to live at `iplweb/django-run-site`.

### Added

- `run-site init` — generate a working `runsite.toml` from the project
  layout. Detects `manage.py` (root, `src/`, or up to two directories
  deep), the Django project module, Celery, and `uv`. When `uv` is on
  PATH it writes `[python].command = ["uv", "run", "--no-sync", "python"]`.
- `.run-site-config` runtime sidecar — TOML dotfile written to the
  project root with live ports + connection URLs (web / postgres / redis /
  celery). Created **before** `pre_serve` hooks and **before**
  `runserver`, so `django-dev-helpers` (and any other tooling) can read
  it from `AppConfig.ready()`. Removed on clean shutdown.
- `[django].web_command` — replace `manage.py runserver` with daphne,
  uvicorn, gunicorn, or anything else. Same template substitution as
  `[[extra_processes]].command`, plus a new `{bind}`.
- Banner overhaul: copy-paste-ready `psql` command, libpq env-var line
  (`PGHOST=… PGPORT=… PGDATABASE=… PGUSER=… PGPASSWORD=…`), dev
  superuser status (created / reset / unchanged / disabled) with
  credentials shown only when the password we'd print actually matches
  what's in the DB, container `Lifecycle:` line that explains
  `--reuse` and the cleanup `docker rm -f` snippet, Celery enable hint
  when disabled in config, and `Sidecar:` path.
- `manage.py` auto-detection now scans one and two directories deep
  (e.g. `test_project/manage.py`, `tests/test_project/manage.py`),
  skipping `.venv`, `node_modules`, `__pycache__`, `build`, `dist`,
  `.git`, `.tox`, …; ambiguous matches are filtered to those that
  AST-confirmed `import django`, with a clear error listing remaining
  candidates if more than one passes.
- Honest top-of-README framing: "uvx-wannabe for full-fledged Django
  sites" with the actual primary use case (parallel per-worktree
  stacks, non-conflicting auto-picked ports, `.run-site-config` for
  human + agent discoverability).

### Changed

- **PyPI distribution renamed** `django-run-site` → `run-site`. The
  Python import name went from `django_run_site` to `run_site`. The
  CLI binary went from `django-run-site` to `run-site`. Repo URL
  unchanged. Existing users: uninstall the old name and install
  `run-site`.
- `--manage-py` and `--python` relative paths now anchor to
  `project_root`, not CWD — important for `--from-git` users who
  invoke the CLI from an unrelated directory.
- `<project_root>/.venv/bin/python` is now preferred over
  `$VIRTUAL_ENV` so `uv tool run run-site` and `pipx run run-site`
  don't pick the wrapper tool's own venv (which has no Django).

### Fixed

- Stop calling `Path.resolve()` on Python interpreter paths — `uv venv`
  symlinks `.venv/bin/python` to the upstream interpreter; resolving
  the symlink lands on a path with no `pyvenv.cfg` in scope, so
  CPython runs in non-venv mode and `import django` fails. Replaced
  with `os.path.abspath` (collapses `..` / `.`, prepends CWD if
  relative, leaves symlinks alone).

## [0.3.0] — 2026-05-07

Initial implementation of the v0.3 spec — pure CLI orchestrator (no Django dependency).

### Added

- `run-site run` command — orchestrates a local Django dev stack:
  - PostgreSQL + Redis testcontainers on random or named ports.
  - Optional dump load (`.sql`, `.sql.gz`, `.dump`/`.pgdump`).
  - Local subprocess `migrate`, superuser creation, `runserver`, Celery worker/beat,
    extra processes — multiplexed log output with colored prefixes.
  - HTTP probe + browser open of homepage.
  - `--reuse` for stable named containers between runs.
- `--from-git URL` — clone a remote Django project, set up venv, install
  deps (`uv sync` / `pip install`), and run it. With `--branch`, `--tag`,
  `--commit`, `--checkout-path`, `--no-cache`, `--no-pull`, `--no-install`,
  `--force-reset`.
- `--from-path PATH` — run a Django project from any local directory without
  changing CWD.
- Two-pass CLI parsing — hooks may register dynamic flags via `cli_args` /
  `cli_disable_flag` in `runsite.toml`.
- Hook stages: `pre_containers`, `post_containers`, `pre_dump`, `post_dump`,
  `post_migrate`, `post_superuser`, `pre_serve`, `post_stop`. Both
  `type = "command"` (host shell) and `type = "django"` (`manage.py shell -c`)
  are supported, with a JSON context passed to Django callables.
- `DEV_HELPERS_*` env contract — every value documented in the spec is set on
  the `runserver` subprocess so [`django-dev-helpers`](https://github.com/iplweb/django-dev-helpers)
  can pick them up without direct dependency.
- `run-site doctor` — config + manage.py + Docker + git/uv sanity
  check, no containers started.
- TOML config (`runsite.toml` or `[tool.run-site]` in `pyproject.toml`)
  with full validation.

### Notes

- Django integration features (autologin, dotfiles, agent help) live in the
  separate [`django-dev-helpers`](https://github.com/iplweb/django-dev-helpers)
  package and are wired through env-var contract — see
  [docs/with-django-dev-helpers.md](docs/with-django-dev-helpers.md).
