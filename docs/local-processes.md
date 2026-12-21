# Local processes — Celery, frontends, anything else

The orchestrator multiplexes any number of long-lived processes alongside
`runserver`, with colored log prefixes per stream.

## Celery

```toml
[celery]
app = "myproject.celery"
enabled = true
worker_pool = "solo"
worker_log_level = "info"
worker_extra_args = ["-Q", "default,billing"]
with_beat = false
beat_log_level = "info"
beat_extra_args = []
```

Toggle per-run:

```bash
run-site run --no-celery                  # don't start the worker
run-site run --with-celery-beat           # also start beat
run-site run --with-celery --no-celery-beat
run-site run --no-celery-reload           # don't restart the worker on code changes
```

### Reload on code changes

runserver reloads itself when you edit code; a Celery worker does not, so
background jobs would silently keep running the old code. With
`[celery].reload = true` (the default) run-site polls every `*.py` file under
the project root — skipping hidden directories (`.git`, `.venv`), virtualenvs,
`node_modules`, `__pycache__`, `site-packages` and `build`/`dist`/`static`/
`staticfiles`/`staticroot`/`media`/`htmlcov` — and, once a burst of changes has
settled (about a second without further changes), restarts the worker and
beat:

```
[celery] code changed (app/tasks.py) — restarting the worker
```

The restart sends SIGTERM (Celery's warm shutdown, which lets the current
task finish), waits up to 10 s, then SIGKILLs, and starts the process again
with the same command and environment. Disable with `reload = false` or
`--no-celery-reload` (force on with `--celery-reload`).

### When the worker exits

The worker and beat are supervised. If one exits on its own — a crash, the
OOM killer, a `kill <pid>` to restart it by hand — run-site starts it again
after a short backoff (1 s, doubling up to 30 s) and **the rest of the stack
stays up**: the web process keeps serving and the PostgreSQL/Redis containers
(and their data) are untouched. After 5 exits in a row, each within 10 s of
starting, run-site stops retrying and says so; save a `.py` file (with reload
on) or restart run-site to start it again. Ctrl+C still stops everything.

The web process is not supervised: when runserver exits, the session ends as
before.

`worker_pool = "solo"` is the default for a reason: macOS's `fork()` plus
psycopg/numpy/lxml is a long-running source of mysterious worker silently
dying. Prefer `solo` for dev unless you have a specific reason not to.

## Extra processes

Anything that should run alongside Django:

```toml
[[extra_processes]]
name = "frontend"
command = ["npm", "run", "dev"]
cwd = "."
enabled_default = false
color = "blue"
cli_flag = "--with-frontend"
cli_disable_flag = "--no-frontend"

[[extra_processes]]
name = "qcluster"
command = ["{python}", "{manage_py}", "qcluster"]
cwd = "{manage_dir}"
enabled_default = true
color = "magenta"
```

### Template variables

| Variable | Value |
|---|---|
| `{python}` | Resolved Python *command* — multi-token (e.g. `uv run python`) when configured that way. When `{python}` is the entire token, it's expanded inline as multiple argv tokens. |
| `{manage_py}` | Absolute path to `manage.py`. |
| `{manage_dir}` | Parent directory of `manage.py`. |
| `{project_root}` | Absolute project root. |
| `{port}` | Port `runserver` is listening on. |

### CLI control

| Flag | Effect |
|---|---|
| `--with-<name>` | Start this process even if `enabled_default = false`. |
| `--no-<name>` | Skip this process even if `enabled_default = true`. |
| `cli_flag = "..."` | Override the auto-generated `--with-<name>` flag. |
| `cli_disable_flag = "..."` | Override the auto-generated `--no-<name>` flag. |

### Reserved names

`web`, `pg`, `redis`, `celery`, `celery-beat` — collision is a config
validation error.

### Colors

`cyan`, `green`, `yellow`, `magenta`, `blue`, `red`, `white`. Anything else
fails validation.

## Log multiplexer

Every line from every process is prefixed with the stream name, padded to
12 chars, in its assigned color:

```
web          | [16/May/2026 14:21:09] "GET / HTTP/1.1" 200 1421
celery       | [2026-05-16 14:21:09] task my.task[abc] succeeded
pg           | 2026-05-16 14:21:10 UTC [42] LOG:  database "myproject" ready
```

`PYTHONUNBUFFERED=1` is set on every Python subprocess so stdout flushes
immediately and lines don't pile up in a buffer.

`NO_COLOR=1` disables ANSI escapes (and any non-TTY stdout disables them
automatically). `FORCE_COLOR=1` forces them on (useful when piping into a
log viewer that understands ANSI).
