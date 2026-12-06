"""Portable Windows policy cases and Windows-only tests of native OS primitives."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge.command_policy import windows_prefix
from gemini_bridge.install_host import HOST, WINDOWS_BROWSERS, install_windows
from gemini_bridge.platform_files import validate_windows_path


class WindowsPolicies(unittest.TestCase):
    def test_paths(self):
        for path in (r"C:\项目\a.txt", r"D:\space here\readme.md", r"E:\界面", r"图片\图.png",
                     r"\\server\share\game\a.txt", r"\\192.168.31.150\nvme\proj"):
            validate_windows_path(path)
        for path in (r"C:relative", r"\rooted", r"\\.\PhysicalDrive0", r"\\?\D:\file",
                     r"D:\a:stream", r"dir\NUL.txt", "com¹.png", "LPT9", "conout$",
                     r"demo\..\outside", "trailing.", "bad "):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                validate_windows_path(path)

    def test_powershell_prefix(self):
        self.assertEqual(windows_prefix(r'npm run test "D:\测试 项目"'), "npm")
        for command in ("pwsh -Command echo", "Remove-Item log", "rd x", "DISKPART.EXE",
                        "cmd /c dir", "iex test", "npm run a; npm run b", "npm `n task",
                        "npm $(test)", "npm --% arg", "npm 'unterminated", "npm > out"):
            with self.subTest(command=command):
                self.assertIsNone(windows_prefix(command))

    def test_native_manifests(self):
        registry = MagicMock()
        with tempfile.TemporaryDirectory() as base, patch.dict(sys.modules, winreg=registry):
            folder = Path(base)
            install_windows(folder, ["a" * 32])
            self.assertEqual(registry.CreateKeyEx.call_count, len(WINDOWS_BROWSERS))
            for vendor, family in WINDOWS_BROWSERS.items():
                self.assertIn(rf"Software\{vendor}\NativeMessagingHosts\{HOST}",
                              [call.args[1] for call in registry.CreateKeyEx.call_args_list])
                data = json.loads((folder / f"{family}-host.json").read_bytes())
                self.assertTrue(Path(data["path"]).is_file())
                self.assertIn("allowed_extensions" if family == "firefox" else "allowed_origins", data)


@unittest.skipUnless(os.name == "nt", "requires Windows")
class WindowsRuntime(unittest.TestCase):
    def test_frame_through_windows_pipes(self):
        payload = json.dumps({"v": 1, "op": "unknown"}).encode().ljust(266)
        with tempfile.TemporaryDirectory() as state:
            output = subprocess.check_output([sys.executable, "-I", "-m", "gemini_bridge.native_host"],
                input=struct.pack("=I", len(payload)) + payload,
                env=dict(os.environ, GEMINI_BRIDGE_STATE_DIR=state))
        self.assertEqual(struct.unpack("=I", output[:4])[0], len(output) - 4)
        self.assertFalse(json.loads(output[4:])["ok"])

    def test_powershell_output_and_exit_code(self):
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            try:
                result = await jobs.run("Write-Output '本机命令'; exit 7", cwd, "connection", "project", 15, False)
                self.assertEqual(result.exit_code, 7)
                self.assertIn("本机命令", result.stdout_tail)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_powershell_survives_windowed_interpreter(self):
        from gemini_bridge.command_runtime import CommandJobs
        from gemini_bridge.windows_jobs import supervisor_python

        console = Path(sys.executable)
        windowed = console.with_name(console.stem + "w" + console.suffix)
        if not windowed.is_file():
            self.skipTest("requires a pythonw.exe next to the test interpreter")
        with patch.object(sys, "executable", str(windowed)):
            self.assertEqual(Path(supervisor_python()), console)

        async def run(cwd):
            jobs = CommandJobs()
            try:
                with patch.object(sys, "executable", str(windowed)):
                    result = await jobs.run("Write-Output '无窗口解释器'", cwd, "connection", "project", 30, False)
                self.assertEqual(result.exit_code, 0, result.stderr_tail)
                self.assertIn("无窗口解释器", result.stdout_tail)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    @unittest.skipUnless(shutil.which("pwsh"), "requires PowerShell 7")
    def test_owner_stop_terminates_real_pwsh7_and_child(self):
        import win32api
        import win32con
        import win32event
        import win32job
        from contextlib import ExitStack
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            (cwd / "child.py").write_text(
                "import os, time; from pathlib import Path; Path('child.pid').write_text(str(os.getpid())); "
                "time.sleep(3); Path('child-late').touch()", encoding="utf-8")
            python = sys.executable.replace("'", "''")
            script = ("if ($PSVersionTable.PSVersion.Major -lt 7) { exit 124 }; "
                      "[IO.File]::WriteAllText((Join-Path $pwd 'shell.pid'), [string]$PID); "
                      f"& '{python}' child.py; Set-Content shell-late late")
            result = await jobs.run(script, cwd, "owner", "project", 1, True)
            job = jobs.lookup(result.job_id, "owner")
            try:
                async with asyncio.timeout(20):
                    while not (cwd / "child.pid").is_file():
                        self.assertFalse(job.done.is_set(), job.result().stderr_tail)
                        await asyncio.sleep(.03)
                with ExitStack() as handles:
                    processes = []
                    for label in ("shell", "child"):
                        pid = int((cwd / (label + ".pid")).read_text())
                        process = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION,
                                                       False, pid)
                        handles.callback(process.Close)
                        self.assertTrue(win32job.IsProcessInJob(process, job.windows_job.job), label)
                        processes.append(process)
                    self.assertEqual((await jobs.stop(job, "interrupted")).state, "interrupted")
                    for process in processes:
                        self.assertEqual(win32event.WaitForSingleObject(process, 0), win32event.WAIT_OBJECT_0)
                await asyncio.sleep(3.1)
                self.assertFalse(list(cwd.glob("*-late")))
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_job_closes_child_and_grandchild(self):
        from gemini_bridge.windows_jobs import contained
        with tempfile.TemporaryDirectory() as folder:
            started = Path(folder, "started")
            late = Path(folder, "late")
            child = "from pathlib import Path; import time; Path('started').touch(); time.sleep(1); Path('late').touch()"
            parent = "import subprocess,sys; subprocess.run([sys.executable,'-c',sys.argv[1]])"
            job, argv = contained([sys.executable, "-c", parent, child])
            with subprocess.Popen(argv, cwd=folder) as proc:
                try:
                    deadline = time.monotonic() + 12
                    while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(started.exists())
                finally:
                    job.Close()
                proc.wait(5)
            time.sleep(1.1)
            self.assertFalse(late.exists())

    def test_junction(self):
        from gemini_bridge.platform_files import open_read
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            outside = base / "outside"
            outside.mkdir()
            (outside / "file").write_bytes(b"keep")
            junction = base / "junction"
            subprocess.run([os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                           check=True, capture_output=True)
            try:
                with self.assertRaises(PermissionError):
                    open_read(junction / "file")
            finally:
                junction.rmdir()

    def test_atomic_publish(self):
        from gemini_bridge.platform_files import windows_move
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            protected = base / "original.txt"
            protected.write_bytes(b"keep")
            source = base / "stage"
            source.write_bytes(b"new")
            with self.assertRaises(FileExistsError):
                windows_move(source, protected, False)
            self.assertEqual(protected.read_bytes(), b"keep")
            windows_move(source, protected, True)
            self.assertEqual(protected.read_bytes(), b"new")
