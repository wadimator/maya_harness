"""A session: the directory, environment and state of one Maya the harness started.

* Every session has its own directory (`registry`): `app/` is `MAYA_APP_DIR` with the
  `userSetup.py` that loads dcc-mcp, `modules/` holds a copy of the dcc-mcp `.mod`, `appdata/`
  is `APPDATA`, `work/` holds what the session writes itself. Two Mayas with one `MAYA_APP_DIR`
  break each other's FBX import: `FBXPushSettings` writes a file there («Read settings
  failed»). A session that outlives its harness is found by its `state.json` (`registry`).
* The environment is the user's minus everything that tells Maya or Python where to find code
  (`MAYA_*`, `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `VIRTUAL_ENV`); `PATH` stays as it is.
  `APPDATA` is the session's own: plugins keep their settings there (studiolibrary does), and a
  session must neither read the user's nor write over them. `LOCALAPPDATA` stays: Autodesk
  sign-in lives there.
* `MAYA_PLUG_IN_PATH` holds the plugin's own Maya plugins: loading them from an untrusted
  directory stops at the modal «Untrusted Plugin» dialog. `DCC_MCP_MAYA_SIDECAR=0` and
  `DCC_MCP_GATEWAY_PORT=0` keep this Maya out of the user's dcc-mcp gateway.
* The Maya is marked by `inmaya.MARKER`, its work directory: the harness runs code only in
  a Maya with the marker, and an artist's Maya has none.
* `pylib/` holds a copy of `inmaya` in its package and is the last on Maya's `PYTHONPATH`,
  after the project's `sys_path`: `userSetup.py`, the runner and the code of a scenario import
  `maya_harness.inmaya`. A copy, not the parent of the installed package: that is the
  `site-packages` of the project's `.venv`, with pytest, mypy and the rest. A Maya started
  before the package was updated keeps its old `inmaya`.
* `userSetup.py` is `inmaya.startup`: the project's Maya plugins come in `inmaya.PLUGINS`, the
  idle minutes in `inmaya.TTL`.
* A Maya left running and forgotten lives on a hidden desktop, where nobody can close it by
  hand: `inmaya.startup` starts a timer that quits Maya after `inmaya.TTL` idle minutes.
  Idle is the age of `work/last_call`, which every call touches (`call`). Qt runs the timer
  inside a modal dialog's loop too: a Maya stuck on a dialog still quits.
* `userSetup.py` turns off the userSetup checksum: otherwise `quit` stops at the modal «Secure
  UserSetup Checksum verification», since `userSetup.py` is new in every session. A
  `userPrefs.mel` written in advance does not do it: Maya's first start in a new settings
  directory ignores it and writes its own.
* Every Maya holds a slot of this machine (`slots`): `start` takes one first, waiting for it
  while all are taken, and hands it to Maya; it comes free when Maya dies.
* A standalone Maya (`backend="mayapy"`) is `mayapy.exe -c STANDALONE`: `inmaya.standalone`
  starts Maya and serves dcc-mcp headless, the same transport, marker and calls as the GUI one.
  It has no `userSetup.py` (mayapy runs the one of `MAYA_APP_DIR` too, and that one loads the
  dcc-mcp plugin of the GUI) and gets `win32` in `pylib/` as well. `TEMP` and `TMP` are in the
  session directory: a crash dump and a `[Recovered]` scene do not land in the user's temp. Its
  output goes to `inmaya.LOG`, `maya_harness/logs/<session>.log` under the temp directory,
  outside the session directory: the log of a Maya that died outlives `close`. The dcc-mcp
  `.mod` is there too: it puts `dcc_mcp_maya` on `PYTHONPATH`. It ends only by
  `TerminateProcess`, its own after the idle timer or the harness's (`inmaya.standalone`).
* As a library: `start` makes the directory and starts Maya, `Session.wait` waits for its
  server. `start` does not wait: a worker of a pool that finds nothing left to run once its Maya
  has started closes it without waiting for the server. `Session.close` kills Maya and removes
  the directory; `Session.release` leaves both, for a Maya that outlives this process
  (`maya-harness start`), and writes `state.json`, by which `status`, `exec` and `stop` find
  it. `command` of `start` is only what the slot shows: written once, while Maya starts.
"""

from __future__ import annotations

import itertools
import os
import shutil
import socket
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import call, inmaya, process, registry, slots, transport

