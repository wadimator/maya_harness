"""The sessions on disk that outlive their harness: find them, describe them, stop them.

* A session directory is `%TEMP%/maya_harness/sessions/maya_harness_<project>_<pid>_*`.
  `Session.release` writes `state.json` in it: the project, the Maya pid and creation time, the
  address. Only a released Maya outlives its harness, and only it is to be found: a Maya still
  starting, or one of a pool, has none. `status`, `exec` and the cleanup read it, not the
  directory name: after the prefix comes the project, and a project name with `_` in it
  (`Retarget_Master`) cannot be split into a pid.
* A directory is kept while its Maya is alive. One without a readable `state.json` is removed
  only a day after it was made: its harness may still be running.
* Windows reuses pids: a Maya is alive only with the creation time `state.json` recorded.
* The directories are under `SESSIONS`, not right in `%TEMP%`: the versions before kept theirs
  at `%TEMP%/maya_harness_*`, with a `runner_pid` in `state.json`; they would read the
  `state.json` of this version as broken and remove the directory of a live Maya a day later.
* A standalone Maya (`mayapy`) has its directory under `MAYAPY_SESSIONS`, and `backend` in its
  `state.json`: the versions before take only `maya.exe` for a live Maya, and their cleanup would
  remove the directory of a live standalone one in `SESSIONS`. This version reads both.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import call, process

PREFIX = "maya_harness_"
STATE_FILE = "state.json"
SESSIONS = Path("maya_harness") / "sessions"  # under the temp directory: the GUI Mayas
MAYAPY_SESSIONS = Path("maya_harness") / "standalone-sessions"  # the standalone ones
UNCLAIMED_AGE = 24 * 60 * 60  # seconds a directory without a readable state.json is kept


@dataclass(frozen=True)
class State:
    """The contents of `state.json`. `started` is seconds since the epoch, `ttl` minutes."""

    project: str
    project_root: str
    maya_pid: int
    url: str
    started: float
    ttl: int
    maya_created: int
    backend: str = "gui"


@dataclass(frozen=True)
class Record:
    """A session found on disk: its directory and its state.json."""

    root: Path
    state: State

    @property
    def work(self) -> Path:
        return self.root / "work"


def read_state(root: Path) -> State | None:
    """The state of the session in `root`; None when `state.json` is missing, broken or holds a
    pid that is not a number."""
    try:
        data = json.loads((root / STATE_FILE).read_text(encoding="utf-8"))
        state = State(
            project=str(data["project"]),
            project_root=str(data["project_root"]),
            maya_pid=data["maya_pid"],
            url=str(data["url"]),
            started=float(data["started"]),
            ttl=int(data["ttl"]),
            maya_created=int(data["maya_created"]),
            backend=str(data.get("backend", "gui")),
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if not isinstance(state.maya_pid, int) or isinstance(state.maya_pid, bool):
        return None
    return state


def write_state(root: Path, state: State) -> None:
    (root / STATE_FILE).write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")


def roots(temp: Path) -> list[Path]:
    """The session directories under `temp`, of both backends."""
    return [root for sessions in (SESSIONS, MAYAPY_SESSIONS) for root in (temp / sessions).glob(f"{PREFIX}*")]


def remove_stale(
    temp: Path,
    now: Callable[[], float] = time.time,
    maya: Callable[[int, int], bool] = process.maya_alive,
) -> list[Path]:
    """Removes the session directories under `temp` nobody holds; returns them."""
    removed = []
    for root in roots(temp):
        if not root.is_dir():
            continue
        state = read_state(root)
        if state is None:
            try:
                fresh = now() - root.stat().st_mtime < UNCLAIMED_AGE
            except OSError:
                continue
            if fresh:
                continue
        elif maya(state.maya_pid, state.maya_created):
            continue
        shutil.rmtree(root, ignore_errors=True)
        removed.append(root)
    return removed


def running(temp: Path, maya: Callable[[int, int], bool] = process.maya_alive) -> list[Record]:
    """The sessions under `temp` whose Maya is alive, the latest started last."""
    found = []
    for root in roots(temp):
        state = read_state(root) if root.is_dir() else None
        if state is not None and maya(state.maya_pid, state.maya_created):
            found.append(Record(root, state))
    return sorted(found, key=lambda session: session.state.started)


def of_project(found: list[Record], root: Path) -> list[Record]:
    """The sessions started from the project at `root`, the latest last. By the project root, not
    the project name: a worktree has the same name, and its Maya has the other tree on sys.path."""
    return [item for item in found if Path(item.state.project_root) == root]


def select(found: list[Record], url: str | None, root: Path | None) -> Record | None:
    """The session at `url`; without one, the latest of the project at `root`. None when there is
    none: a Maya at `url` may be no session of maya_harness."""
    if url:
        return next((item for item in found if item.state.url == url), None)
    assert root is not None
    mine = of_project(found, root)
    return mine[-1] if mine else None


def describe(record: Record, now: float) -> dict[str, Any]:
    """A session for `status` and `stop`: `busy` — the seconds of the running call, None when none
    runs; `idle` — since the last call; `windows` — what Maya shows, a dialog on the hidden desktop
    too."""
    since, idle_since = call.activity(record.work, record.state.started)
    return {
        "project": record.state.project,
        "project_root": record.state.project_root,
        "pid": record.state.maya_pid,
        "url": record.state.url,
        "age": round(now - record.state.started),
        "idle": round(now - idle_since),
        "busy": None if since is None else round(now - since),
        "ttl": record.state.ttl,
        "backend": record.state.backend,
        "dir": str(record.root),
        "windows": process.window_titles(record.state.maya_pid),
    }


def stop(record: Record) -> bool:
    """Kills the Maya of `record` and removes its directory; False when Maya still runs: the
    directory stays, its logs tell why."""
    if not process.kill_maya(record.state.maya_pid, record.state.maya_created):
        return False
    shutil.rmtree(record.root, ignore_errors=True)
    return True
