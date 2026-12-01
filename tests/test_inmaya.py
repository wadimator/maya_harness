import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from maya_harness import inmaya
from maya_harness.inmaya import Check


def test_check_keeps_the_actual_value_and_names_the_failure() -> None:
    check = Check("busy")
    check.expect("clicks.pairs", 2, 2)
    check.expect("clicks.rows", [1], [])
    check.fail("load", "no scene")
    assert check.failures == ["clicks.rows: [1] != []", "load: no scene"]
    assert check.report == {
        "control": "busy",
        "failures": check.failures,
        "clicks.pairs": 2,
        "clicks.rows": [1],
    }


def sections(ran: list[str]) -> dict[str, inmaya.Section]:
    def load(check: Check) -> None:
        ran.append("load")
        check.expect("load.ok", True, True)

    def bake(check: Check) -> None:
        ran.append("bake")
        raise KeyError("pair")

    def film(check: Check) -> None:
        ran.append("film")
        check.expect("film.keys", 3, 4)

    return {"load": load, "bake": bake, "film": film}


def test_run_sections_runs_all_and_goes_on_past_a_section_that_raised() -> None:
    ran: list[str] = []
    report = inmaya.run_sections(sections(ran), {"slow": "film"})
    assert ran == ["load", "bake", "film"]
    assert report["failures"] == ["bake.raised: KeyError: 'pair'", "film.keys: 3 != 4"]
    assert "KeyError" in str(report["bake.traceback"])
    assert list(report["sections"]) == ["load", "bake", "film"]


def test_run_sections_runs_the_section_of_a_control_alone() -> None:
    ran: list[str] = []
    report = inmaya.run_sections(sections(ran), {"slow": "film"}, control="slow")
    assert ran == ["film"]
    assert report["control"] == "slow"


def test_run_sections_runs_a_chosen_section_alone() -> None:
    ran: list[str] = []
    inmaya.run_sections(sections(ran), {}, section="load")
    assert ran == ["load"]


@pytest.mark.parametrize(
    ("controls", "control", "section", "refusal"),
    [
        ({"slow": "film"}, "fast", "", "No control 'fast': slow"),
        ({}, "", "glue", "No section 'glue': load, bake, film"),
        ({"slow": "gone"}, "slow", "", "No section 'gone'"),
    ],
)
def test_run_sections_refuses_what_the_scenario_has_not(
    controls: dict[str, str], control: str, section: str, refusal: str
) -> None:
    ran: list[str] = []
    with pytest.raises(ValueError, match=refusal):
        inmaya.run_sections(sections(ran), controls, control, section)
    assert ran == []


def test_work_dir_is_the_session_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(inmaya.MARKER, r"C:\s\work")
    assert inmaya.work_dir() == Path(r"C:\s\work")


def test_work_dir_outside_a_session_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(inmaya.MARKER, raising=False)
    with pytest.raises(RuntimeError, match="run it with maya-harness"):
        inmaya.work_dir()


def test_reload_drops_the_packages_their_submodules_and_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("fake_pkg", "fake_pkg.sub", "fake_pkg_other", "check_fake", "other_check_fake"):
        monkeypatch.setitem(sys.modules, name, sys)
    inmaya.reload(["fake_pkg"], "check_")
    assert [name for name in ("fake_pkg", "fake_pkg.sub", "check_fake") if name in sys.modules] == []
    assert sys.modules["fake_pkg_other"] is sys
    assert sys.modules["other_check_fake"] is sys


def test_reload_without_a_prefix_keeps_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "check_fake", sys)
    inmaya.reload([])
    assert sys.modules["check_fake"] is sys


