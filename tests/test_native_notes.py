from email.message import Message
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from note_downloads import HOST, download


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
        with patch("note_downloads.build_opener") as handler:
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
            self.assertEqual(handler.return_value.open.call_count, 2)

    def test_web_card_saves_escaped_inert_text_without_request(self):
        from note_cards import summary
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = dict(note=dict(recordId=9, rawTitle="收藏"),
                      highlightFields=dict(fileContent=[
                          '<title>云<em>便签</em></title><content>甲 &amp; 乙</content><a href="https://local.invalid/"></a>']),
                      dataTypeExtra=dict(fileName="链接.desktop", attachmentTypeStr="TYPE_WEB_CARD"))
        self.assertEqual(summary(record, "attachments")["name"], "云便签")
        with patch("note_downloads.build_opener") as opener:
            saved, n = download({}, record, folder, threading.Event())
        opener.assert_not_called()
        self.assertEqual(saved, "链接.desktop.txt")
        self.assertEqual((folder / saved).read_text(),
                         "<title>云便签</title>\n<content>甲 &amp; 乙</content>\n<url>https://local.invalid/</url>")
        self.assertEqual(n, (folder / saved).stat().st_size)
        self.assertEqual((folder / saved).stat().st_mode & 0o777, 0o600)

    def test_zero_length_and_ambiguous_metadata(self):
        from note_cards import summary, size_number, identity
        for value in (-1, False, 5.5, " -1", "1e3", [], 10**25):
            with self.assertRaises(ValueError):
                size_number(value)
        self.assertEqual(size_number(0), 0)
        for item in (None, [], {}, {"note": {"recordId": {}}}):
            self.assertIsNone(identity(item, "notes"))
        record = dict(note=dict(recordId=1, updateTime="1700000000123"),
                      dataTypeExtra=dict(fileName="a.txt", url="test", fileSize=0))
        self.assertIn("0 B", summary(record, "attachments")["meta"])
        for bad in ("/a", "a\\b", "test\u202etxt", ".hidden", "name\n"):
            item = dict(record, dataTypeExtra=dict(record["dataTypeExtra"], fileName=bad))
            self.assertFalse(summary(item, "attachments")["downloadable"])
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch("note_downloads.build_opener") as opener:
            for data in (b"x", b""):
                stream = BytesIO(data)
                stream.headers = Message()
                stream.status = 200
                opener.return_value.open.return_value = stream
                if data:
                    with self.assertRaises(ValueError):
                        download({"token": "test"}, record, folder, threading.Event())
                    self.assertFalse(list(folder.iterdir()))
                else:
                    self.assertEqual(download({"token": "test"}, record, folder, threading.Event()), ("a.txt", 0))

    def test_partial_never_published_after_cancel_account_or_destination_change(self):
        from note_downloads import folder_id
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        record = dict(dataTypeExtra=dict(fileName="result.txt", url="file", fileSize=8))
        for change in ("moved", "logout", "cancel"):
            with self.subTest(change=change):
                folder = root / change
                folder.mkdir()
                target, stop, logged = folder_id(folder), threading.Event(), [True]
                stream = BytesIO(b"contents")
                stream.status = 200
                stream.headers = Message()

                def progress(n, total):
                    self.assertEqual((n, total), (8, 8))
                    if change == "moved":
                        folder.rename(root / "old")
                        folder.mkdir()
                    elif change == "cancel":
                        stop.set()
                    else:
                        logged.clear()

                def run():
                    return download(dict(token="test"), record, folder, stop, target=target,
                                    current=lambda: bool(logged), progress=progress)
                with patch("note_downloads.build_opener") as opener:
                    opener.return_value.open.return_value = stream
                    if change == "moved":
                        with self.assertRaises(ValueError):
                            run()
                        self.assertFalse(list((root / "old").iterdir()))
                    else:
                        self.assertIsNone(run())
                self.assertFalse(list(folder.iterdir()))

    def test_note_id_highlights_and_legacy_attachment_fallback(self):
        from note_cards import identity, summary
        note = dict(recordId="q", rawTitle="原始标题", rawText="原始内容")
        record = dict(note=note, highlightFields=dict(rawText=["<em>命中</em>的内容"]),
                      dataTypeExtra=dict(url="one", fileName="a"))
        self.assertEqual(summary(record, "notes")["detail"], "命中的内容")
        other = dict(record, dataTypeExtra=dict(url="two", fileName="b"))
        self.assertEqual(identity(record, "notes"), identity(other, "notes"))
        self.assertNotEqual(identity(record, "attachments"), identity(other, "attachments"))
        record["dataTypeExtra"]["attachmentId"] = 5
        other["dataTypeExtra"]["attachmentId"] = "5"
        self.assertEqual(identity(record, "attachments"), identity(other, "attachments"))

    def test_thumbnail_picker_avoids_linked_contacts_voice_art_and_unrelated_images(self):
        from note_thumbnails import source_for
        note = dict(attachmentExtra='[{"fileMediaType":"2","fileMetaData":{"relatedId":[1,2]}}]',
                    speechLog='{"audioPicId":3}',
                    extra=dict(speechLogExtra=dict(entityGroup=dict(contact=[dict(picId=4)], schedule=[dict(picId=5)]))),
                    attachments=[dict(id=str(i), url=f"/{i}.jpg") for i in range(1, 6)])
        self.assertIsNone(source_for(note))
        note["attachments"].append(dict(url="../x.jpg"))
        self.assertIsNone(source_for(note))
        note["attachments"].append(dict(url="folder/6", fileMediaType=13))
        self.assertEqual(source_for(note), ("folder/6", "png"))
        note["attachments"][-1] = dict(url="folder/7", mimeType="image/jpeg")
        self.assertEqual(source_for(note), ("folder/7", "jpg"))

    def test_thumbnail_only_accepts_bounded_raster_responses_and_uses_headers(self):
        from note_thumbnails import fetch
        from PySide6.QtGui import QImage
        from PySide6.QtCore import QBuffer, QIODevice
        out = QBuffer()
        out.open(QIODevice.WriteOnly)
        image = QImage(40, 40, QImage.Format_RGB32)
        image.fill(0x3377bb)
        self.assertTrue(image.save(out, "PNG"))
        with patch("note_thumbnails.build_opener") as opener:
            for data in (b"<svg />", b"x"*300000, bytes(out.data())):
                stream = BytesIO(data)
                stream.headers = Message()
                stream.status = 200
                opener.return_value.open.return_value = stream
                url = fetch(dict(token="test-private"), ("image/1", "png"))
                self.assertEqual(url.startswith("data:image/png;base64,"), data == bytes(out.data()))
                req = opener.return_value.open.call_args.args[0]
                self.assertTrue(req.full_url.startswith(HOST + "file-thumbnail/image/1?x-kit-process="))
                self.assertNotIn("test-private", req.full_url)
                self.assertIn("test-private", req.headers.values())

    def test_marked_text_escapes_server_markup_and_preserves_plain_matches(self):
        from note_cards import highlighted
        value = highlighted('<img src="https://local.invalid"> A+B a+b & 甲', "a+b")
        self.assertNotIn("<img", value)
        self.assertIn("<b>A+B</b> <b>a+b</b>", value)
        self.assertIn("&amp;", value)
