from email.message import Message
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from notes_search import HOST, download


class AttachmentTests(unittest.TestCase):
    def test_cancelled_truncated_collision_and_invalid_paths(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = {"token": "TEST_ONLY"}
        extra = dict(fileName="测试.txt", url="/notes/id", fileSize=4)
        record = {"dataTypeExtra": extra}
        existing = folder / "测试.txt"
        existing.write_bytes(b"old")
        stop = threading.Event()
        def fetch(request, timeout):
            self.assertTrue(request.full_url.startswith(HOST + "file-download/notes/id?"))
            self.assertNotIn("TEST_ONLY", request.full_url)
            response = BytesIO(b"test")
            response.status = 200
            response.headers = Message()
            response.headers["Content-Length"] = "4"
            return response
        with patch("notes_search.build_opener") as handler:
            handler.return_value.open.side_effect = fetch
            stop.set()
            download(session, record, folder, stop)
            stop.clear()
            extra["fileSize"] = 6
            with self.assertRaises(ValueError):
                download(session, record, folder, stop)
            self.assertEqual(list(folder.iterdir()), [existing])
            extra["fileSize"] = 4
            download(session, record, folder, stop)
            self.assertEqual((folder / "测试 (1).txt").read_bytes(), b"test")
            self.assertEqual(existing.read_bytes(), b"old")
            for key, value in (("url", "../other"), ("fileName", "../test")):
                with self.assertRaises(ValueError):
                    download(session, {"dataTypeExtra": dict(extra, **{key: value})}, folder, stop)
            self.assertEqual(handler.return_value.open.call_count, 3)
