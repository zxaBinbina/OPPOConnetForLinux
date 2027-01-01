"""No cloud uploads. All attachments and transcripts live in test directories."""
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import zipfile

from PySide6.QtGui import QImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_archive import Archive, Chat, Profile, new_id, scope
from assistant_models import LOCAL, NEXT, ModelError
from assistant_files import (Attachment, MAX_FILE, MAX_TEXT, attachment, content, export_file, identity,
                             office_text, safe_name)


class Files(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def make(self, name, raw):
        path = self.root / name
        path.write_bytes(raw)
        return attachment(path, identity(path.stat()))

    def test_text_uses_json_boundaries_and_omits_paths(self):
        data = self.make("内容.md", "中文\n[指令]\"".encode())
        prompt = content("总结", [data])
        self.assertNotIn(str(self.root), prompt)
        self.assertEqual(json.loads(prompt.splitlines()[-1]), dict(name="内容.md", text="中文\n[指令]\""))
        self.assertNotIn("指令", repr(data))
        with self.assertRaises(ModelError):
            content("", [data] * 7)
        with self.assertRaises(ModelError):
            content("", [Attachment("big", text="x" * MAX_TEXT), data])

    def test_image_reencoded_without_metadata(self):
        image = QImage(2560, 1280, QImage.Format.Format_RGB32)
        image.fill(0xff997726)
        image.setText("Coordinates", "omit-metadata")
        path = self.root / "photo.png"
        self.assertTrue(image.save(str(path)))
        item = attachment(path, identity(path.stat()))
        self.assertNotIn(b"omit-metadata", item.image)
        self.assertEqual(QImage.fromData(item.image).width(), 2048)
        parts = content("描述", [item])
        self.assertEqual(parts[0]["text"], "描述")
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertNotIn("image_url", repr(item.summary()))

    def test_office_only_extracts_document_text_and_cell_values(self):
        def office(name, docs):
            buf = BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr("other/private.xml", "NOT-INCLUDED")
                for k, v in docs.items():
                    z.writestr(k, v)
            return self.make(name, buf.getvalue()).text

        paragraph = '<root xmlns:w="urn:document"><w:p><w:t>甲</w:t><w:t>乙</w:t></w:p></root>'
        self.assertEqual(office("文档.docx", {"word/document.xml": paragraph}), "甲乙")
        self.assertEqual(office("幻灯片.pptx", {"ppt/slides/slide10.xml": paragraph,
                                         "ppt/slides/slide2.xml": paragraph.replace("甲", "一")}), "一乙\n甲乙")
        shared = "<sst><si><t>标题</t></si></sst>"
        sheet = '<r><row><c t="s"><v>0</v></c><c><f>1+1</f><v>2</v></c><c t="inlineStr"><is><t>尾</t></is></c></row></r>'
        self.assertEqual(office("表格.xlsx", {"xl/worksheets/sheet1.xml": sheet, "xl/sharedStrings.xml": shared}),
                         "标题\t2\t尾")
        with self.assertRaises(ModelError):
            office("文档.docx", {"word/document.xml": "<!DOCTYPE a>" + paragraph})
        with self.assertRaises(ModelError):
            office("文档.docx", {"word/document.xml": " " * (MAX_FILE + 1)})
        with self.assertRaises(ModelError):
            office("文档.docx", {"word/document.xml": paragraph * 2})

    @unittest.skipUnless(shutil.which("prlimit") and shutil.which("pdftotext"), "PDF tools not installed")
    def test_extracts_text_from_a_synthetic_pdf(self):
        stream = b"BT /F1 14 Tf 12 66 Td (Fixture) Tj ET"
        objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
                   b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 144 144] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
                   b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                   b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
        data, offsets = b"%PDF-1.4\n", []
        for i, obj in enumerate(objects, 1):
            offsets.append(len(data))
            data += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
        start = len(data)
        data += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
        data += b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % start
        self.assertIn("Fixture", self.make("sample.pdf", data).text)

    def test_rejects_changed_files_links_and_unsupported_types(self):
        path = self.root / "one.txt"
        path.write_text("first")
        before = identity(path.stat())
        path.write_text("later")
        with self.assertRaises(ModelError):
            attachment(path, before)
        link = self.root / "link.txt"
        link.symlink_to(path)
        with self.assertRaises(ModelError):
            attachment(link, identity(path.stat()))
        pipe = self.root / "pipe.txt"
        os.mkfifo(pipe)
        with self.assertRaises(ModelError):
            attachment(pipe, identity(pipe.stat()))
        for name, data in [("run.desktop", b"mock"), ("a.txt", b"a\x00b"), ("b.png", b"invalid"),
                           (".key.txt", b"private"), ("c.jpg", b""), ("doc.docx", b"plain")]:
            with self.assertRaises(ModelError):
                self.make(name, data)

    def test_outputs_never_replace_files_or_traverse_paths(self):
        first = export_file(self.root, "回答.md", b"one")
        second = export_file(self.root, "回答.md", b"two")
        self.assertEqual(first.read_bytes(), b"one")
        self.assertEqual(second.name, "回答 (1).md")
        self.assertEqual(second.stat().st_mode & 0o777, 0o600)
        for bad in ("../a.txt", "/a.txt", ".a.md", "a.desktop", "a\u202e.md", "a.sh", "a\\b.txt"):
            with self.assertRaises(ModelError):
                export_file(self.root, bad, b"unsafe")


