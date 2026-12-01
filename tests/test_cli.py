import json
import os
import time
from pathlib import Path

import pytest

from maya_harness import call, cli, registry, session, transport
from maya_harness.registry import Record, State


def make(root: str, started: float, project: str = "ue_exporter") -> Record:
    state = State(project, str(Path(root)), 2, f"http://127.0.0.1:{int(started)}/mcp", started, 0, 1)
    return Record(Path("C:/temp") / f"maya_harness_{started}", state)


def test_exec_parses_code_url_and_flags() -> None:
    args = cli.parser().parse_args(["exec", "http://127.0.0.1:5/mcp", "-c", "1", "--reload", "--json"])
    assert (args.url, args.code, args.file, args.reload, args.json) == ("http://127.0.0.1:5/mcp", "1", None, True, True)


def test_exec_needs_exactly_one_of_code_and_file() -> None:
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["exec"])
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["exec", "-c", "1", "-f", "x.py"])


def test_stop_takes_one_target() -> None:
    assert cli.parser().parse_args(["stop", "--all-mine"]).all_mine
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["stop", "--project", "--all-mine"])


def test_start_defaults() -> None:
    args = cli.parser().parse_args(["start"])
    assert (args.visible, args.ttl) == (False, cli.DEFAULT_TTL)


def test_exec_picks_the_latest_session_of_its_own_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two live sessions with one project name: the clone and its worktree."""
    clone, worktree = tmp_path / "UE_exporter", tmp_path / "wt" / "UE_exporter"
    for root in (clone, worktree):
        root.mkdir(parents=True)
        (root / "pyproject.toml").write_text('[project]\nname = "ue_exporter"\n', encoding="utf-8")
    older, own, newer_other = make(str(clone), 1), make(str(clone), 2), make(str(worktree), 3)
    monkeypatch.setattr(registry, "running", lambda temp: [older, own, newer_other])
    monkeypatch.chdir(clone)
    assert cli.select(None) == (own.state.url, own)
    monkeypatch.chdir(worktree)
    assert cli.select(None) == (newer_other.state.url, newer_other)


def test_exec_without_a_session_of_its_root_runs_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(registry, "running", lambda temp: [make(str(tmp_path / "other"), 1)])
    monkeypatch.chdir(tmp_path)
    with pytest.raises(cli.NotRun, match="no running Maya"):
        cli.select(None)


def test_exec_at_a_url_takes_its_session_when_there_is_one(monkeypatch: pytest.MonkeyPatch) -> None:
    known = make("C:/p", 7)
    monkeypatch.setattr(registry, "running", lambda temp: [known])
    assert cli.select(known.state.url) == (known.state.url, known)
    assert cli.select("http://127.0.0.1:9/mcp") == ("http://127.0.0.1:9/mcp", None)


def test_reload_code_calls_inmaya_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    from maya_harness import inmaya

    called: list[object] = []
    monkeypatch.setattr(inmaya, "reload", lambda *args: called.append(args))
    exec(cli.reload_code(["plugin", "rig"]), {})
    assert called == [(("plugin", "rig"),)]


def test_missing_maya_exits_with_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MAYAPY_EXE", str(tmp_path / "nowhere" / "mayapy.exe"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["start"]) == cli.NOT_RUN
    assert "no Maya at" in capsys.readouterr().err


def test_exec_touches_last_call_after_a_failed_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The idle timer is silent during a call: a call longer than the TTL must not count as idle."""
    import os

    from maya_harness import transport

    work = tmp_path / "work"
    work.mkdir()
    last_call = work / "last_call"

    def execute(url: str, code: str, timeout: float, watch: object = None) -> transport.Result:
        last_call.touch()
        os.utime(last_call, (0, 0))  # the call took longer than any TTL
        raise ConnectionResetError("the call was cut")

    monkeypatch.setattr(cli, "select", lambda url: ("http://127.0.0.1:1/mcp", None))
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, work))
    monkeypatch.setattr(transport, "execute", execute)
    assert cli.main(["exec", "-c", "1"]) == cli.FAILED  # the code reached Maya
    assert last_call.stat().st_mtime > 1_000_000_000


