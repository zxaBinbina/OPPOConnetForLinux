from pathlib import Path
import io
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from serve_windows_remote_trace import save_result


class RemoteDeliveryTests(unittest.TestCase):
    def archive(self, members):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in members.items():
                archive.writestr(name, data)
        return output.getvalue()

    def test_windows_paths_are_flattened_into_private_regular_files(self):
        payload = self.archive({"remote-trace-1/summary.json":b"{}",
                                "remote-trace-1/remote-buffers.bin":b"private-fixture-data"})
        with tempfile.TemporaryDirectory() as folder:
            destination = save_result(payload, Path(folder))
            self.assertEqual((destination / "remote-buffers.bin").read_bytes(), b"private-fixture-data")
            self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in destination.iterdir()))

    def test_traversal_extra_files_and_missing_records_are_rejected_before_writing(self):
        members = {"summary.json":b"{}", "remote-buffers.bin":b"data"}
        for bad in ({**members, "../outside":b"x"}, {**members, "run.exe":b"x"}, {"summary.json":b"{}"}):
            with tempfile.TemporaryDirectory() as folder:
                with self.assertRaises(ValueError):
                    save_result(self.archive(bad), Path(folder))
                self.assertFalse(list(Path(folder).iterdir()))

    def test_duplicate_basenames_from_different_folders_are_rejected(self):
        payload = self.archive({"one/summary.json":b"{}", "two/summary.json":b"{}", "remote-buffers.bin":b"data"})
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            save_result(payload, Path(folder))


if __name__ == "__main__":
    unittest.main()
