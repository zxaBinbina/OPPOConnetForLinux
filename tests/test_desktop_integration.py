from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import desktop_integration as desktop


class DesktopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)))
        self.entry = desktop.autostart_path()

    def test_display_settings_match_the_desktop_and_support_missing_modules(self):
        with patch("shutil.which", side_effect=lambda name: "/bin/" + name):
            with patch.dict(os.environ, XDG_CURRENT_DESKTOP="KDE"):
                self.assertEqual(desktop.display_settings_command(), ("/bin/kcmshell6", ["kcm_kscreen"]))
            with patch.dict(os.environ, XDG_CURRENT_DESKTOP="ubuntu:GNOME"):
                self.assertEqual(desktop.display_settings_command(), ("/bin/gnome-control-center", ["display"]))
        with patch("shutil.which", return_value=None):
            self.assertIsNone(desktop.display_settings_command())

    def test_explicit_autostart_is_valid_idempotent_and_removable(self):
        self.assertEqual(desktop.autostart_state(), (False, False))
        self.assertFalse(self.entry.exists())
        desktop.set_autostart(True)
        self.assertEqual(desktop.autostart_state(), (True, False))
        self.assertIn(f'Exec="{desktop.LAUNCHER}" --autostart', self.entry.read_text())
        if shutil.which("desktop-file-validate"):
            subprocess.run(["desktop-file-validate", self.entry], check=True)
        stamp = self.entry.stat().st_mtime_ns
        desktop.set_autostart(True)
        self.assertEqual(stamp, self.entry.stat().st_mtime_ns)
        self.entry.write_text(self.entry.read_text() + "Hidden=true\n")
        self.assertEqual(desktop.autostart_state(), (False, False))
        desktop.set_autostart(True)
        self.assertEqual(desktop.autostart_state(), (True, False))
        subprocess.run([sys.executable, desktop.__file__, "--remove-autostart"], check=True)
        self.assertFalse(self.entry.exists())
        desktop.set_autostart(False)

    def test_preserves_custom_file_and_links_including_on_uninstall(self):
        self.entry.parent.mkdir()
        foreign = "[Desktop Entry]\nExec=other-app\n"
        self.entry.write_text(foreign)
        self.assertEqual(desktop.autostart_state(), (False, True))
        for enabled in (False, True):
            with self.assertRaises(ValueError):
                desktop.set_autostart(enabled)
        subprocess.run([sys.executable, desktop.__file__, "--remove-autostart"], check=True)
        self.assertEqual(self.entry.read_text(), foreign)
        extra = self.entry.rename(self.root / "other.desktop")
        self.entry.symlink_to(extra)
        with self.assertRaises(ValueError):
            desktop.set_autostart(True)
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual(extra.read_text(), foreign)

    def test_exec_escaping_and_paths(self):
        self.assertEqual(desktop.desktop_argument('/a b/%f"$'), r'"/a b/%%f\\"\\$"')
        with self.assertRaises(ValueError):
            desktop.desktop_argument("/a\nb")
        with patch.dict(os.environ, XDG_CONFIG_HOME="relative", HOME=str(self.root)):
            self.assertEqual(desktop.autostart_path().parent, self.root / ".config/autostart")

    def test_sound_uses_theme_without_running_shell_commands(self):
        with patch("shutil.which", return_value="/bin/canberra-gtk-play"):
            self.assertIn("--id=device-added", desktop.sound_command()[1])
        with patch("shutil.which", return_value=None):
            self.assertIsNone(desktop.sound_command())