def test_exec_whose_maya_refuses_the_connection_runs_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Maya died after connect: the request never reached it, so exit 2 is safe to retry."""
    import urllib.error
    import urllib.request

    from maya_harness import transport

    def refused(request: urllib.request.Request, timeout: float, watch: object = None) -> str:
        raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    monkeypatch.setattr(cli, "select", lambda url: ("http://127.0.0.1:1/mcp", None))
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path))
    monkeypatch.setattr(transport, "read_in_background", refused)
    assert cli.main(["exec", "-c", "1"]) == cli.NOT_RUN


def test_exec_with_an_unreadable_reply_exits_1_and_at_connect_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The code went out with the call: 1; only the handshake went out with connect: 2."""
    from maya_harness import transport

    monkeypatch.setattr(cli, "select", lambda url: ("http://127.0.0.1:1/mcp", None))
    monkeypatch.setattr(transport, "read_in_background", lambda request, timeout, watch=None: "<html></html>")
    assert cli.main(["exec", "-c", "1"]) == cli.NOT_RUN
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path))
    assert cli.main(["exec", "-c", "1"]) == cli.FAILED


def test_stop_kills_at_once_and_keeps_the_directory_of_a_maya_still_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No call goes to Maya: a busy one would take it only after its current call."""
    from maya_harness import process

    def target(pid: int) -> Record:
        root = tmp_path / f"maya_harness_{pid}"
        root.mkdir()
        return Record(root, State("p", "C:/p", pid, f"http://127.0.0.1:{pid}/mcp", time.time(), 0, pid))

    def no_call(*args: object) -> None:
        raise AssertionError("stop called Maya")

    stuck, killed = target(10), target(20)
    monkeypatch.setattr(registry, "running", lambda temp: [stuck, killed])
    monkeypatch.setattr(call, "connect", no_call)
    monkeypatch.setattr(transport, "execute", no_call)
    monkeypatch.setattr(process, "window_titles", lambda pid: ["Maya-2025"])
    monkeypatch.setattr(process, "kill_maya", lambda pid, created: pid == killed.state.maya_pid)
    assert cli.main(["stop", "--all-mine"]) == cli.FAILED
    assert stuck.root.is_dir()
    assert not killed.root.exists()
    out = capsys.readouterr().out
    assert "Maya 10 http://127.0.0.1:10/mcp p: idle 0 min, windows [Maya-2025]" in out
    assert "Maya 10: still running" in out
    assert "Maya 20: killed" in out


def test_environment_passes_the_ttl() -> None:
    env = session.environment({}, Path("C:/s"), session.SessionParams("p", Path("C:/p")), 1, ttl=5)
    assert env["MAYA_HARNESS_TTL"] == "5"


def test_exec_reload_is_a_call_of_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The code goes to Maya as it is: `from __future__` must stay its first statement."""
    from maya_harness import config, transport

    sent: list[str] = []

    def execute(url: str, code: str, timeout: float, watch: object = None) -> transport.Result:
        sent.append(code)
        return transport.Result(True)

    code = "from __future__ import annotations\n1"
    monkeypatch.setattr(cli, "select", lambda url: ("http://127.0.0.1:1/mcp", None))
    monkeypatch.setattr(config, "load", lambda start: config.Config("p", tmp_path, reload=("pkg",)))
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path))
    monkeypatch.setattr(transport, "execute", execute)
    assert cli.main(["exec", "--reload", "-c", code]) == cli.OK
    assert sent == [cli.reload_code(("pkg",)), code]


@pytest.mark.parametrize(
    ("result", "printed"),
    [
        (
            transport.Result(False, "RuntimeError", stderr="NameError: name 'x' is not defined\n"),
            "NameError: name 'x' is not defined\n",
        ),
        (
            transport.Result(False, "Blocked cmds.file(new=True)", stderr="mine\n"),
            "mine\nBlocked cmds.file(new=True)\n",
        ),
        (transport.Result(False, "no tool"), "no tool\n"),
    ],
)
def test_exec_prints_the_error_only_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    result: transport.Result,
    printed: str,
) -> None:
    """dcc-mcp names every failure of code `RuntimeError`; its real type ends the traceback."""
    monkeypatch.setattr(cli, "select", lambda url: ("http://127.0.0.1:1/mcp", None))
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path))
    monkeypatch.setattr(transport, "execute", lambda url, code, timeout, watch=None: result)
    assert cli.main(["exec", "-c", "x"]) == cli.FAILED
    assert capsys.readouterr().err == printed


