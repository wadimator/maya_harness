import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

import pytest

from maya_harness import process, win32
from maya_harness.process import affinity_mask, environment_block

CREATE_NO_WINDOW = 0x08000000
PROCESS_ALL_ACCESS = 0x1FFFFF


class FakeKernel32:
    """`win32.kernel32` for a `MayaProcess` that starts nothing: records `CreateProcessW`."""

    def __init__(self) -> None:
        self.created: dict[str, object] = {}

    def CreateJobObjectW(self, *args: object) -> int:
        return 1

    def SetInformationJobObject(self, *args: object) -> int:
        return 1

    def CreateProcessW(self, application: object, command: Any, *args: Any) -> int:
        self.created.update(command=command.value, flags=args[3])
        return 1

    def AssignProcessToJobObject(self, *args: object) -> int:
        return 1

    def ResumeThread(self, *args: object) -> int:
        return 1

    def CloseHandle(self, *args: object) -> int:
        return 1


def test_maya_process_starts_the_given_command_without_a_console_of_the_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A console Maya sharing the runner's console dies with Ctrl+C there: `CREATE_NO_WINDOW`."""
    kernel32 = FakeKernel32()
    monkeypatch.setattr(win32, "kernel32", kernel32)
    monkeypatch.setattr(win32, "creation_time", lambda handle: 7)
    command = [r"C:\Program Files\Autodesk\Maya2025in\mayapy.exe", "-c", "print(1)"]
    process.MayaProcess(command, {"A": "1"}, visible=True)
    assert kernel32.created["command"] == subprocess.list2cmdline(command)
    assert kernel32.created["flags"] & CREATE_NO_WINDOW


def test_affinity_spares_the_first_cpus_above_eight() -> None:
    assert affinity_mask(16) == 0b1111_1111_1111_0000


def test_affinity_has_no_limit_up_to_eight_cpus() -> None:
    assert affinity_mask(8) == 0
    assert affinity_mask(4) == 0


def test_environment_block_is_sorted_and_double_terminated() -> None:
    block = environment_block({"b": "2", "A": "1", "C": "3"})
    assert block == "A=1\0b=2\0C=3\0\0"


def test_is_our_maya_needs_the_image_and_the_creation_time() -> None:
    assert process.is_our_maya("C:/Autodesk/Maya2025/bin/maya.exe", 5, 5)
    assert process.is_our_maya("C:/Autodesk/Maya2025/bin/MAYA.EXE", 5, 5)
    assert process.is_our_maya(r"C:\x\mayapy.exe", 5, 5)
    assert not process.is_our_maya("C:/Python/python.exe", 5, 5)
    assert not process.is_our_maya("C:/Autodesk/Maya2025/bin/maya.exe", 6, 5)