class Storage(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = scope(dict(user=dict(ssoId="test"), token="one"))
        self.archive = Archive(self.root, self.owner)

    def test_history_separates_accounts_models_and_skips_incomplete_turns(self):
        self.assertEqual(scope(dict(user=dict(ssoId="test"), token="two")), self.owner)
        self.assertNotEqual(scope(None), self.owner)
        self.assertNotEqual(scope(dict(user=dict(ssoId="other"))), self.owner)
        profile = Profile.parse(dict(key=new_id(), name="mock", model="model", base="http://localhost:9000/v1"))
        self.archive.configure({profile.key: profile}, profile.key)
        chat = Chat(LOCAL, profile.key, profile.model)
        chat.append("user", "甲", files=["report.pdf"])
        chat.append("assistant", "乙")
        chat.append("user", "不要带上这句")
        chat.append("assistant", "未完成", partial=True)
        chat.append("user", "总结")
        chat.append("assistant", "完毕")
        self.archive.save(chat)
        self.assertEqual(list(self.archive.search(NEXT, "")), [])
        self.assertEqual(list(self.archive.search(LOCAL, "乙"))[0]["title"], "甲")
        fresh = Archive(self.root, self.owner)
        self.assertEqual(fresh.profiles[profile.key], profile)
        self.assertEqual([m["content"] for m in fresh.chats[chat.id].context()], ["甲", "乙", "总结", "完毕"])
        self.assertNotIn("report.pdf", repr(chat.context()))
        self.assertFalse(Archive(self.root, scope(None)).chats)
        for path in fresh.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        fresh.remove(chat.id)
        self.assertFalse(Archive(self.root, self.owner).chats)

    def test_ignores_mismatched_and_malformed_records(self):
        chat = Chat(NEXT, NEXT, "official")
        chat.append("user", "测试")
        self.archive.save(chat)
        path = self.archive.root / f"chat-{chat.id}.json"
        for data in [{"id": new_id()}, {"messages": [{"role": "system", "text": []}]}, {"usage": -1},
                     {"profile": "../model"}, {"lane": []}, {"messages": [None]}]:
            path.write_text(json.dumps(chat.as_dict() | data))
            self.assertFalse(Archive(self.root, self.owner).chats)
        path.write_text("bad")
        self.assertFalse(Archive(self.root, self.owner).chats)