def test_status_shows_the_slots_in_text_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from maya_harness import slots

    monkeypatch.setattr(registry, "running", lambda temp: [])
    held = slots.take(0)
    try:
        assert cli.main(["status"]) == cli.OK
        out = capsys.readouterr().out
        assert "Maya slots: 1 of 6 taken\n  slot 1: a Maya starting\n" in out
        assert cli.main(["status", "--json"]) == cli.OK
        assert json.loads(capsys.readouterr().out) == []
    finally:
        held.release()


def test_status_counts_the_extra_slots_of_mayapy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """6/9: a standalone Maya in an extra slot is one of 9, not «7 of 6»."""
    from maya_harness import slots

    monkeypatch.setenv(slots.VARIABLE, "6")
    monkeypatch.setenv(slots.MAYAPY_VARIABLE, "9")
    monkeypatch.setattr(registry, "running", lambda temp: [])
    held = slots.take(0, backend="mayapy")
    try:
        assert cli.main(["status"]) == cli.OK
        assert "Maya slots: 1 of 9 taken\n  slot 7: a Maya starting\n" in capsys.readouterr().out
    finally:
        held.release()


@pytest.mark.parametrize("value", ["-5", "nan"])
@pytest.mark.parametrize("command", [["start"], ["run", "check_fps"]])
def test_a_slot_wait_below_0_is_refused(capsys: pytest.CaptureFixture[str], command: list[str], value: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.parser().parse_args([*command, f"--slot-wait={value}"])
    assert stopped.value.code == cli.NOT_RUN
    assert "takes 0 or more seconds" in capsys.readouterr().err
    assert cli.parser().parse_args([*command, "--slot-wait", "0"]).slot_wait == 0


@pytest.mark.parametrize("value", ["0", "-5", "nan", "86401", "inf"])
def test_exec_refuses_a_timeout_a_socket_cannot_take(capsys: pytest.CaptureFixture[str], value: str) -> None:
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["exec", "-c", "1", "--timeout", value])
    assert "takes more than 0 and at most 86400 seconds" in capsys.readouterr().err
    assert cli.parser().parse_args(["exec", "-c", "1", "--timeout", "86400"]).timeout == 86400


DIALOG = "Untrusted Plugin Loading - Security Warning"


def on_a_dialog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A session whose Maya shows the dialog; `select` finds it, so exec watches it."""
    from maya_harness import process

    target = Record(tmp_path, State("p", str(tmp_path), 10, "http://127.0.0.1:1/mcp", time.time(), 0, 1))
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(cli, "select", lambda url: (target.state.url, target))
    monkeypatch.setattr(process, "modal_dialog", lambda pid, desktop=None: [DIALOG])


def test_exec_on_a_modal_dialog_exits_1_with_its_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The code went to Maya: it runs on once the dialog is answered."""

    def execute(url: str, code: str, timeout: float, watch: transport.Watch | None = None) -> transport.Result:
        assert watch is not None and call.activity(tmp_path / "work", 0)[0] is not None  # status: busy
        watch()
        return transport.Result(True)

    on_a_dialog(monkeypatch, tmp_path)
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path / "work"))
    monkeypatch.setattr(transport, "execute", execute)
    assert cli.main(["exec", "-c", "1"]) == cli.FAILED
    err = capsys.readouterr().err
    assert DIALOG in err and "maya-harness stop http://127.0.0.1:1/mcp" in err
    assert call.activity(tmp_path / "work", 0)[0] is None


def test_exec_into_a_maya_already_on_a_dialog_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The marker of connect waits on Maya's main thread too: only the watch ends that wait."""

    def connect(url: str, timeout: float, *, watch: transport.Watch | None = None, **_: object) -> call.Target:
        assert watch is not None
        watch()
        return call.Target(url, tmp_path / "work")

    on_a_dialog(monkeypatch, tmp_path)
    monkeypatch.setattr(call, "connect", connect)
    assert cli.main(["exec", "-c", "1"]) == cli.NOT_RUN
    assert DIALOG in capsys.readouterr().err


