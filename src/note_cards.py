"""Plain-text search snippets and attachment descriptors for OWork."""
from datetime import datetime
import html
from pathlib import Path
import re
from urllib.parse import quote

from search_files import valid_name

WEB = "TYPE_WEB_CARD"
LABELS = {"TYPE_FILE_CARD": "文件", "TYPE_VIDEO_CARD": "视频", "TYPE_EXTERNAL_AUDIO": "音频",
          "TYPE_SPEECH_AUDIO": "录音", "TYPE_SPEECH_LRC": "录音文字",
          "TYPE_IDENTIFY_VOICE": "录音", "TYPE_IDENTIFY_VOICE_LRC": "录音文字", WEB: "网页"}


def text(value):
    if not isinstance(value, str):
        return ""
    plain = re.sub(r"<[^>]{1,256}>", "", value[:4096])
    return html.unescape(plain).replace("\x00", "").strip()


def field(record, name):
    fields = record.get("highlightFields")
    values = fields.get(name) if isinstance(fields, dict) else None
    return values[0][:65536] if isinstance(values, list) and values and isinstance(values[0], str) else ""


def web_info(record):
    markup = field(record, "fileContent")

    def extract(pattern):
        found = re.search(pattern, markup, re.S | re.I)
        return text(found[1]) if found else ""

    return (extract(r"<title>(.*?)</title>"), extract(r"<content>(.*?)</content>"),
            extract(r"""<a\s+href=["']([^"']+)["']"""))


def size_number(value):
    if value is None or value == "":
        return -1
    if (type(value) not in (str, int) or not re.fullmatch("[0-9]{1,19}", str(value))
            or int(value) > (1 << 63) - 1):
        raise ValueError("附件大小无效")
    return int(value)


def size_text(value):
    if value < 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def date_text(value):
    try:
        stamp = int(value)
        if stamp <= 0:
            return ""
        return datetime.fromtimestamp(stamp / 1000 if stamp > 10**11 else stamp).strftime("%Y-%m-%d")
    except (OSError, ValueError, TypeError, OverflowError):
        return ""


def resource_path(source):
    if not isinstance(source, str) or not source or len(source) > 2048:
        raise ValueError("附件编号无效")
    parts = source.removeprefix("/").split("/")
    if any(item in ("", ".", "..") or "\\" in item or not item.isprintable() for item in parts):
        raise ValueError("附件编号无效")
    return "/".join(quote(item, safe="") for item in parts)


def attachment(record):
    extra = record["dataTypeExtra"]
    name = extra.get("fileName")
    card = extra.get("attachmentTypeStr") == WEB
    if card and not name:
        name = "网页卡片.txt"
    if not isinstance(name, str) or "\\" in name:
        raise ValueError("附件路径无效")
    valid_name(name)
    if card and Path(name).suffix.casefold() != ".txt":
        name += ".txt"
    if len(name.encode()) > 240:
        raise ValueError("附件名称过长")
    if card:
        title, body, url = web_info(record)
        if not any((title, body, url)):
            raise ValueError("附件网页卡片内容为空")
        # Keep the original three-field format, as inert UTF-8 text. The link
        # never becomes a network request or an executable desktop shortcut.
        content = (f"<title>{html.escape(title)}</title>\n<content>{html.escape(body)}</content>\n"
                   f"<url>{html.escape(url)}</url>").encode()
        return name, "", len(content), content
    return name, resource_path(extra.get("url")), size_number(extra.get("fileSize")), None


def _id(value):
    if type(value) in (int, str) and 0 < len(str(value)) <= 512 and str(value).strip():
        return str(value)
    return ""


def identity(record, kind):
    if not isinstance(record, dict) or not isinstance(record.get("note"), dict):
        return None
    record_id = _id(record["note"].get("recordId"))
    if not record_id:
        return None
    if kind == "notes":
        return "note", record_id
    extra = record.get("dataTypeExtra")
    if not isinstance(extra, dict):
        return None
    identifier = _id(extra.get("attachmentId"))
    if identifier:
        return "attachment", identifier
    # Older replies may omit attachmentId. Do not merge unrelated notes.
    return "legacy", record_id, text(extra.get("url")), text(extra.get("fileName")), field(record, "fileContent")[:512]


def summary(record, kind):
    if not identity(record, kind):
        return None
    note = record["note"]
    title, body = text(note.get("rawTitle")), text(note.get("rawText"))
    date = date_text(note.get("updateTime"))
    if kind == "notes":
        name = text(field(record, "rawTitle")) or title
        detail = text(field(record, "rawText")) or body
        return dict(name=name or detail.split("\n")[0] or "无标题便签",
                    detail=detail if name else detail.partition("\n")[2], meta=date, downloadable=False)
    extra = record["dataTypeExtra"]
    tag = extra.get("attachmentTypeStr")
    tag = tag if isinstance(tag, str) else ""
    label = LABELS.get(tag, "附件")
    snippet = ""
    name = text(extra.get("fileName")) or "便签附件"
    if tag == WEB:
        web_title, description, url = web_info(record)
        name = web_title or description or url or name
        snippet = description if web_title else ""
    else:
        content = field(record, "fileContent")
        match = re.search("<em>(.*?)</em>", content, re.S)
        if match and text(match[1]) != name:
            snippet = text(match[1])
    try:
        filename, _, size, _ = attachment(record)
    except (ValueError, TypeError):
        filename, size = "", -1
    meta = [label, size_text(size), date_text(extra.get("createTime")) or date, snippet]
    return dict(name=name, detail=title or body.split("\n")[0] or "无标题便签",
                downloadable=bool(filename), meta="  ·  ".join(item for item in meta if item),
                fileName=filename)


def highlighted(value, term):
    """Only our own emphasis delimiters can reach the Qt styled text parser."""
    value = " ".join(value.split())
    if not term:
        return html.escape(value)
    pieces = re.split("(" + re.escape(term) + ")", value, flags=re.IGNORECASE)
    return "".join("<b>" + html.escape(part) + "</b>" if i % 2 else html.escape(part)
                   for i, part in enumerate(pieces))
