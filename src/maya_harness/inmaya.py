"""The library for the code of a scenario, inside a Maya of maya_harness.

A session copies this package into its own `pylib/` and puts that on Maya's `PYTHONPATH`: not
the parent of the installed package, which is the `site-packages` of the project's `.venv`.

* `Check` holds the expectations of a run: each failure is `<name>: <message>`, and `run` takes
  the name up to the first `:` for a control's verdict.
* `run_sections` runs a scenario's sections: a control runs its own section alone.
* `no_prompts` keeps a missing reference file from opening a dialog, which hangs a hidden Maya.
* `work_dir` is the session's work directory; outside a Maya of maya_harness it raises: a
  scenario starts with a new scene and would discard an artist's open scene.

The runner calls the rest; a scenario does not:

* `startup` is the session's `userSetup.py`: it reads `PLUGINS` and `TTL` from the environment.
* `standalone` is all a standalone Maya (`mayapy.exe -c`) runs: Maya, the project's plugins and
  dcc-mcp headless on the main thread, until the idle timer stops it.
* `reload` drops packages from `sys.modules`, so the next import reads them from disk.
* `run_scenario` imports a scenario fresh and runs it.

The names of the files in the work directory and of the variables are here: the code in Maya
and the runner both use them, and Maya gets only this module of the package; a standalone Maya
gets `win32` too.

`maya.cmds` and `PySide6` are imported inside the functions that need them: the package's tests
run without Maya.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

MARKER = "MAYA_HARNESS_WORK"  # the work directory of the session; an artist's Maya has none
PLUGINS = "MAYA_HARNESS_PLUGINS"  # the project's Maya plugins, `os.pathsep` between them
TTL = "MAYA_HARNESS_TTL"  # idle minutes before Maya quits; 0 for never
LAST_CALL = "last_call"  # in the work directory: its mtime is the end of the last call
LOG = "MAYA_HARNESS_LOG"  # the file a standalone Maya writes its output to, outside the session directory
IDLE_EVERY = 60.0  # seconds between the looks of the idle timer of a standalone Maya
STARTUP = "startup.txt"  # in the work directory: how far `startup` got, or its traceback
SCENARIO_PREFIX = "check_"  # a scenario's module name; the modules with it are dropped before each run


def work_dir() -> Path:
    """The work directory of this Maya's session."""
    work = os.environ.get(MARKER)
    if not work:
        raise RuntimeError(f"No {MARKER}: a scenario starts with a new scene, run it with maya-harness.")
    return Path(work)


class Check:
    """The expectations of a run: each failure is `<name>: <message>`, and the runner takes the name up to
    the first `:` for a control's verdict. The actual value of an expectation goes to the report."""

    def __init__(self, control: str = "") -> None:
        self.control = control
        self.failures: list[str] = []
        self.report: dict[str, object] = {"control": control, "failures": self.failures}

    def expect(self, name: str, actual: object, expected: object) -> None:
        self.report[name] = actual
        if actual != expected:
            self.failures.append(f"{name}: {actual!r} != {expected!r}")

    def fail(self, name: str, message: str) -> None:
        self.failures.append(f"{name}: {message}")


Section = Callable[[Check], None]


def run_sections(
    sections: dict[str, Section], controls: dict[str, str], control: str = "", section: str = ""
) -> dict[str, object]:
    """The report of the scenario's sections, in their order: a control runs its own section alone, else
    the chosen one or all of them.

    Each section prepares its own scene, so any one runs alone. A section that raises fails as
    `<section>.raised`, its traceback in the report, and the next sections go on."""
    if control and control not in controls:
        raise ValueError(f"No control {control!r}: {', '.join(controls)}")
    chosen = controls[control] if control else section
    if chosen and chosen not in sections:
        raise ValueError(f"No section {chosen!r}: {', '.join(sections)}")
    check = Check(control)
    seconds: dict[str, float] = {}
    check.report["sections"] = seconds
    for name, body in sections.items():
        if chosen and name != chosen:
            continue
        start = time.monotonic()
        try:
            body(check)
        except Exception as error:
            check.fail(f"{name}.raised", f"{type(error).__name__}: {error}")
            check.report[f"{name}.traceback"] = traceback.format_exc()
        seconds[name] = round(time.monotonic() - start, 1)
    return check.report


@contextmanager
def no_prompts() -> Iterator[None]:
    """A missing reference file must not open a dialog: on the hidden desktop it hangs the run."""
    import maya.cmds as cmds  # type: ignore[import-not-found]

    prompt = cmds.file(query=True, prompt=True)
    cmds.file(prompt=False)
    try:
        yield
    finally:
        cmds.file(prompt=prompt)


def startup() -> None:
    """The session's `userSetup.py`: turns off its checksum, starts the idle timer and loads the
    project's Maya plugins, then dcc-mcp. `STARTUP` tells how far it got; an error is left to
    the caller, which writes its traceback there."""
    import maya.cmds as cmds

    work = work_dir()
    status = work / STARTUP
    status.write_text("userSetup.py loaded", encoding="utf-8")
    cmds.optionVar(intValue=("SafeModeUserSetupHashOption", 0))
    last_call = work / LAST_CALL
    last_call.touch()
    ttl = int(os.environ.get(TTL) or 0)
    if ttl > 0:
        cmds.evalDeferred(lambda: _start_idle_timer(last_call, ttl))
    plugins = [plugin for plugin in os.environ.get(PLUGINS, "").split(os.pathsep) if plugin]
    for plugin in (*plugins, "dcc_mcp_maya_plugin"):
        cmds.loadPlugin(plugin, quiet=True)
    status.write_text("dcc_mcp_maya_plugin loaded", encoding="utf-8")