def test_run_scenario_imports_the_scenario_and_its_package_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", [str(tmp_path), "elsewhere", str(tmp_path)])
    for name in ("fake_plugin", "check_fake"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    (tmp_path / "fake_plugin.py").write_text("VALUE = 'old'\n", encoding="utf-8")
    scenario = (
        "import fake_plugin\n\ndef run(**params):\n    return {'failures': [], 'value': fake_plugin.VALUE, **params}\n"
    )
    (tmp_path / "check_fake.py").write_text(scenario, encoding="utf-8")
    report = inmaya.run_scenario(str(tmp_path), "check_fake", {"control": "x"}, ["fake_plugin"])
    assert json.loads(report) == {"failures": [], "value": "old", "control": "x"}
    assert sys.path == [str(tmp_path), "elsewhere"]
    (tmp_path / "fake_plugin.py").write_text(
        "VALUE = 'newer'  # another size: a .pyc of the same size and second is taken as fresh\n", encoding="utf-8"
    )
    (tmp_path / "check_fake.py").write_text(scenario.replace("'value'", "'changed'"), encoding="utf-8")
    report = inmaya.run_scenario(str(tmp_path), "check_fake", {}, ["fake_plugin"])
    assert json.loads(report) == {"failures": [], "changed": "newer"}
    monkeypatch.delitem(sys.modules, "fake_plugin")
    monkeypatch.delitem(sys.modules, "check_fake")


class FakeCmds:
    """`maya.cmds` for `startup`: what it was asked to do."""

    def __init__(self, missing: str = "") -> None:
        self.missing = missing
        self.plugins: list[str] = []
        self.deferred: list[object] = []
        self.options: list[object] = []

    def optionVar(self, **kwargs: object) -> None:  # noqa: N802 - the name of maya.cmds
        self.options.append(kwargs)

    def evalDeferred(self, function: object) -> None:  # noqa: N802
        self.deferred.append(function)

    def loadPlugin(self, name: str, quiet: bool) -> None:  # noqa: N802
        if name == self.missing:
            raise RuntimeError(f"Plug-in, {name}, was not found on MAYA_PLUG_IN_PATH.")
        self.plugins.append(name)


@pytest.fixture
def cmds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCmds:
    fake = FakeCmds()
    maya = types.ModuleType("maya")
    maya.cmds = fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.cmds", fake)  # type: ignore[arg-type]
    monkeypatch.setenv(inmaya.MARKER, str(tmp_path))
    return fake


def test_startup_loads_the_project_plugins_then_dcc_mcp(
    cmds: FakeCmds, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(inmaya.PLUGINS, os.pathsep.join(["fbxmaya", "", "gameFbxExporter"]))
    monkeypatch.setenv(inmaya.TTL, "0")
    inmaya.startup()
    assert cmds.plugins == ["fbxmaya", "gameFbxExporter", "dcc_mcp_maya_plugin"]
    assert cmds.options == [{"intValue": ("SafeModeUserSetupHashOption", 0)}]
    assert cmds.deferred == []  # no idle timer
    assert (tmp_path / inmaya.LAST_CALL).is_file()
    assert (tmp_path / inmaya.STARTUP).read_text(encoding="utf-8") == "dcc_mcp_maya_plugin loaded"


def test_startup_starts_the_idle_timer_with_a_ttl(cmds: FakeCmds, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(inmaya.PLUGINS, raising=False)
    monkeypatch.setenv(inmaya.TTL, "5")
    inmaya.startup()
    assert len(cmds.deferred) == 1
    assert cmds.plugins == ["dcc_mcp_maya_plugin"]


def test_startup_stops_at_a_missing_plugin(cmds: FakeCmds, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cmds.missing = "no_such_plugin"
    monkeypatch.setenv(inmaya.PLUGINS, "no_such_plugin")
    with pytest.raises(RuntimeError, match="no_such_plugin"):
        inmaya.startup()
    assert cmds.plugins == []
    assert (tmp_path / inmaya.STARTUP).read_text(encoding="utf-8") == "userSetup.py loaded"


class FakeStandalone(FakeCmds):
    """`maya.cmds`, `maya.mel`, `maya.standalone` and dcc-mcp headless for `standalone`: the calls in their order."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def initialize(self, name: str) -> None:
        self.calls.append(f"initialize {name}")

    def evaluationManager(self, mode: str) -> None:  # noqa: N802
        self.calls.append(f"evaluationManager {mode}")

    def undoInfo(self, state: bool, infinity: bool) -> None:  # noqa: N802
        self.calls.append(f"undoInfo {state} {infinity}")

    def shadingNode(self, kind: str, asShader: bool) -> str:  # noqa: N802, N803
        self.calls.append(f"shadingNode {kind}")
        return "lambert2"

    def delete(self, node: str) -> None:
        self.calls.append(f"delete {node}")

    def eval(self, code: str) -> None:
        self.calls.append(code)

    def loadPlugin(self, name: str, quiet: bool) -> None:  # noqa: N802
        super().loadPlugin(name, quiet)
        self.calls.append(f"loadPlugin {name}")

    def serve_headless(self, port: int, gateway_port: int, stop_event: object) -> None:
        self.calls.append(f"serve_headless {port} {gateway_port}")


@pytest.fixture
def standalone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeStandalone:
    fake = FakeStandalone()
    maya = types.ModuleType("maya")
    for name in ("cmds", "mel", "standalone"):
        setattr(maya, name, fake)
        monkeypatch.setitem(sys.modules, f"maya.{name}", fake)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "maya", maya)
    dcc = types.ModuleType("dcc_mcp_maya")
    dcc.headless = fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dcc_mcp_maya", dcc)
    monkeypatch.setitem(sys.modules, "dcc_mcp_maya.headless", fake)  # type: ignore[arg-type]
    monkeypatch.setenv(inmaya.MARKER, str(tmp_path))
    monkeypatch.setenv(inmaya.LOG, str(tmp_path / "maya.log"))
    monkeypatch.setenv(inmaya.TTL, "0")
    monkeypatch.setenv("DCC_MCP_MAYA_PORT", "4567")
    monkeypatch.setattr(inmaya, "_redirect_output", lambda log: fake.calls.append(f"redirect {log.name}"))
    monkeypatch.setattr(inmaya, "_terminate", lambda: fake.calls.append("terminate"))
    return fake


def test_standalone_starts_maya_as_the_gui_one_then_serves(
    standalone: FakeStandalone, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(inmaya.PLUGINS, os.pathsep.join(["fbxmaya", "", "gameFbxExporter"]))
    inmaya.standalone()
    assert standalone.calls == [
        "redirect maya.log",
        "initialize python",
        "evaluationManager parallel",
        "undoInfo True True",
        "shadingNode lambert",
        "delete lambert2",
        'source "currentTimeUnitToDisplayFPSString.mel"',
        "loadPlugin fbxmaya",
        "loadPlugin gameFbxExporter",
        "serve_headless 4567 0",
        "terminate",
    ]
    assert (tmp_path / inmaya.LAST_CALL).is_file()
    assert (tmp_path / inmaya.STARTUP).read_text(encoding="utf-8") == "plugins loaded"


def test_standalone_stops_at_a_missing_plugin(
    standalone: FakeStandalone, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    standalone.missing = "no_such_plugin"
    monkeypatch.setenv(inmaya.PLUGINS, "no_such_plugin")
    with pytest.raises(RuntimeError, match="no_such_plugin"):
        inmaya.standalone()
    assert not any(call.startswith(("serve_headless", "terminate")) for call in standalone.calls)
    assert (tmp_path / inmaya.STARTUP).read_text(encoding="utf-8") == "maya.standalone initialized"


def test_standalone_with_a_ttl_starts_the_idle_thread(
    standalone: FakeStandalone, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []
    monkeypatch.setenv(inmaya.TTL, "5")
    monkeypatch.setattr(inmaya, "_stop_when_idle", lambda *args: started.append(args[1]))
    inmaya.standalone()
    assert started == [5]


def test_the_idle_thread_stops_only_an_idle_maya(tmp_path: Path) -> None:
    """It compares the age of `last_call` with the TTL; a long call keeps it young (`call`)."""
    last_call = tmp_path / inmaya.LAST_CALL
    last_call.touch()
    stop = threading.Event()
    thread = threading.Thread(target=inmaya._stop_when_idle, args=(last_call, 1, stop, 0.01), daemon=True)
    thread.start()
    assert not stop.wait(0.2)  # younger than a minute
    os.utime(last_call, (time.time() - 61,) * 2)
    assert stop.wait(5)
    thread.join(5)


def test_the_output_goes_to_the_log(tmp_path: Path) -> None:
    """Python, and what writes to the descriptors and the standard handles, as Maya does."""
    log = tmp_path / "maya.log"
    code = (
        "import ctypes, os, sys\n"
        "from pathlib import Path\n"
        "from maya_harness import inmaya, win32\n"
        "inmaya._redirect_output(Path(sys.argv[1]))\n"
        "print('python out')\n"
        "print('python err', file=sys.stderr)\n"
        "os.write(1, b'descriptor' + bytes([10]))\n"
        "written = ctypes.c_ulong()\n"
        "handle = ctypes.windll.kernel32.GetStdHandle(win32.STD_OUTPUT_HANDLE)\n"
        "line = b'handle' + bytes([10])\n"
        "ctypes.windll.kernel32.WriteFile(ctypes.c_void_p(handle), line, len(line), ctypes.byref(written), None)\n"
    )
    source = Path(inmaya.__file__).parents[1]
    env = dict(os.environ, PYTHONPATH=str(source))
    done = subprocess.run([sys.executable, "-c", code, str(log)], env=env, capture_output=True, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout == b""
    assert log.read_text(encoding="utf-8").splitlines() == ["python out", "python err", "descriptor", "handle"]