def test_maya_alive_needs_the_recorded_creation_time(tmp_path: Path) -> None:
    """A pid Windows gave to another process is not our Maya, though the process runs."""
    fake = tmp_path / "maya.exe"
    shutil.copy(Path(os.environ["SystemRoot"], "System32", "PING.EXE"), fake)
    child = subprocess.Popen([str(fake), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
    handle = win32.kernel32.OpenProcess(win32.PROCESS_QUERY_LIMITED_INFORMATION, False, child.pid)
    try:
        created = win32.creation_time(handle)
        assert process.maya_alive(child.pid, created)
        assert not process.maya_alive(child.pid, created + 1)
    finally:
        child.kill()
        child.wait(5)
        win32.kernel32.CloseHandle(handle)
    assert not process.maya_alive(child.pid, created)


def test_kill_maya_kills_only_our_maya(tmp_path: Path) -> None:
    """A copy of ping.exe named maya.exe stands in for Maya: the same image name, a creation time of its own."""
    fake = tmp_path / "maya.exe"
    shutil.copy(Path(os.environ["SystemRoot"], "System32", "PING.EXE"), fake)
    child = subprocess.Popen([str(fake), "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
    rights = win32.PROCESS_QUERY_LIMITED_INFORMATION | win32.SYNCHRONIZE
    handle = win32.kernel32.OpenProcess(rights, False, child.pid)
    try:
        created = win32.creation_time(handle)
        assert process.kill_maya(child.pid, created + 1)  # the pid names another process: ours is gone
        assert child.poll() is None
        assert process.kill_maya(child.pid, created)
        assert child.wait(5) == 1
        assert process.kill_maya(child.pid, created)  # exited, a handle still held: no OSError
        assert process.kill_maya(0x7FFFFFFC, 1)  # no such process
    finally:
        child.kill()
        win32.kernel32.CloseHandle(handle)


GRANDCHILD = f"""
import subprocess, sys
sys.stdin.readline()  # started once the stub is in the job
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags={CREATE_NO_WINDOW})
print(child.pid, flush=True)
sys.stdin.readline()
"""


def test_a_released_maya_takes_what_it_started_along_when_killed(stub: Callable[..., subprocess.Popen[str]]) -> None:
    """The license agents of a real Maya stand in a grandchild here. A `MayaProcess` starts a Maya
    on a hidden desktop, so the stub is put in a job of its own the way `MayaProcess` does."""
    child = stub(GRANDCHILD, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    maya = object.__new__(process.MayaProcess)
    maya.desktop, maya.closed, maya._lock = None, False, threading.Lock()
    maya.job = win32.kernel32.CreateJobObjectW(None, None)
    maya._set_job_limits(win32.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
    maya.handle = win32.kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, child.pid)
    assert win32.kernel32.AssignProcessToJobObject(maya.job, maya.handle)
    assert child.stdin and child.stdout
    child.stdin.write("\n")
    child.stdin.flush()
    pid = int(child.stdout.readline())
    grandchild = win32.kernel32.OpenProcess(win32.PROCESS_TERMINATE | win32.SYNCHRONIZE, False, pid)
    try:
        maya.release()
        assert child.poll() is None  # the job no longer closes with the harness
        child.kill()
        child.wait(5)
        assert win32.kernel32.WaitForSingleObject(grandchild, 5000) == 0
    finally:
        win32.kernel32.TerminateProcess(grandchild, 1)
        win32.kernel32.CloseHandle(grandchild)


def test_modal_dialog_is_the_other_windows_while_the_main_window_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog that has no title yet is not one: `confirmDialog` disables the window first."""
    title = "untitled - Autodesk MAYA 2025.3.1: untitled"
    windows = [(title, True)]
    monkeypatch.setattr(process, "_windows", lambda pid, desktop: windows)
    windows.append(("Script Editor", True))
    assert process.modal_dialog(10) == []
    windows[:] = [(title, False)]
    assert process.modal_dialog(10) == []
    windows.append(("Untrusted Plugin Loading - Security Warning", True))
    assert process.modal_dialog(10) == ["Untrusted Plugin Loading - Security Warning"]
    windows.pop(0)
    assert process.modal_dialog(10) == []


ON_A_DESKTOP = """
import ctypes, os, sys
from ctypes import wintypes as w
user32 = ctypes.WinDLL("user32")
user32.CreateDesktopW.restype = w.HANDLE
user32.CreateWindowExW.restype = w.HWND
user32.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD] + [ctypes.c_int] * 4 + [ctypes.c_void_p] * 4
user32.EnableWindow.argtypes = [w.HWND, w.BOOL]
desktop = user32.CreateDesktopW(f"maya_harness_test_{os.getpid()}", None, None, 0, 0x10000000, None)
assert user32.SetThreadDesktop(w.HANDLE(desktop))
def window(title):
    return user32.CreateWindowExW(0, "STATIC", title, 0x10000000, 0, 0, 9, 9, None, None, None, None)
main = window("untitled - Autodesk MAYA 2025")
window("Maya-2025")
print(flush=True)
sys.stdin.readline()
user32.EnableWindow(main, False)
print(flush=True)
sys.stdin.readline()
"""


def test_modal_dialog_reads_the_main_window_on_a_desktop_of_another_process(
    stub: Callable[..., subprocess.Popen[str]],
) -> None:
    """Windows on a desktop of another process, as Maya's of `start`: the harness opens and
    closes that desktop to list them."""
    child = stub(ON_A_DESKTOP, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert child.stdin and child.stdout
    assert child.stdout.readline() == "\n"  # the windows are on its desktop
    assert process.modal_dialog(child.pid) == []
    child.stdin.write("\n")
    child.stdin.flush()
    child.stdout.readline()
    assert process.modal_dialog(child.pid) == ["Maya-2025"]


# The real interpreter, not the launcher of `.venv`: see the `stub` fixture.
PYTHON = sys._base_executable  # type: ignore[attr-defined]
DESKTOP_NAME = """
import ctypes
from ctypes import wintypes as w
user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
user32.GetThreadDesktop.restype = w.HANDLE
user32.GetUserObjectInformationW.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
name = ctypes.create_unicode_buffer(256)
desktop = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), None)  # UOI_NAME
print(name.value)
"""
BUSY = """
import time
end = time.monotonic() + {seconds}
while time.monotonic() < end:
    pass
"""


@pytest.mark.parametrize(("visible", "desktop"), [(False, process.DESKTOP_PREFIX), (True, "Default")])
def test_run_hidden_runs_the_command_on_a_hidden_desktop_unless_visible(
    capfd: pytest.CaptureFixture[str], visible: bool, desktop: str
) -> None:
    assert process.run_hidden([PYTHON, "-c", DESKTOP_NAME], visible) == 0
    assert capfd.readouterr().out.startswith(desktop)


def test_run_hidden_passes_the_output_and_the_exit_code_on(capfd: pytest.CaptureFixture[str]) -> None:
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    assert process.run_hidden([PYTHON, "-c", code]) == 3
    captured = capfd.readouterr()
    assert (captured.out.strip(), captured.err.strip()) == ("out", "err")


CONSOLE_RUNNER = """
import ctypes, msvcrt, os, sys
from ctypes import wintypes as w
console = os.open("CONOUT$", os.O_RDWR)  # the hidden console of this runner, as a terminal
os.dup2(console, 1)
from maya_harness import process
code = process.run_hidden([sys.argv[1], "-c", "import os; os.write(1, b'from the child')"])
kernel32 = ctypes.WinDLL("kernel32")
kernel32.ReadConsoleOutputCharacterW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w._COORD, ctypes.c_void_p]
screen = ctypes.create_unicode_buffer(400)
read = w.DWORD()
kernel32.ReadConsoleOutputCharacterW(msvcrt.get_osfhandle(console), screen, 400, w._COORD(0, 0), ctypes.byref(read))
open(sys.argv[2], "w").write(f"{code} {screen.value.strip()}")
"""


def test_run_hidden_writes_to_the_console_of_the_runner(tmp_path: Path) -> None:
    """A terminal: a process on a console of its own cannot write to the runner's console."""
    result = tmp_path / "result"
    runner = [sys.executable, "-c", CONSOLE_RUNNER, PYTHON, str(result)]
    subprocess.run(runner, creationflags=CREATE_NO_WINDOW, check=True, timeout=60)
    assert result.read_text() == "0 from the child"


def test_run_hidden_kills_a_process_that_spends_no_cpu(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A process on a modal dialog spends no CPU: `time.sleep` stands in for one."""
    monkeypatch.setattr(process, "IDLE_TIMEOUT", 2)
    pid = tmp_path / "pid"
    code = f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    started = time.monotonic()
    with pytest.raises(process.Stalled) as stalled:
        process.run_hidden([PYTHON, "-c", code])
    assert time.monotonic() - started < 10
    assert stalled.value.seconds == 2
    assert not process.process_alive(int(pid.read_text()))


def test_run_hidden_lets_a_process_that_spends_cpu_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "IDLE_TIMEOUT", 2)
    assert process.run_hidden([PYTHON, "-c", BUSY.format(seconds=5)]) == 0


def test_run_hidden_kills_a_process_that_runs_past_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "RUN_LIMIT", 2)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        process.run_hidden([PYTHON, "-c", BUSY.format(seconds=60)])
    assert time.monotonic() - started < 10


def test_run_hidden_leaves_no_handles_when_the_command_does_not_start() -> None:
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]

    def handles() -> int:
        count = wintypes.DWORD()
        kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
        return count.value

    with pytest.raises(OSError):
        process.run_hidden(["C:/no/such/command.exe"])
    before = handles()
    for _ in range(10):
        with pytest.raises(OSError):
            process.run_hidden(["C:/no/such/command.exe"])
    assert handles() - before < 10
