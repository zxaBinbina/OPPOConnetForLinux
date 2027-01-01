"""The optional cast helper only installs a matching pinned local artifact."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import prepare_cast_server as cast


class CastToolTest(unittest.TestCase):
    def test_verified_local_copy_and_bad_update_never_touch_adb_or_network(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release = root / "release"
        target = root / "work" / "server"
        release.write_bytes(b"fake-server")
        digest = hashlib.sha256(release.read_bytes()).hexdigest()
        with patch.object(cast, "urlopen") as network:
            with self.assertRaises(ValueError):
                cast.prepare(release, target=target)
            self.assertFalse(target.exists())
            with patch.object(cast, "SHA256", digest):
                cast.prepare(release, target=target)
                self.assertEqual(target.read_bytes(), b"fake-server")
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                cast.prepare(target=target)
            with self.assertRaises(ValueError):
                cast.prepare(release, target=target)
            self.assertEqual(target.read_bytes(), b"fake-server")
            network.assert_not_called()

    def test_pin_matches_backend(self):
        backend = Path(__file__).resolve().parents[1] / "native/oplus-connectd/src/scrcpy.rs"
        text = backend.read_text()
        self.assertIn(cast.SHA256, text)
        self.assertIn(f'"{cast.NAME.split("-v")[-1]}"', text)
