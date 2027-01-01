"""Exercise only a mock IPC client and isolated desktop sharing settings."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QObject, Signal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from desktop_share import DesktopShare, DEFAULTS, ONCE, PREFERENCES, load, target
from native_backend import NativePaths, save_private_json


class Desktop(QObject):
    toast = Signal(str)
    screenChanged = Signal()
    connected, expandActive = True, False
    _active_device, _selection, transport = "abc001020304", 1, "lan"

    def update(self, signal, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)
        signal.emit()


class Sharing(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ui = Desktop()
        self.ui.paths = NativePaths(*(root / k for k in ("config", "run", "dl", "bin", "log")))
        self.ui.paths.prepare()
        self.ui.command = MagicMock(return_value=True)
        self.share = DesktopShare(self.ui)
        self.state = dict(device_id=self.ui._active_device.upper(), selection=1, transport="lan",
                          connected=True, multi_device=True, expand_api=2)
        self.settings = DEFAULTS | dict(portrait=True, side="left", limit=1920, fps=30, primary=True,
                                       audio=True, control=True)
        self.path = self.ui.paths.config / PREFERENCES
        self.save()
        self.sync()

    def save(self, **kwargs):
        save_private_json(self.ui.paths.runtime / "oplus-connectd-state.json", self.state | kwargs)

    def sync(self, **screen):
        self.ui.expandActive, self.ui.expandMode = self.share.sync(self.state, screen)

    def start(self):
        self.assertTrue(self.share.configure(1, self.settings))
        self.share.start(1)
        self.assertTrue(self.share.pending and self.ui.expandActive)
        params = json.loads(self.ui.command.call_args.args[0].split(" ", 2)[2])
        self.assertEqual(params["device"], self.state["device_id"])
        self.assertEqual(params["selection"], self.state["selection"])
        self.assertEqual(params["mode"], 1)
        self.assertEqual(len(params["instance"]), 16)
        self.assertTrue(self.settings.items() <= params.items())
        return params

    def test_settings_are_private_per_device_and_transient_options_not_reloaded(self):
        self.assertTrue(self.share.configure(1, self.settings))
        self.assertEqual(self.share.settings(2), DEFAULTS | ONCE)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(all(k not in self.path.read_text() for k in ONCE))
        self.share = DesktopShare(self.ui)
        self.sync()
        self.assertEqual(self.share.settings(1), self.settings | ONCE)
        self.state.update(device_id="FF0000000000", selection=2)
        self.sync()
        self.assertEqual(self.share.settings(1), DEFAULTS | ONCE)
        self.state.update(device_id=self.ui._active_device.upper(), selection=3)
        self.sync()
        self.assertEqual(self.share.settings(1), self.settings | ONCE)

    def test_ignores_invalid_disk_values_and_forbids_mirror_layout(self):
        self.path.write_text("bad")
        self.assertEqual(load(self.path), {})
        data = {"ABC001020304/1": self.settings | dict(fps=False), "ABC001020304/2": self.settings,
                "abc/1": DEFAULTS, "ABC001020303/1": DEFAULTS | dict(side="top", audio=True)}
        save_private_json(self.path, data)
        self.assertEqual(load(self.path), {"ABC001020303/1": DEFAULTS | dict(side="top")})
        for opts in [dict(limit=2222), dict(fps=240), dict(primary=1), dict(portrait=[]), dict(control="yes")]:
            self.assertFalse(self.share.configure(1, self.settings | opts))
        self.assertFalse(self.share.configure(2, self.settings | dict(side="right")))
        self.assertFalse(self.share.configure(2, self.settings | dict(primary=False)))
        with patch("desktop_share.save_private_json", side_effect=OSError):
            self.assertFalse(self.share.configure(1, self.settings))
        self.assertEqual(self.share.settings(1), DEFAULTS | ONCE)

    def test_accepts_only_live_matching_instance_and_recovers_after_failure(self):
        params = self.start()
        self.share.start(2)
        self.ui.command.assert_called_once()
        self.assertFalse(self.share.configure(1, self.settings))
        self.sync(expand_active=False)
        self.assertTrue(self.ui.expandActive)
        status = dict(phase="streaming", audio="on", width=1080, height=1920, layout="kde")
        self.sync(expand_active=True, expand=params | dict(status=status, instance="f" * 16))
        self.assertTrue(self.share.pending)
        self.sync(expand_active=True, expand=params | dict(status=status))
        self.assertIn("已共享声音", self.share.message)
        self.assertIn("1080 × 1920", self.share.message)
        self.assertTrue(self.share.settings(1)["primary"])
        self.assertFalse(self.share.pending)
        self.share.setAudio(False)
        self.ui.command.assert_called_with("expand audio " + params["instance"] + " off")
        self.sync(expand_active=True, expand=params | dict(status=dict(phase="streaming", audio="failed")))
        self.assertIn("不可用", self.share.message)
        self.sync(expand_active=False, expand=params | dict(status=dict(phase="portal_failed")))
        self.assertFalse(self.ui.expandActive)
        self.assertIn("未授权", self.share.message)
        self.assertEqual(self.share.settings(1), self.settings | ONCE)
        self.ui.command.reset_mock()
        self.share.stop()
        self.share.shutdown()
        self.ui.command.assert_not_called()

    def test_unknown_peer_and_selection_changes_never_issue_stale_commands(self):
        for invalid in (dict(device_id="aa"), dict(selection=None), dict(selection=True),
                        dict(expand_api=True), dict(connected=False), dict(multi_device=False)):
            self.assertIsNone(target(self.state | invalid))
        self.save(selection=2)
        self.share.start(1)
        self.ui.command.assert_not_called()
        self.save()
        params = self.start()
        self.sync(expand_active=True, expand=params | dict(status=dict(phase="streaming")))
        self.ui.command.reset_mock()
        self.save(selection=2)
        self.share.stop()
        self.share.setAudio(True)
        self.share.shutdown()
        self.ui.command.assert_not_called()
        self.state.update(selection=2)
        self.sync(expand_active=True, expand=params | dict(status=dict(phase="streaming")))
        self.assertFalse(self.ui.expandActive)
        self.assertFalse(self.share.instance)
        self.assertFalse(self.share.message)

    def test_timeout_stops_only_the_outstanding_instance(self):
        with patch("desktop_share.time.monotonic", return_value=42):
            params = self.start()
        with patch("desktop_share.time.monotonic", return_value=50):
            self.sync()
        self.ui.command.assert_called_with("expand stop " + params["instance"])
        self.assertFalse(self.share.pending)
        self.assertFalse(self.ui.expandActive)
        self.assertIn("未确认", self.share.message)

    def test_legacy_commands_and_usb_guard(self):
        self.state.pop("expand_api")
        self.sync()
        self.ui.transport = "usb"
        self.share.start(2)
        self.ui.command.assert_not_called()
        self.ui.transport = "lan"
        self.share.start(2)
        self.ui.command.assert_called_with("expand start 2")
        self.sync(expand_active=True, expand_mode=2)
        self.assertTrue(self.ui.expandActive)
        self.share.stop()
        self.ui.command.assert_called_with("expand stop")
