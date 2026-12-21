"""Watch project files and fire a callback when they change.

runserver's autoreloader restarts the web process on code changes, but the
database schema stays wherever the startup ``migrate`` left it — a ``git
pull``, branch switch or ``makemigrations`` that brings new migrations leaves
the running site on a stale schema. :class:`MigrationWatcher` polls
``*/migrations/*.py`` under the project root (stdlib only, no Django import)
and fires a callback once a burst of changes has settled.

The Celery worker has no autoreloader at all, so :class:`SourceWatcher` polls
every project ``*.py`` file the same way and lets run-site restart the worker
when the code it imported has changed.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Never descended into (on top of hidden dirs such as .git / .venv and any
# directory holding a pyvenv.cfg): installed packages and JS deps. Their
# migrations don't change under a running dev server, and walking them on
# every poll is the expensive part.
_PRUNED_DIRS = frozenset({"node_modules", "__pycache__", "site-packages"})

# On top of :data:`_PRUNED_DIRS`, the source watcher skips build output and
# collected static/media trees: they may hold copied ``.py`` files (sdist /
# wheel builds) whose churn says nothing about the code the worker runs.
_SOURCE_PRUNED_DIRS = _PRUNED_DIRS | frozenset(
    {"build", "dist", "htmlcov", "media", "static", "staticfiles", "staticroot"}
)

# Relative POSIX path → (mtime_ns, size).
Snapshot = dict[str, tuple[int, int]]


def snapshot_migrations(root: Path) -> Snapshot:
    """Fingerprint every ``<app>/migrations/*.py`` file under *root*."""

    return _snapshot(root, pruned=_PRUNED_DIRS, migrations_only=True)


def snapshot_python_sources(root: Path) -> Snapshot:
    """Fingerprint every project ``*.py`` file under *root* — skipping
    virtualenvs, hidden dirs (``.git``, ``.venv``), ``node_modules``,
    ``__pycache__`` and static/build output."""

    return _snapshot(root, pruned=_SOURCE_PRUNED_DIRS, migrations_only=False)


def _snapshot(root: Path, *, pruned: frozenset[str], migrations_only: bool) -> Snapshot:
    root_str = str(root)
    snapshot: Snapshot = {}
    for dirpath, dirnames, filenames in os.walk(root_str, onerror=_log_walk_error):
        if dirpath != root_str and "pyvenv.cfg" in filenames:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in pruned]
        if migrations_only and os.path.basename(dirpath) != "migrations":
            continue
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError as exc:
                # Typically removed between listing and stat (mid-checkout);
                # the next poll sees the settled state.
                logger.debug("skipping %s: %s", path, exc)
                continue
            rel = Path(os.path.relpath(path, root_str)).as_posix()
            snapshot[rel] = (st.st_mtime_ns, st.st_size)
    return snapshot


def _log_walk_error(exc: OSError) -> None:
    logger.debug("file watcher cannot scan %s: %s", exc.filename, exc)


def changed_paths(old: Snapshot, new: Snapshot) -> list[str]:
    """Paths added, removed or modified between two snapshots, sorted."""

    modified = {path for path in old.keys() & new.keys() if old[path] != new[path]}
    return sorted((old.keys() ^ new.keys()) | modified)


class MigrationWatcher:
    """Poll migration files in a background thread and call *on_change* with
    the changed paths once they have stopped changing for *settle* seconds.

    Subclasses pick the files through :meth:`snapshot` (see
    :class:`SourceWatcher`).

    The baseline snapshot is taken at construction, so changes landing
    between construction and :meth:`start` still fire. The callback runs on
    the watcher thread, so runs never overlap; changes made while it runs
    are picked up by the next poll.
    """

    thread_name = "migration-watcher"

    def __init__(
        self,
        root: Path,
        on_change: Callable[[list[str]], None],
        *,
        interval: float = 1.0,
        settle: float = 1.0,
    ) -> None:
        self._root = root
        self._on_change = on_change
        self._interval = interval
        self._settle = settle
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._baseline = self.snapshot(root)

    @staticmethod
    def snapshot(root: Path) -> Snapshot:
        return snapshot_migrations(root)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=self.thread_name, daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = None) -> None:
        """Stop polling and wait up to *timeout* for an in-flight callback."""

        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            current = self.snapshot(self._root)
            if current == self._baseline:
                continue
            settled = self._wait_until_settled(current)
            if settled is None:
                return
            changed = changed_paths(self._baseline, settled)
            self._baseline = settled
            if not changed:
                continue
            try:
                self._on_change(changed)
            except Exception:
                logger.exception("%s callback failed; still watching", self.thread_name)

    def _wait_until_settled(self, current: Snapshot) -> Snapshot | None:
        """Re-snapshot every *settle* seconds until two in a row match (so a
        checkout touching many files triggers one run). None if stopped."""

        while not self._stop.wait(self._settle):
            latest = self.snapshot(self._root)
            if latest == current:
                return latest
            current = latest
        return None


class SourceWatcher(MigrationWatcher):
    """Like :class:`MigrationWatcher`, but over every project ``*.py`` file
    (see :func:`snapshot_python_sources`) — drives the Celery worker reload."""

    thread_name = "source-watcher"

    @staticmethod
    def snapshot(root: Path) -> Snapshot:
        return snapshot_python_sources(root)
