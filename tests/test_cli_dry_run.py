"""CLI smoke tests — --version, --help, --dry-run, doctor."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from run_site import __version__
from run_site.cli import _build_web_argv, main
from run_site.config import RunSiteConfig


def run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_version_prints_and_exits(capsys) -> None:
    code, out, _ = run_cli(["--version"], capsys)
    assert code == 0
    assert __version__ in out


def test_top_level_help(capsys) -> None:
    code, out, _ = run_cli(["--help"], capsys)
    assert code == 0
    assert "run-site" in out
    assert "doctor" in out


def test_unknown_command(capsys) -> None:
    code, _out, err = run_cli(["bogus"], capsys)
    assert code == 64
    assert "Unknown command" in err


def test_run_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    """--dry-run should print a report and exit 0 without touching Docker."""

    cfg = tmp_path / "runsite.toml"
    cfg.write_text(
        'project_slug = "demo"\n'
        '[postgres]\nimage = "postgres:18"\n'
        '[redis]\nimage = "redis:7-alpine"\n'
    )
    (tmp_path / "manage.py").write_text("# fake\n")
    # No .venv exists in tmp_path, so we pass --no-install to skip venv setup.
    monkeypatch.chdir(tmp_path)
    code, out, _ = run_cli(["run", "--dry-run", "--no-install"], capsys)
    assert code == 0
    assert "run-site dry-run" in out
    assert "demo" in out


def test_run_help_includes_hook_args(tmp_path: Path, monkeypatch, capsys) -> None:
    """When config has hook cli_args they appear in --help."""

    cfg = tmp_path / "runsite.toml"
    cfg.write_text(
        'project_slug = "demo"\n'
        "[[hooks.post_migrate]]\n"
        'type = "django"\n'
        'callable = "myproj.hooks:fetch_pbn_token"\n'
        "[[hooks.post_migrate.cli_args]]\n"
        'flag = "--get-pbn-token-from"\n'
        'dest = "pbn_ssh_source"\n'
        'metavar = "USER@HOST"\n'
        'help = "Fetch token from SSH host"\n'
    )
    (tmp_path / "manage.py").write_text("")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        main(["run", "--help"])
    out = capsys.readouterr().out
    assert "--get-pbn-token-from" in out
    assert "Hook arguments" in out


def test_mutually_exclusive_source_flags(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    code, _out, err = run_cli(
        ["run", "--from-git", "https://example.com/r.git", "--from-path", str(tmp_path)],
        capsys,
    )
    assert code != 0
    assert "mutually exclusive" in err


def test_force_reset_is_recognised_by_pre_parser() -> None:
    """``--force-reset`` is consumed by the *pre*-parser too, so it
    actually reaches ``resolve_git_source()`` on the dirty-checkout
    path — not just the full parser run after Git resolution."""

    from run_site.cli import _pre_parse

    pre = _pre_parse(["--from-git", "https://example.com/foo.git", "--force-reset", "--yes"])
    assert pre.force_reset is True
    assert pre.from_git == "https://example.com/foo.git"


def test_apply_cli_overrides_restore_jobs_overrides_config(
    minimal_config,
) -> None:
    """``--restore-jobs N`` must end up in the effective ``config.dump``,
    not be silently dropped."""

    import argparse

    from run_site.cli import _apply_cli_overrides

    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind=None,
        restore_jobs=4,
        no_install=False,
        fix_search_path=None,
    )
    out = _apply_cli_overrides(minimal_config, opts)
    assert out.dump.restore_jobs == 4


def test_apply_cli_overrides_fix_search_path(minimal_config) -> None:
    """--fix-search-path / --no-fix-search-path override config; absence
    (None) leaves the config value untouched."""

    import argparse
    from dataclasses import replace

    from run_site.cli import _apply_cli_overrides

    base = {
        "postgres_image": None,
        "redis_image": None,
        "bind": None,
        "restore_jobs": None,
        "no_install": False,
    }
    # Flag on overrides a config that has it off.
    on = _apply_cli_overrides(minimal_config, argparse.Namespace(fix_search_path=True, **base))
    assert on.dump.fix_search_path is True

    # Flag off overrides a config that has it on.
    cfg_on = replace(minimal_config, dump=replace(minimal_config.dump, fix_search_path=True))
    off = _apply_cli_overrides(cfg_on, argparse.Namespace(fix_search_path=False, **base))
    assert off.dump.fix_search_path is False

    # Absent (None) leaves config as-is.
    unset = _apply_cli_overrides(cfg_on, argparse.Namespace(fix_search_path=None, **base))
    assert unset.dump.fix_search_path is True


def test_apply_cli_overrides_bind_propagates_to_display_host(
    minimal_config,
) -> None:
    """``--bind HOST`` must also set the banner's display host — otherwise
    the banner advertises ``http://localhost:…`` while runserver listens
    on a different hostname."""

    import argparse

    from run_site.cli import _apply_cli_overrides

    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind="mac-mini-micha",
        restore_jobs=None,
        no_install=False,
        fix_search_path=None,
    )
    out = _apply_cli_overrides(minimal_config, opts)
    assert out.django.runserver_bind == "mac-mini-micha"
    assert out.django.runserver_display_host == "mac-mini-micha"


def test_apply_cli_overrides_bind_zero_falls_back_to_localhost(
    minimal_config,
) -> None:
    """``--bind 0.0.0.0`` binds to all interfaces but isn't itself
    browseable — the banner should still show ``localhost``."""

    import argparse

    from run_site.cli import _apply_cli_overrides

    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind="0.0.0.0",
        restore_jobs=None,
        no_install=False,
        fix_search_path=None,
    )
    out = _apply_cli_overrides(minimal_config, opts)
    assert out.django.runserver_bind == "0.0.0.0"
    assert out.django.runserver_display_host == "localhost"


def test_apply_cli_overrides_bind_from_env_var(
    minimal_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``RUN_SITE_BIND=0.0.0.0`` should drive the bind when no CLI flag
    is given — convenience for "always expose to LAN"."""

    import argparse

    from run_site.cli import _apply_cli_overrides

    monkeypatch.setenv("RUN_SITE_BIND", "0.0.0.0")
    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind=None,
        restore_jobs=None,
        no_install=False,
        fix_search_path=None,
    )
    out = _apply_cli_overrides(minimal_config, opts)
    assert out.django.runserver_bind == "0.0.0.0"
    assert out.django.runserver_display_host == "localhost"


