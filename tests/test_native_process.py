"""Real Qt, --send and two private Unix sockets, with a synthetic daemon."""
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
A, B = "021111111111", "022222222222"


def write(path, obj):
    pending = path.with_suffix(".new")
    pending.write_text(json.dumps(obj))
    pending.replace(path)


def snapshot(selected, epoch):
    phones = [dict(device_id=id_, transfer_api=1, file_ready=True, transport="lan")
              for id_ in (selected, A if selected == B else B)]
    return dict(**phones[0], multi_device=True, devices=phones, connected=True, selection=epoch)


def fake_daemon():
    runtime = Path(os.environ["OPPO_RUNTIME_DIR"])
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(runtime / "oplus-connectd.sock"))
        server.listen()
        write(runtime / "oplus-connectd-state.json", snapshot(A, 1))
        while True:
            connection, _ = server.accept()
            with connection, connection.makefile("rb") as data:
                command = data.readline().decode().strip()
                if command.startswith("transfer "):
                    request = json.loads(command.split(" ", 1)[1])
                    with (runtime / "sent.jsonl").open("a") as log:
                        print(json.dumps(request), file=log)
                    size = Path(request["path"]).stat().st_size
                    write(runtime / f"transfer-{request['id']}.json",
                          dict(id=request["id"], device=request["device"], bytes=size, total=size, state="done"))


def real_gui():
    import quick_client
    from native_backend import NativePaths
    paths = NativePaths.default()
    paths = replace(paths, binary=Path(sys.executable), log=paths.runtime / "test-daemon.log")
    with (patch.object(NativePaths, "default", return_value=paths),
          patch.object(NativePaths, "arguments", return_value=["-B", __file__, "--fake-daemon"]),
          patch("native_controller.detect_interfaces", return_value=[])):
        sys.argv = [sys.argv[0]]
        quick_client.main()


class QtProcessTests(unittest.TestCase):
    def test_dolphin_to_running_gui_with_session_switch_and_receipt(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="oppo-process-")))
        config, runtime = root / "config", root / "run"
        runtime.mkdir(mode=0o700)
        env = dict(os.environ, OPPO_CONFIG_DIR=str(config), OPPO_RUNTIME_DIR=str(runtime),
                   OPPO_DOWNLOAD_DIR=str(root / "dl"), XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(root),
                   XDG_CACHE_HOME=str(root), DBUS_SESSION_BUS_ADDRESS="unix:path=/dev/null",
                   QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
                   PULSE_SERVER="unix:/dev/null", PIPEWIRE_REMOTE="oppo-invalid-test-remote")
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        logs = self.enterContext((root / "gui.log").open("w+"))
        gui = subprocess.Popen([sys.executable, "-B", __file__, "--real-gui"],
                               cwd=ROOT, env=env, stdout=logs, stderr=logs)
        self.addCleanup(self.stop, gui)

        def wait(predicate):
            limit = time.monotonic() + 15
            while gui.poll() is None and time.monotonic() < limit:
                try:
                    if predicate():
                        return
                except (OSError, ValueError):
                    pass
                time.sleep(.05)
            logs.seek(0)
            self.fail(f"UI condition failed ({gui.poll()})\n" + logs.read()[-1200:])

        def action(**request):
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(3)
                connection.connect(str(runtime / "ui.sock"))
                connection.sendall((json.dumps(request) + "\n").encode())
                with connection.makefile("rb") as data:
                    return json.loads(data.readline())

        def send(path):
            result = subprocess.run([sys.executable, "-B", str(ROOT / "src/quick_client.py"), "--send", str(path)],
                                    env=env, cwd=ROOT, text=True, capture_output=True, timeout=12)
            self.assertEqual(result.returncode, 0, result.stderr[-800:])

        wait(lambda: json.loads((runtime / "ui-state.json").read_text())["fileReady"])
        first = root / "文档 1.txt"
        first.write_text("test")
        send(first)
        history = config / "transfer-history.json"
        wait(lambda: json.loads(history.read_text())[0]["state"] == "done")
        write(runtime / "oplus-connectd-state.json", snapshot(B, 2))
        stale = action(action="send", device=A, selection=1, files=[str(first)])
        self.assertFalse(stale["ok"])
        second = root / "文档 2.txt"
        second.write_text("second")
        # The next poll may still be in flight. Retry only the rejected mock
        # request until the new selection reaches this instance.
        wait(lambda: action(action="send", device=B, selection=2, files=[str(second)])["ok"])
        wait(lambda: json.loads(history.read_text())[0]["state"] == "done")
        requests = [json.loads(s) for s in (runtime / "sent.jsonl").read_text().splitlines()]
        self.assertEqual([(r["device"], r["path"]) for r in requests], [(A, str(first)), (B, str(second))])
        self.assertEqual([job["bytes"] for job in json.loads(history.read_text())], [6, 4])
        self.assertTrue(action(action="quit")["ok"])
        self.assertEqual(gui.wait(timeout=8), 0)
        self.assertFalse((runtime / "ui.sock").exists())

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)


if __name__ == "__main__":
    if sys.argv[-1] == "--real-gui":
        real_gui()
    elif sys.argv[-1] == "--fake-daemon":
        fake_daemon()
    else:
        unittest.main()