def _start_idle_timer(last_call: Path, ttl: int) -> None:
    """Quits Maya once `last_call` is older than `ttl` minutes; looks once a minute."""
    import maya.cmds as cmds
    from PySide6.QtCore import QTimer  # type: ignore[import-not-found]

    import __main__

    def quit_when_idle() -> None:
        try:
            idle = time.time() - last_call.stat().st_mtime
        except OSError:
            return
        if idle > ttl * 60:
            cmds.quit(force=True)

    timer = QTimer()
    timer.timeout.connect(quit_when_idle)
    timer.start(60 * 1000)
    __main__._maya_harness_idle_timer = timer  # a timer nobody holds is collected and stops


def standalone() -> None:
    """All a standalone Maya runs; does not return. `STARTUP` tells how far it got; an error is
    left to the caller, which writes its traceback there.

    * The output of Python, Maya, MEL and the plugins goes to the file `LOG`, before Maya starts.
    * Maya as the GUI one has it: the parallel evaluation and an infinite undo queue (a standalone
      Maya starts with `off` and 10 steps). A shading node made and deleted loads the shading
      library, which registers `nodeGraphEditorInfo`: without it, how a scene saves depends on
      whether the process made a shader before. `currentTimeUnitToDisplayFPSString.mel` is
      sourced: Maya calls its procedure on every change of `currentUnit -time`, a scene opened
      too, and only the GUI sources it on its start.
    * The project's Maya plugins; dcc-mcp is not a plugin here but `serve_headless`, on the main
      thread, until `stop_event`.
    * The idle timer is a thread (no Qt loop here): it sets `stop_event` once `LAST_CALL` is older
      than `TTL` minutes. dcc-mcp looks at the event between calls, so a running call ends first;
      the caller touches `LAST_CALL` while it waits (`call`). Not `cmds.quit` from the thread:
      `cmds` belongs to the main thread.
    * The end is `TerminateProcess`: `os._exit` crashes Maya as it unloads its libraries (a dump
      and a `[Recovered]` scene in `TEMP`, a crash report window), `sys.exit` and `uninitialize`
      are slow.
    """
    _redirect_output(Path(os.environ[LOG]))
    import maya.standalone  # type: ignore[import-not-found]

    maya.standalone.initialize(name="python")
    import maya.cmds as cmds
    import maya.mel as mel  # type: ignore[import-not-found]

    work = work_dir()
    status = work / STARTUP
    status.write_text("maya.standalone initialized", encoding="utf-8")
    cmds.evaluationManager(mode="parallel")
    cmds.undoInfo(state=True, infinity=True)
    cmds.delete(cmds.shadingNode("lambert", asShader=True))
    mel.eval('source "currentTimeUnitToDisplayFPSString.mel"')
    last_call = work / LAST_CALL
    last_call.touch()
    for plugin in (plugin for plugin in os.environ.get(PLUGINS, "").split(os.pathsep) if plugin):
        cmds.loadPlugin(plugin, quiet=True)
    status.write_text("plugins loaded", encoding="utf-8")
    stop_event = threading.Event()
    ttl = int(os.environ.get(TTL) or 0)
    if ttl > 0:
        threading.Thread(target=_stop_when_idle, args=(last_call, ttl, stop_event), daemon=True).start()
    from dcc_mcp_maya.headless import serve_headless  # type: ignore[import-not-found]

    serve_headless(port=int(os.environ["DCC_MCP_MAYA_PORT"]), gateway_port=0, stop_event=stop_event)
    _terminate()


def _redirect_output(log: Path) -> None:
    """Points the descriptors 1 and 2, the standard handles of the process and `sys.stdout` and
    `sys.stderr` at `log`: Maya and its plugins write to the handles, Python to the streams."""
    import msvcrt

    from . import win32

    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    for number, handle in ((1, win32.STD_OUTPUT_HANDLE), (2, win32.STD_ERROR_HANDLE)):
        os.dup2(descriptor, number)
        # The CRT's dup2 sets the standard handle too, but only in a console application.
        win32.kernel32.SetStdHandle(handle, msvcrt.get_osfhandle(number))
    os.close(descriptor)
    sys.stdout = open(1, "w", encoding="utf-8", buffering=1, closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", buffering=1, closefd=False)


def _stop_when_idle(last_call: Path, ttl: int, stop_event: threading.Event, every: float = IDLE_EVERY) -> None:
    """Sets `stop_event` once `last_call` is older than `ttl` minutes; looks every `every` seconds."""
    while not stop_event.wait(every):
        try:
            idle = time.time() - last_call.stat().st_mtime
        except OSError:
            continue
        if idle > ttl * 60:
            stop_event.set()


def _terminate() -> None:
    from . import win32

    win32.kernel32.TerminateProcess(win32.kernel32.GetCurrentProcess(), 0)


def reload(packages: Iterable[str], prefix: str = "") -> None:
    """Drops from `sys.modules` the modules of `packages` and those whose name starts with
    `prefix`: the next import reads them from disk."""
    tops = set(packages)
    for name in tuple(sys.modules):
        if name.split(".")[0] in tops or (prefix and name.startswith(prefix)):
            del sys.modules[name]


def run_scenario(directory: str, module: str, params: dict[str, str], packages: Iterable[str]) -> str:
    """The report of the scenario `module` from `directory`, as JSON: the scenarios and
    `packages` are dropped first, so the code on disk is what runs."""
    while directory in sys.path:
        sys.path.remove(directory)
    sys.path.insert(0, directory)
    reload(packages, SCENARIO_PREFIX)
    scenario = importlib.import_module(module)
    return json.dumps(scenario.run(**params), ensure_ascii=False, default=str)