NUMBERS = itertools.count(1)  # of the Mayas `start` starts: each gets a desktop of its own
PROJECT_VARIABLE = "MAYA_HARNESS_PROJECT"
MODULE_VARIABLE = "MAYA_HARNESS_DCC_MCP_MOD"
DEFAULT_MAYA = Path(r"C:\Program Files\Autodesk\Maya2025")
STARTUP_TIMEOUT = 180  # seconds for a Maya to start and connect; a cold start takes 12-15
STARTUP_POLL = 0.25  # seconds between the looks at a starting Maya
BOOTSTRAP_LOG = "dcc_mcp_bootstrap.jsonl"  # in the work directory: what dcc-mcp did while it loaded
DROPPED = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV")

Backend = slots.Backend

# The session's `userSetup.py`: `inmaya.startup`, its traceback in `inmaya.STARTUP` on an error.
USER_SETUP = """import os, traceback
from pathlib import Path

try:
    from maya_harness import inmaya

    inmaya.startup()
except BaseException:
    (Path(os.environ["MAYA_HARNESS_WORK"]) / "startup.txt").write_text(traceback.format_exc(), encoding="utf-8")
    raise
"""

# What a standalone Maya runs (`mayapy -c`): `inmaya.standalone`, its traceback in `inmaya.STARTUP`
# on an error. No double quotes: the code goes on the command line.
STANDALONE = """import os, traceback
from pathlib import Path

try:
    from maya_harness import inmaya

    inmaya.standalone()
except BaseException:
    (Path(os.environ['MAYA_HARNESS_WORK']) / 'startup.txt').write_text(traceback.format_exc(), encoding='utf-8')
    raise
"""


@dataclass(frozen=True)
class SessionParams:
    """What a project puts into its Maya. `sys_path` goes first on Maya's `sys.path`."""

    project: str
    project_root: Path
    sys_path: tuple[Path, ...] = ()
    plugins: tuple[str, ...] = ()
    plug_in_path: tuple[Path, ...] = ()


class StartError(Exception):
    """No Maya to run code in: no maya.exe, no dcc-mcp module, or the Maya did not start."""


@dataclass
class Session:
    """A Maya this process started and its session directory; `start` makes one."""

    root: Path
    maya: process.MayaProcess
    url: str
    params: SessionParams
    ttl: int = 0
    released: bool = False
    backend: Backend = "gui"
    log: Path | None = None  # the output of a standalone Maya; a GUI one has none

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def pid(self) -> int:
        """The pid of the Maya, after `close` too: its server logs are named by it."""
        return self.maya.pid

    def wait(self, timeout: float = STARTUP_TIMEOUT) -> None:
        """Waits for the dcc-mcp server of the Maya and connects to it; StartError when it does not come."""
        try:
            self._wait_for_server(timeout)
            call.connect(self.url, timeout, work=self.work, pid=self.pid, desktop=self.maya.desktop)
        except (transport.TransportError, TimeoutError, OSError) as error:
            titles = self.maya.window_titles() if self.maya.running() else []
            logs = [str(log) for log in transport.server_logs(self.pid)] + ([str(self.log)] if self.log else [])
            raise StartError(
                f"Maya {self.pid} did not start: {error}; its windows {titles}; its logs {logs}"
            ) from error

    def _wait_for_server(self, timeout: float) -> None:
        """Until the server answers; `inmaya.STARTUP` tells how far `userSetup.py` got."""
        deadline = time.monotonic() + timeout
        status = self.work / inmaya.STARTUP
        while time.monotonic() < deadline:
            if status.is_file():
                startup = status.read_text(encoding="utf-8")
                if startup.startswith("Traceback"):
                    raise transport.TransportError(f"dcc-mcp failed to load in Maya:\n{startup}")
            if transport.healthy(self.url):
                return
            if not self.maya.running():
                raise transport.TransportError("Maya exited before its dcc-mcp server started.")
            time.sleep(STARTUP_POLL)
        missing = "userSetup.py did not run" if self.backend == "gui" else "inmaya.standalone did not run"
        startup = status.read_text(encoding="utf-8") if status.is_file() else missing
        bootstrap = self.work / BOOTSTRAP_LOG
        if bootstrap.is_file():
            startup += f"; dcc-mcp bootstrap:\n{bootstrap.read_text(encoding='utf-8')}"
        raise TimeoutError(f"No dcc-mcp server at {self.url} after {timeout:.0f} s; {startup}.")

    def execute(self, code: str, timeout: float) -> transport.Result:
        """Runs `code` in the Maya as a call of `call.Target`: marked, and cut short on a modal dialog."""
        return self._target().execute(code, timeout)

    def _target(self) -> call.Target:
        return call.Target(self.url, self.work, self.pid, self.maya.desktop)

    def close(self) -> None:
        """Kills the Maya and removes the directory; after `release`, does nothing."""
        if self.released:
            return
        self.maya.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def release(self) -> None:
        """Lets the Maya and the directory outlive this process. Writes `state.json` first: by it
        `status`, `exec` and `stop` find the session (`registry`)."""
        state = registry.State(
            self.params.project,
            str(self.params.project_root),
            self.pid,
            self.url,
            time.time(),
            self.ttl,
            self.maya.created,
            self.backend,
        )
        registry.write_state(self.root, state)
        self.maya.release()
        self.released = True

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def maya_exe(environ: Mapping[str, str]) -> Path:
    """`maya.exe` next to `MAYAPY_EXE`, else under `MAYA_LOCATION`, else under the default Maya 2025."""
    if environ.get("MAYAPY_EXE"):
        return Path(environ["MAYAPY_EXE"]).with_name("maya.exe")
    if environ.get("MAYA_LOCATION"):
        return Path(environ["MAYA_LOCATION"]) / "bin" / "maya.exe"
    return DEFAULT_MAYA / "bin" / "maya.exe"