def test_apply_cli_overrides_cli_bind_wins_over_env(
    minimal_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit ``--bind`` must override ``RUN_SITE_BIND`` env."""

    import argparse

    from run_site.cli import _apply_cli_overrides

    monkeypatch.setenv("RUN_SITE_BIND", "0.0.0.0")
    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind="192.168.1.42",
        restore_jobs=None,
        no_install=False,
        fix_search_path=None,
    )
    out = _apply_cli_overrides(minimal_config, opts)
    assert out.django.runserver_bind == "192.168.1.42"


def test_apply_cli_overrides_source_no_install_folds_into_opts(
    minimal_config,
) -> None:
    """``[source].no_install = true`` must turn ``opts.no_install`` on so
    venv setup is skipped, mirroring the CLI flag."""

    import argparse
    from dataclasses import replace

    from run_site.cli import _apply_cli_overrides

    cfg = replace(minimal_config, source=replace(minimal_config.source, no_install=True))
    opts = argparse.Namespace(
        postgres_image=None,
        redis_image=None,
        bind=None,
        restore_jobs=None,
        no_install=False,
        fix_search_path=None,
    )
    _apply_cli_overrides(cfg, opts)
    assert opts.no_install is True


def test_celery_active_with_flag_enables_when_app_set(minimal_config) -> None:
    """``--with-celery`` should enable Celery even when ``[celery].enabled
    = false``, as long as an app is configured. Otherwise the flag is a
    no-op surprise."""

    import argparse
    from dataclasses import replace

    from run_site.cli import _celery_active

    cfg = replace(
        minimal_config,
        celery=replace(minimal_config.celery, enabled=False, app="demo.celery"),
    )
    opts = argparse.Namespace(with_celery=True, with_beat=None)
    assert _celery_active(cfg, opts) is True


def test_celery_active_with_flag_no_app_stays_off(minimal_config) -> None:
    """``--with-celery`` without ``[celery].app`` cannot enable Celery —
    we have nothing to spawn."""

    import argparse

    from run_site.cli import _celery_active

    opts = argparse.Namespace(with_celery=True, with_beat=None)
    assert _celery_active(minimal_config, opts) is False


def test_celery_active_no_celery_flag_overrides_enabled(minimal_config) -> None:
    """``--no-celery`` always wins."""

    import argparse
    from dataclasses import replace

    from run_site.cli import _celery_active

    cfg = replace(
        minimal_config,
        celery=replace(minimal_config.celery, enabled=True, app="demo.celery"),
    )
    opts = argparse.Namespace(with_celery=False, with_beat=None)
    assert _celery_active(cfg, opts) is False


@pytest.mark.parametrize(
    ("migrate", "migrate_on_change", "no_migrate", "cli", "expected"),
    [
        (True, True, False, None, True),  # default: on
        (True, False, False, None, False),  # config off
        (True, False, False, True, True),  # --migrate-on-change beats config
        (True, True, False, False, False),  # --no-migrate-on-change beats config
        (True, True, True, True, False),  # --no-migrate disables everything
        (False, True, False, True, False),  # [django].migrate = false too
    ],
)
def test_migrate_on_change_active_precedence(
    minimal_config, migrate, migrate_on_change, no_migrate, cli, expected
) -> None:
    import argparse
    from dataclasses import replace

    from run_site.cli import _migrate_on_change_active

    cfg = replace(
        minimal_config,
        django=replace(minimal_config.django, migrate=migrate, migrate_on_change=migrate_on_change),
    )
    opts = argparse.Namespace(no_migrate=no_migrate, migrate_on_change=cli)
    assert _migrate_on_change_active(cfg, opts) is expected


def test_migrate_on_change_flag_parses() -> None:
    from run_site.cli import _build_full_parser

    parser = _build_full_parser(hooks=(), extra_processes=(), program="run-site")
    assert parser.parse_args([]).migrate_on_change is None
    assert parser.parse_args(["--migrate-on-change"]).migrate_on_change is True
    assert parser.parse_args(["--no-migrate-on-change"]).migrate_on_change is False


@pytest.mark.parametrize(
    ("exit_code", "expected", "unexpected"),
    [
        (0, "fake-manage migrate --noinput", "failed"),
        (3, "migrate failed (exit 3)", "interrupted"),
    ],
)
def test_rerun_migrate_streams_output_and_reports_failure(
    tmp_path: Path, exit_code, expected, unexpected
) -> None:
    import sys

    from run_site.cli import _rerun_migrate
    from run_site.log_multiplexer import captured_multiplexer

    manage_py = tmp_path / "manage.py"
    manage_py.write_text(
        f"import sys\nprint('fake-manage', *sys.argv[1:])\nsys.exit({exit_code})\n"
    )
    with captured_multiplexer() as (mux, buf):
        _rerun_migrate(
            ["app/migrations/0002_x.py"],
            python=(sys.executable,),
            manage_py=manage_py,
            env=dict(__import__("os").environ),
            cwd=tmp_path,
            mux=mux,
        )
    output = buf.getvalue()
    assert "migrations changed (app/migrations/0002_x.py)" in output
    assert expected in output
    assert unexpected not in output


@pytest.mark.parametrize(
    ("reload", "cli", "expected"),
    [
        (True, None, True),  # default: on
        (False, None, False),  # [celery].reload = false
        (False, True, True),  # --celery-reload beats config
        (True, False, False),  # --no-celery-reload beats config
    ],
)
def test_celery_reload_active_precedence(minimal_config, reload, cli, expected) -> None:
    import argparse

    from run_site.cli import _celery_reload_active

    cfg = replace(minimal_config, celery=replace(minimal_config.celery, reload=reload))
    opts = argparse.Namespace(celery_reload=cli)
    assert _celery_reload_active(cfg, opts) is expected


def test_celery_reload_flag_parses() -> None:
    from run_site.cli import _build_full_parser

    parser = _build_full_parser(hooks=(), extra_processes=(), program="run-site")
    assert parser.parse_args([]).celery_reload is None
    assert parser.parse_args(["--celery-reload"]).celery_reload is True
    assert parser.parse_args(["--no-celery-reload"]).celery_reload is False


def test_celery_status_label_mentions_reload(minimal_config) -> None:
    import argparse

    from run_site.cli import _celery_status_label

    cfg = replace(
        minimal_config,
        celery=replace(minimal_config.celery, enabled=True, app="demo.celery"),
    )
    on = argparse.Namespace(with_celery=None, with_beat=None, celery_reload=None)
    off = argparse.Namespace(with_celery=None, with_beat=None, celery_reload=False)
    assert "reloads on *.py changes" in _celery_status_label(cfg, on)
    assert "reloads" not in _celery_status_label(cfg, off)


def test_restart_celery_restarts_every_celery_process() -> None:
    from unittest.mock import MagicMock

    from run_site.cli import _restart_celery
    from run_site.log_multiplexer import captured_multiplexer

    group = MagicMock()
    worker, beat = object(), object()
    with captured_multiplexer() as (mux, buf):
        _restart_celery(
            ["app/tasks.py", "app/models.py", "a.py", "b.py"],
            proc_group=group,
            procs=[worker, beat],
            mux=mux,
        )
    assert [c.args for c in group.restart.call_args_list] == [(worker,), (beat,)]
    assert (
        "code changed (app/tasks.py, app/models.py, a.py (+1 more)) — restarting the worker"
        in buf.getvalue()
    )


def test_source_change_triggers_celery_restart(tmp_path: Path) -> None:
    """Wiring as in ``run``: SourceWatcher → _restart_celery → group.restart."""

    import threading
    from unittest.mock import MagicMock

    from run_site.cli import _restart_celery
    from run_site.log_multiplexer import captured_multiplexer
    from run_site.migration_watcher import SourceWatcher

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "tasks.py").write_text("x = 1\n")
    restarted = threading.Event()
    group = MagicMock()
    group.restart.side_effect = lambda proc: restarted.set()
    worker = object()
    with captured_multiplexer() as (mux, _buf):
        watcher = SourceWatcher(
            tmp_path,
            on_change=lambda changed: _restart_celery(
                changed, proc_group=group, procs=[worker], mux=mux
            ),
            interval=0.05,
            settle=0.05,
        )
        watcher.start()
        try:
            (tmp_path / "app" / "tasks.py").write_text("x = 2  # changed\n")
            assert restarted.wait(timeout=3.0)
        finally:
            watcher.stop(timeout=2)
    group.restart.assert_called_once_with(worker)


def test_force_reset_threads_into_resolve_git_source(tmp_path: Path, monkeypatch, capsys) -> None:
    """End-to-end: invoking ``run-site run --from-git ... --force-reset``
    must call ``resolve_git_source(force_reset=True)``."""

    from run_site import cli as cli_mod
    from run_site.errors import RunSiteError

    seen: dict[str, object] = {}

    def fake_resolve_git_source(**kwargs):
        seen.update(kwargs)
        # Bail out with a known error so the run flow stops before
        # touching Docker / Postgres in this unit test.
        raise RunSiteError("stopping early in test")

    monkeypatch.setattr(cli_mod, "resolve_git_source", fake_resolve_git_source)
    monkeypatch.chdir(tmp_path)

    code, _out, err = run_cli(
        [
            "run",
            "--from-git",
            "https://example.com/foo.git",
            "--checkout-path",
            str(tmp_path / "checkout"),
            "--force-reset",
            "--yes",
        ],
        capsys,
    )
    assert code != 0
    assert "stopping early in test" in err
    assert seen.get("force_reset") is True


# ---------------------------------------------------------------------------
# _build_web_argv — runserver default + [django].web_command override
# ---------------------------------------------------------------------------


def test_build_web_argv_defaults_to_runserver(minimal_config: RunSiteConfig) -> None:
    """Without web_command, the orchestrator runs Django's builtin server."""

    argv = _build_web_argv(
        config=minimal_config,
        python=("/usr/bin/python",),
        manage_py=Path("/proj/manage.py"),
        runserver_port=8123,
    )
    assert argv == (
        "/usr/bin/python",
        "/proj/manage.py",
        "runserver",
        "127.0.0.1:8123",
    )


def test_build_web_argv_uses_override_with_substitution(
    minimal_config: RunSiteConfig,
) -> None:
    """web_command tokens go through the same substitution as
    [[extra_processes]].command — including a new ``{bind}``."""

    cfg = replace(
        minimal_config,
        django=replace(
            minimal_config.django,
            web_command=(
                "{python}",
                "-m",
                "daphne",
                "-b",
                "{bind}",
                "-p",
                "{port}",
                "demo.asgi:application",
            ),
        ),
    )
    argv = _build_web_argv(
        config=cfg,
        python=("/usr/bin/python",),
        manage_py=Path("/proj/manage.py"),
        runserver_port=8123,
    )
    assert argv == (
        "/usr/bin/python",
        "-m",
        "daphne",
        "-b",
        "127.0.0.1",
        "-p",
        "8123",
        "demo.asgi:application",
    )


def test_build_web_argv_inline_expands_multitoken_python(
    minimal_config: RunSiteConfig,
) -> None:
    """``{python}`` alone in a token expands to multiple argv entries —
    same rule as extra_processes — so ``["uv", "run", "python"]`` doesn't
    end up shell-quoted."""

    cfg = replace(
        minimal_config,
        django=replace(
            minimal_config.django,
            web_command=("{python}", "-m", "uvicorn", "demo.asgi:application"),
        ),
    )
    argv = _build_web_argv(
        config=cfg,
        python=("uv", "run", "python"),
        manage_py=Path("/proj/manage.py"),
        runserver_port=9000,
    )
    assert argv[:3] == ("uv", "run", "python")
    assert argv[3:] == ("-m", "uvicorn", "demo.asgi:application")