def test_status_tells_a_running_call_from_idleness_and_shows_the_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A call that hangs for minutes is not idleness: `last_call` is touched only around it."""
    from maya_harness import process

    item = Record(tmp_path, State("p", str(tmp_path), 10, "http://127.0.0.1:1/mcp", time.time() - 600, 0, 1))
    item.work.mkdir()
    monkeypatch.setattr(registry, "running", lambda temp: [item])
    monkeypatch.setattr(process, "window_titles", lambda pid: [DIALOG, "untitled - Autodesk MAYA"])
    assert cli.main(["status"]) == cli.OK
    assert f"idle 10 min, windows [{DIALOG}, untitled - Autodesk MAYA]" in capsys.readouterr().out
    (item.work / "in_call").write_text(json.dumps({"pid": os.getpid(), "since": time.time() - 540}), encoding="utf-8")
    assert cli.main(["status"]) == cli.OK
    assert "busy 9 min, windows [" in capsys.readouterr().out
    assert cli.main(["status", "--json"]) == cli.OK
    row = json.loads(capsys.readouterr().out)[0]
    assert 539 <= row["busy"] <= 541 and row["windows"] == [DIALOG, "untitled - Autodesk MAYA"]


def test_exec_waits_its_timeout_and_shows_signs_of_life(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """stderr even with --json: stdout stays one JSON line."""
    from maya_harness import process

    now = [0.0]
    timeouts: list[float] = []

    def connect(url: str, timeout: float, **_: object) -> call.Target:
        timeouts.append(timeout)
        return call.Target(url, tmp_path / "work")

    def execute(url: str, code: str, timeout: float, watch: transport.Watch | None = None) -> transport.Result:
        timeouts.append(timeout)
        assert watch is not None
        watch()
        now[0] += cli.HEARTBEAT
        watch()
        return transport.Result(True, output="2")

    target = Record(tmp_path, State("p", str(tmp_path), 10, "http://127.0.0.1:1/mcp", time.time(), 0, 1))
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(cli, "select", lambda url: (target.state.url, target))
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(process, "modal_dialog", lambda pid, desktop=None: [])
    monkeypatch.setattr(process, "window_titles", lambda pid: ["untitled - Autodesk MAYA"])
    monkeypatch.setattr(call, "connect", connect)
    monkeypatch.setattr(transport, "execute", execute)
    assert cli.main(["exec", "-c", "1+1", "--timeout", "5", "--json"]) == cli.OK
    assert timeouts == [5, 5]
    out, err = capsys.readouterr()
    assert json.loads(out)["output"] == "2"
    assert err == f"waiting for Maya 10: {cli.HEARTBEAT} s, windows [untitled - Autodesk MAYA]\n"


def test_run_and_start_take_a_backend() -> None:
    assert cli.parser().parse_args(["start", "--backend", "mayapy"]).backend == "mayapy"
    assert cli.parser().parse_args(["run", "all", "--backend", "gui"]).backend == "gui"
    assert cli.parser().parse_args(["start"]).backend is None
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["start", "--backend", "py"])


class Started:
    """What `session.start` was asked for, and a session that starts and is released at once."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(self, params: session.SessionParams, **options: object) -> "Started":
        self.calls.append({"root": params.project_root, **options})
        self.pid, self.url = 4242, "http://127.0.0.1:5/mcp"
        return self

    def __enter__(self) -> "Started":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def wait(self) -> None:
        pass

    def release(self) -> None:
        pass


def project_root(path: Path, backend: str = "") -> Path:
    """A project named `plugin`; with `backend`, it has scenarios of that backend."""
    path.mkdir(parents=True)
    text = '[project]\nname = "plugin"\n'
    if backend:
        text += f'[tool.maya_harness.scenarios]\ndir = "c"\nruns = "c/r.toml"\nbackend = "{backend}"\n'
    (path / "pyproject.toml").write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("backend", "argv", "chosen"),
    [
        ("", ["start"], "gui"),
        ("mayapy", ["start"], "mayapy"),
        ("mayapy", ["start", "--backend", "gui"], "gui"),
        ("", ["start", "--backend", "mayapy"], "mayapy"),
        ("mayapy", ["start", "--visible"], "gui"),
    ],
)
def test_start_takes_the_backend_of_the_flag_then_of_the_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    backend: str,
    argv: list[str],
    chosen: str,
) -> None:
    started = Started()
    monkeypatch.setattr(session, "start", started)
    monkeypatch.chdir(project_root(tmp_path / "plugin", backend))
    assert cli.main(argv) == cli.OK
    assert started.calls[0]["backend"] == chosen
    kind = " (mayapy)" if chosen == "mayapy" else ""
    assert capsys.readouterr().out == f"Maya 4242{kind} of plugin is running at http://127.0.0.1:5/mcp\n"


def test_a_visible_standalone_maya_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session, "start", lambda *_, **__: pytest.fail("Maya started"))
    monkeypatch.chdir(project_root(tmp_path / "plugin"))
    assert cli.main(["start", "--backend", "mayapy", "--visible"]) == cli.NOT_RUN
    assert "a standalone Maya has no windows" in capsys.readouterr().err