def mayapy_exe(environ: Mapping[str, str]) -> Path:
    """`MAYAPY_EXE`, else `mayapy.exe` under `MAYA_LOCATION`, else under the default Maya 2025."""
    if environ.get("MAYAPY_EXE"):
        return Path(environ["MAYAPY_EXE"])
    if environ.get("MAYA_LOCATION"):
        return Path(environ["MAYA_LOCATION"]) / "bin" / "mayapy.exe"
    return DEFAULT_MAYA / "bin" / "mayapy.exe"


def module_file(environ: Mapping[str, str], home: Path | None = None) -> Path:
    """The dcc-mcp `.mod`: `MAYA_HARNESS_DCC_MCP_MOD`, else the one Maya installs into Documents."""
    if environ.get(MODULE_VARIABLE):
        return Path(environ[MODULE_VARIABLE])
    return (home or Path.home()) / "Documents" / "maya" / "modules" / "dcc_mcp_maya.mod"


@dataclass(frozen=True)
class Module:
    """What the first line of a `.mod` says: `+ MAYAVERSION:2025 PLATFORM:win64 <name> <version> <dir>`,
    and the module-relative paths of the lines after it (`PYTHONPATH+:=python`)."""

    name: str
    version: str
    directory: Path
    paths: tuple[Path, ...]


def read_module(path: Path) -> Module:
    lines = path.read_text(encoding="utf-8").splitlines()
    fields = lines[0].split(None, 5) if lines else []
    if len(fields) < 6 or fields[0] != "+":
        raise ValueError(f"{path}: the first line is not `+ <conditions> <name> <version> <dir>`")
    directory = Path(fields[5])
    paths = tuple(directory / line.split(":=", 1)[1].strip() for line in lines[1:] if ":=" in line)
    return Module(fields[3], fields[4], directory, paths)


def free_port() -> int:
    """A currently free localhost port; dcc-mcp binds it as soon as Maya starts."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def make_session_dir(project: str, temp: Path, backend: Backend = "gui") -> Path:
    sessions = temp / (registry.SESSIONS if backend == "gui" else registry.MAYAPY_SESSIONS)
    sessions.mkdir(parents=True, exist_ok=True)
    registry.remove_stale(temp)
    return Path(tempfile.mkdtemp(prefix=f"{registry.PREFIX}{project}_{os.getpid()}_", dir=sessions))


def log_file(root: Path) -> Path:
    """The log of the standalone Maya of the session in `root`: next to the directories of the sessions."""
    return root.parent.parent / "logs" / f"{root.name}.log"


def environment(
    base: Mapping[str, str], root: Path, params: SessionParams, port: int, ttl: int = 0, backend: Backend = "gui"
) -> dict[str, str]:
    """The environment of the session's Maya: see the module docstring. `ttl` is in minutes, 0 for none."""
    env = {
        name: value
        for name, value in base.items()
        if not name.upper().startswith("MAYA_") and name.upper() not in DROPPED
    }
    work = root / "work"
    env.update(
        APPDATA=str(root / "appdata"),
        MAYA_APP_DIR=str(root / "app"),
        MAYA_MODULE_PATH=str(root / "modules"),
        MAYA_NO_HOME="1",
        MAYA_DISABLE_ADP="1",
        MAYA_DISABLE_CIP="1",
        MAYA_DISABLE_CLIC_IPM="1",
        DCC_MCP_MAYA_SIDECAR="0",
        DCC_MCP_GATEWAY_PORT="0",
        DCC_MCP_MAYA_PORT=str(port),
        DCC_MCP_MAYA_BOOTSTRAP_LOG=str(work / BOOTSTRAP_LOG),
        PYTHONUTF8="1",
        **{
            inmaya.MARKER: str(work),
            inmaya.PLUGINS: os.pathsep.join(params.plugins),
            inmaya.TTL: str(ttl),
            PROJECT_VARIABLE: params.project,
        },
    )
    env["PYTHONPATH"] = os.pathsep.join(str(path) for path in (*params.sys_path, root / "pylib"))
    if params.plug_in_path:
        env["MAYA_PLUG_IN_PATH"] = os.pathsep.join(str(path) for path in params.plug_in_path)
    if backend == "mayapy":
        env.update(TEMP=str(root / "temp"), TMP=str(root / "temp"), **{inmaya.LOG: str(log_file(root))})
    return env


