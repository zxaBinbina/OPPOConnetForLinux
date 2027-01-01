"""A small, explicit allow-list of local actions. Reply only after a user decision."""
from dataclasses import dataclass
import json
from pathlib import Path
import re

from assistant_files import safe_name
from assistant_models import ModelError
from assistant_web import external_url


def action(name, help_text, /, **args):
    return dict(type="function", function=dict(name=name, description=help_text,
        parameters=dict(type="object", properties={k: dict(type="string", description=v) for k, v in args.items()},
                        required=list(args), additionalProperties=False)))


TOOLS = [
    action("save_document", "请求用户在接收目录中保存一份新文档，不覆盖同名文件。",
           name="文件名，后缀 .txt 或 .md", body="完整的文档文字"),
    action("find_downloads", "请求用户在接收目录中查找文件名，用户可检查并决定是否提供结果。",
           query="要查找的名称片段"),
    action("read_webpage", "请求用户打开独立浏览页面并选择要提供的文字，不会自动读取或操作网页。",
           url="公开网页的完整 HTTPS 地址"),
    action("ask_user", "请用户回答问题。", question="需要向用户询问的问题"),
]
SCHEMAS = {item["function"]["name"]: set(item["function"]["parameters"]["required"]) for item in TOOLS}


@dataclass(frozen=True)
class Decision:
    call: str
    kind: str
    title: str
    detail: str
    value: str
    directory: Path | None = None

    def public(self):
        return dict(kind=self.kind, title=self.title, detail=self.detail, value=self.value)


def decisions(calls, directory):
    seen, result = set(), []
    for call in calls:
        name, key = call["name"], call["id"]
        if name not in SCHEMAS or key in seen or not re.fullmatch("[a-zA-Z0-9_.:-]{1,128}", key):
            raise ModelError("请求包含未授权或重复的工具，未执行任何操作")
        seen.add(key)
        try:
            args = json.loads(call["arguments"])
        except (ValueError, RecursionError):
            args = None
        if (not isinstance(args, dict) or set(args) != SCHEMAS[name]
                or any(not isinstance(s, str) or not s.strip() or "\x00" in s for s in args.values())):
            raise ModelError("工具参数无效，未执行任何操作")
        if name == "save_document":
            if not safe_name(args["name"], {".txt", ".md"}) or len(args["body"]) > 64000:
                raise ModelError("文档名或内容无效，未保存")
            result.append(Decision(key, name, "保存文档", str(directory / args["name"]), args["body"], directory))
        elif name == "find_downloads" and len(args["query"]) <= 128:
            result.append(Decision(key, name, "在接收目录中查找", str(directory), args["query"], directory))
        elif name == "ask_user" and len(args["question"]) <= 3000:
            result.append(Decision(key, name, "需要补充信息", "", args["question"]))
        elif name == "read_webpage" and (url := external_url(args["url"])):
            result.append(Decision(key, name, "查看网页", url.host(), url.toString()))
        else:
            raise ModelError("工具请求的内容无效")
    return result