def test_a_project_without_scenarios_starts_runs_code_in_and_stops_its_own_standalone_maya(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A clone and its worktree, one project name: each finds its own session, by its root."""
    from maya_harness import process

    clone, worktree = project_root(tmp_path / "plugin"), project_root(tmp_path / "wt" / "plugin")
    started = Started()
    monkeypatch.setattr(session, "start", started)
    sessions = []
    for number, root in enumerate((clone, worktree), 1):
        monkeypatch.chdir(root)
        assert cli.main(["start", "--backend", "mayapy"]) == cli.OK
        assert started.calls[-1]["root"] == root.resolve()
        state = State("plugin", str(root.resolve()), number, f"http://127.0.0.1:{number}/mcp", number, 60, 1, "mayapy")
        sessions.append(Record(tmp_path / f"s{number}", state))
        sessions[-1].work.mkdir(parents=True)
    (clone / "probe.py").write_text("1", encoding="utf-8")
    called: list[str] = []

    def execute(url: str, code: str, timeout: float, watch: object = None) -> transport.Result:
        called.append(url)
        return transport.Result(True, output="1")

    monkeypatch.setattr(registry, "running", lambda temp: sessions)
    monkeypatch.setattr(call, "connect", lambda url, timeout, **_: call.Target(url, tmp_path / "s1" / "work"))
    monkeypatch.setattr(transport, "execute", execute)
    monkeypatch.setattr(process, "window_titles", lambda pid: [])
    monkeypatch.setattr(process, "kill_maya", lambda pid, created: True)
    monkeypatch.chdir(clone)
    assert cli.main(["exec", "-f", "probe.py", "--json"]) == cli.OK
    assert called == ["http://127.0.0.1:1/mcp"]
    capsys.readouterr()
    assert cli.main(["stop"]) == cli.OK
    assert "Maya 1: killed" in capsys.readouterr().out
    assert not sessions[0].root.exists() and sessions[1].root.is_dir()


def test_status_shows_the_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from maya_harness import process

    item = Record(tmp_path, State("p", str(tmp_path), 10, "http://127.0.0.1:1/mcp", time.time(), 0, 1, "mayapy"))
    monkeypatch.setattr(registry, "running", lambda temp: [item])
    monkeypatch.setattr(process, "window_titles", lambda pid: [])
    assert cli.main(["status"]) == cli.OK
    assert "p                    mayapy pid 10" in capsys.readouterr().out
    assert cli.main(["status", "--json"]) == cli.OK
    assert json.loads(capsys.readouterr().out)[0]["backend"] == "mayapy"


@pytest.mark.parametrize(("backend", "gain"), [("gui", "~1.8 GB each"), ("mayapy", "take less memory")])
def test_more_jobs_warn_and_tell_the_run_from_the_slots(backend: str, gain: str) -> None:
    from maya_harness import slots

    text = cli.jobs_warning(9, backend)  # type: ignore[arg-type]
    assert gain in text and slots.MAYAPY_VARIABLE in text and "of this run at once" in text
    assert ("1.8 GB" in text) == (backend == "gui")


@pytest.mark.parametrize(
    ("setting", "argv", "chosen"),
    [("", [], "gui"), ('backend = "mayapy"\n', [], "mayapy"), ('backend = "mayapy"\n', ["--backend", "gui"], "gui")],
)
def test_run_takes_the_backend_of_the_flag_then_of_the_project(
    monkeypatch: pytest.MonkeyPatch, project: Path, setting: str, argv: list[str], chosen: str
) -> None:
    """`--jobs 9` is no error: the slots of the machine still limit the Mayas."""
    from maya_harness import pool

    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text(encoding="utf-8") + setting, encoding="utf-8")
    asked: list[object] = []

    def run_in_pool(*args: object) -> object:
        asked.append(args[-1])
        return type("Ran", (), {"ready": {1}, "outcomes": {}})()

    monkeypatch.setattr(pool, "run_in_pool", run_in_pool)
    assert cli.main(["run", "all", "--jobs", "9", *argv]) == cli.FAILED  # no outcomes: «not run»
    assert asked == [chosen]


def installed_maya(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mayapy: bool = True, headless: bool = True
) -> None:
    """A Maya 2025 and a dcc-mcp module for `doctor`; without `mayapy.exe` or `headless.py` if asked."""
    bin_dir, module = tmp_path / "Maya2025" / "bin", tmp_path / "dcc-mcp"
    bin_dir.mkdir(parents=True)
    (bin_dir / "maya.exe").touch()
    if mayapy:
        (bin_dir / "mayapy.exe").touch()
    (module / "python" / "dcc_mcp_maya").mkdir(parents=True)
    if headless:
        (module / "python" / "dcc_mcp_maya" / "headless.py").touch()
    mod = tmp_path / "dcc_mcp_maya.mod"
    mod.write_text(f"+ MAYAVERSION:2025 PLATFORM:win64 dcc_mcp_maya 0.9.43 {module}\nPYTHONPATH+:=python\n", "utf-8")
    monkeypatch.delenv("MAYAPY_EXE", raising=False)
    monkeypatch.setenv("MAYA_LOCATION", str(tmp_path / "Maya2025"))
    monkeypatch.setenv(session.MODULE_VARIABLE, str(mod))
    monkeypatch.delenv(cli.PATCH_VARIABLE, raising=False)


@pytest.mark.parametrize(
    ("missing", "failed"), [("", None), ("mayapy", "FAIL  mayapy"), ("headless", "FAIL  dcc-mcp headless")]
)
def test_doctor_checks_mayapy_and_dcc_mcp_headless(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
    failed: str | None,
) -> None:
    installed_maya(tmp_path, monkeypatch, mayapy=missing != "mayapy", headless=missing != "headless")
    assert cli.main(["doctor"]) == (cli.FAILED if failed else cli.OK)
    out = capsys.readouterr().out
    if failed:
        assert failed in out
    else:
        assert "OK    mayapy" in out and "OK    dcc-mcp headless" in out
    # One column of details: past the label, the name and its padding, then one space.
    start = 6 + cli.CHECK_WIDTH + 1
    assert all(line[start - 1] == " " != line[start] for line in out.splitlines()), out


class TypesMaya:
    """A Maya of `doctor --types`: it holds a real slot of its backend until it is closed."""

    def __init__(self, backend: str, events: list[str], types: list[str], fail: str) -> None:
        from maya_harness import slots

        if backend == fail:
            raise session.StartError(f"no {backend} Maya")
        self.slot = slots.take(None, backend=backend)  # type: ignore[arg-type]
        self.backend, self.events, self.types = backend, events, types
        events.append(f"start {backend}")

    def __enter__(self) -> "TypesMaya":
        return self

    def __exit__(self, *exc: object) -> None:
        self.slot.release()
        self.events.append(f"close {self.backend}")

    def wait(self) -> None:
        pass

    def execute(self, code: str, timeout: float) -> transport.Result:
        assert code == cli.TYPES_CODE
        return transport.Result(True, output=json.dumps(self.types))


@pytest.mark.parametrize("fail", ["", "gui", "mayapy"])
def test_doctor_types_runs_one_maya_at_a_time_and_closes_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], fail: str
) -> None:
    """One slot for each backend, no --slot-wait: a GUI Maya held past the start of mayapy would hang."""
    import threading

    from maya_harness import slots

    installed_maya(tmp_path, monkeypatch)
    monkeypatch.chdir(project_root(tmp_path / "plugin"))
    monkeypatch.setenv(slots.VARIABLE, "1")
    monkeypatch.setenv(slots.MAYAPY_VARIABLE, "1")
    events: list[str] = []
    types = {"gui": ["transform", "mesh", "nodeGraphEditorInfo"], "mayapy": ["transform", "mesh"]}

    def start(params: session.SessionParams, *, backend: str = "gui", **_: object) -> TypesMaya:
        return TypesMaya(backend, events, types[backend], fail)

    monkeypatch.setattr(session, "start", start)
    code: list[int] = []
    runner = threading.Thread(target=lambda: code.append(cli.main(["doctor", "--types"])), daemon=True)
    runner.start()
    runner.join(5)
    assert not runner.is_alive(), f"doctor --types hung: {events}"
    out = capsys.readouterr().out
    if fail:
        assert code == [cli.FAILED] and f"FAIL  node types       no {fail} Maya" in out
    else:
        assert code == [cli.OK]
        assert "INFO  node types       3 in the GUI Maya, 2 in mayapy; not in mayapy: nodeGraphEditorInfo" in out
    assert events == {"": ["start gui", "close gui", "start mayapy", "close mayapy"], "gui": []}.get(
        fail, ["start gui", "close gui"]
    )
    assert slots.holders() == []