def prepare(
    root: Path,
    params: SessionParams,
    module: Path,
    base: Mapping[str, str],
    port: int,
    ttl: int = 0,
    backend: Backend = "gui",
) -> dict[str, str]:
    """Fills `root` with the session's settings; returns the environment its Maya starts with."""
    if backend == "gui":
        scripts = root / "app" / "2025" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "userSetup.py").write_text(USER_SETUP, encoding="utf-8")
    else:
        (root / "app").mkdir(parents=True)
        (root / "temp").mkdir()
        log_file(root).parent.mkdir(parents=True, exist_ok=True)
    modules = root / "modules"
    modules.mkdir()
    shutil.copy(module, modules / module.name)  # its paths are absolute
    (root / "work").mkdir()
    (root / "appdata").mkdir()
    package = Path(__file__).resolve().parent
    copy = root / "pylib" / package.name
    copy.mkdir(parents=True)
    names = ("__init__.py", "inmaya.py") + (("win32.py",) if backend == "mayapy" else ())
    for name in names:  # all that Maya imports of the package
        shutil.copy(package / name, copy / name)
    return environment(base, root, params, port, ttl, backend)


def start(
    params: SessionParams,
    *,
    visible: bool = False,
    env: Mapping[str, str] | None = None,
    ttl: int = 0,
    command: Literal["start", "run"] = "run",
    temp: Path | None = None,
    slot_wait: float | None = None,
    slot_unneeded: Callable[[], bool] | None = None,
    backend: Backend = "gui",
) -> Session:
    """Takes a slot of this machine (`slots`), then starts a Maya of `params` in a new session
    directory under `temp` (the system temp by default); does not wait for its server,
    `Session.wait` does.

    `env` is the environment to start from, `os.environ` by default: `maya.exe` and the dcc-mcp
    `.mod` are found by it, and the Maya's environment is made of it (see the module docstring).
    `command` is what the slot shows its Maya started for: `start` for one `release` will leave
    running. `ttl` is in idle minutes, 0 for none. `slot_wait` is how many seconds to wait for a free slot, None for no
    limit; StartError when none came free. `slot_unneeded`, asked while it waits, ends the wait
    with StartError once it is True. `backend` is the GUI Maya or the standalone one (see the
    module docstring); it takes a slot of its own range (`slots`)."""
    base = os.environ if env is None else env
    exe = maya_exe(base) if backend == "gui" else mayapy_exe(base)
    if not exe.is_file():
        raise StartError(f"no {'Maya' if backend == 'gui' else 'mayapy'} at {exe}; set MAYAPY_EXE or MAYA_LOCATION")
    module = module_file(base)
    if not module.is_file():
        raise StartError(f"no dcc-mcp-maya module at {module}; set {MODULE_VARIABLE} to its .mod file")
    try:
        slot = slots.take(slot_wait, unneeded=slot_unneeded, backend=backend)
    except slots.NoSlot as error:
        raise StartError(str(error)) from error
    try:
        root = make_session_dir(params.project, temp or Path(tempfile.gettempdir()), backend)
    except BaseException:
        slot.release()
        raise
    try:
        port = free_port()
        argv = [str(exe), "-hideConsole"] if backend == "gui" else [str(exe), "-c", STANDALONE]
        environ = prepare(root, params, module, base, port, ttl, backend)
        maya = process.MayaProcess(argv, environ, visible, next(NUMBERS))
    except BaseException:  # Ctrl+C too: remove_stale keeps a directory without state.json for a day
        shutil.rmtree(root, ignore_errors=True)
        slot.release()
        raise
    log = log_file(root) if backend == "mayapy" else None
    started = Session(root, maya, f"http://127.0.0.1:{port}/mcp", params, ttl, backend=backend, log=log)
    try:
        slot.give(maya.handle)  # here: on an error, the except below kills Maya
        holder = slots.Holder(
            slot.number, maya.pid, maya.created, params.project, command, started.url, str(started.work), time.time()
        )
        slot.describe(holder)
        for log in transport.server_logs(maya.pid):  # Windows reuses pids: a stale log holds a stale address
            log.unlink(missing_ok=True)
    except BaseException:
        started.close()
        slot.release()
        raise
    return started
