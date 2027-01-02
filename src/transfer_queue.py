"""Peer-bound desktop queue for native OShare transfers."""
import json
from pathlib import Path, PurePosixPath
import secrets
import time

from native_backend import ALBUM_DOWNLOAD as ALBUM, album_directory, save_private_json, valid_download_directory, validate_line
from phone_files import storage_path
from desktop_files import file_stamp
from phone_paste import binding

STATES = {
    "queued": "排队中", "waiting": "等待设备", "running": "正在传输", "confirming": "等待手机确认",
    "cancelling": "正在取消", "cancelled": "已取消", "done": "已完成", "failed": "失败",
    "rejected": "手机已拒绝", "no_space": "手机空间不足",
    "interrupted": "已中断", "timeout": "确认超时", "submitted": "已提交，未确认",
    "unverified": "未能验证手机传输证书",
}
CAST_DROP = "投放应用"
ACTIONS = {"下载": "get", "导入": "put", "编辑": "get", "回写": "put_edit", "预览": "get", ALBUM: "get_album"}
PUSH = {"导入": "push", "回写": "push_edit"}
ACTIVE = {"waiting", "running", "confirming", "cancelling"}
RETRYABLE = {"cancelled", "failed", "timeout", "interrupted", "no_space", "rejected", "unverified"}


def make_id():
    return str(10**18 + secrets.randbelow(8 * 10**18))


class TransferQueue:
    """One request per selected top-level item, with at most one in flight per peer.

    Private paths are kept out of QML. On restart an unfinished job requires a
    manual retry, so reconnecting never sends old documents in the background.
    """
    def __init__(self, owner):
        self.ui = owner
        self.path = owner.paths.config / "transfer-history.json"
        self.jobs = []
        self.activity = {}
        # Reviewed clipboard sources and foreground epochs are single-use.
        self._reviewed = {}
        self.failure_reported = False
        try:
            raw = json.loads(self.path.read_text())
            for job in raw if isinstance(raw, list) else []:
                if not self.valid_record(job):
                    continue
                if job["state"] in ACTIVE or job["state"] == "queued":
                    job["state"] = "interrupted"
                if job.get("saved") and "directory" not in job:
                    job["directory"] = str(owner.paths.downloads)
                self.jobs.append(job)
                if len(self.jobs) == 200:
                    break
        except (OSError, ValueError):
            pass
        self.publish(save=False)

    @staticmethod
    def valid_record(job):
        return (isinstance(job, dict)
                and all(isinstance(job.get(k), str) for k in (
                    "id", "action", "state", "path", "target", "device", "time", "name", "label"))
                and (job["action"] in ACTIONS or job["action"] == CAST_DROP) and job["state"] in STATES
                and type(job.get("folder", False)) is bool
                and type(job.get("guarded", False)) is bool and (not job.get("guarded") or job["action"] == "回写")
                and type(job.get("pasted", False)) is bool and (not job.get("pasted") or job["action"] == "导入")
                and (job["action"] != ALBUM or job.get("folder") and album_directory(job["target"]) == job["path"])
                and ("directory" not in job or valid_download_directory(job["directory"]))
                and len(job["id"]) == 19 and job["id"].isascii() and job["id"].isdigit()
                and all(type(job.get(k)) is int and 0 <= job[k] < 2**64 for k in ("total", "bytes"))
                and Path(job["path"]).is_absolute() and not {"", ".", ".."}.intersection([job["name"]])
                and Path(job["name"]).name == job["name"])

    def publish(self, save=True):
        if self._reviewed:
            pending = {j["id"] for j in self.jobs if j["state"] == "queued"}
            self._reviewed = {ident: binding for ident, binding in self._reviewed.items() if ident in pending}
        # Keep active work even if a large multi-selection fills the history.
        final = [job for job in self.jobs if job["state"] not in ACTIVE | {"queued"}]
        if len(final) > 200:
            discard = {job["id"] for job in final[200:]}
            self.jobs = [j for j in self.jobs if j["id"] not in discard]
        rows = []
        for job in self.jobs:
            state = job["state"]
            total, size = job["total"], job["bytes"]
            text = STATES[state]
            if state in ("running", "confirming", "done") and (total or size):
                text += "  " + self.ui.format_size(size)
                if state == "running" and total:
                    text += " / " + self.ui.format_size(total)
            rows.append(dict(id=job["id"], action=job["action"], name=job["name"], time=job["time"],
                             label=job["label"], state=state, status=text, is_dir=job.get("folder", False),
                             progress=min(1., size / total) if total else -1.,
                             cancel=state in {"queued", "running", "waiting", "confirming"},
                             retry=state in RETRYABLE and job["action"] != CAST_DROP
                                   and not job.get("guarded") and not job.get("pasted"),
                             saved=bool(job.get("saved")),
                             exportable=state == "done" and bool(job.get("savedStamp"))))
        self.ui.update(self.ui.transfersChanged, transfers=rows,
                       activeTransfers=sum(j["state"] in ACTIVE | {"queued"} for j in self.jobs))
        if not save:
            return
        try:
            self.save()
        except OSError:
            if not self.failure_reported:
                self.ui.toast.emit("无法保存传输记录，请检查配置目录")
                self.failure_reported = True

    def save(self):
        save_private_json(self.path, self.jobs)

    def add(self, action, paths, target="", *, device=None, folders=(), verify_adb=False, on_queued=None,
            buckets=None, edit_guard=None, reviewed=None):
        if not paths:
            return False
        if reviewed is not None and (action != "导入" or not target or set(paths) != set(reviewed)
                                     or len(paths) != len(reviewed)):
            raise ValueError("粘贴清单已改变，请重新选择")
        guarded = edit_guard is not None
        if guarded and (action != "回写" or len(paths) != 1 or not on_queued):
            raise ValueError("需要重新核对手机版本")
        if action not in ACTIONS or len(paths) > 200:
            raise ValueError("请分批选择文件，每次最多 200 项")
        if action == ALBUM:
            if not self.ui.albumDownloadReady or verify_adb or target or not buckets:
                raise ValueError("保存相册需要完整的文件传输服务")
            if (len(set(paths)) != len(paths) or any(not path or album_directory(buckets.get(path)) != path
                                                       for path in paths)):
                raise ValueError("相册目录无效，请进入相册选择图片")
            folders = set(paths)
        elif target:
            if ACTIONS[action] == "get":
                raise ValueError("下载路径无效")
            target = storage_path(target, root_allowed=action == "导入")
        if verify_adb and (ACTIONS[action] != "get" or len(paths) != 1
                           or folders and (action != "下载" or set(folders) != {paths[0]})):
            raise ValueError("请选择单个下载任务进行验证")
        single = verify_adb and not self.ui.fileReady
        if single and storage_path(paths[0]) != paths[0]:
            raise ValueError("传输路径无效")
        if action == "编辑":
            if not self.ui.uploadReady or len(paths) != 1 or not self.ui.canOpenFile(paths[0]):
                raise ValueError("无法回写此文件，请先下载副本")
            self.ui.active_file_device(upload=True)
        if action == "预览" and (len(paths) != 1 or not self.ui.preview_kind(paths[0])):
            raise ValueError("此文件类型暂不支持内置预览")
        if single:
            peer = self.ui.active_file_device(verified_download=True, verified_folder=bool(folders))
        elif action in PUSH:
            peer = self.ui.active_file_device(upload=True)
        else:
            peer = self.ui.active_file_device(album=True) if action == ALBUM else self.ui.active_file_device()
        peer = peer.casefold()
        if guarded and any(j["device"] == peer and j["state"] in ACTIVE | {"queued"} for j in self.jobs):
            raise ValueError("请等传输结束后重新核对")
        if device and peer != device:
            raise ValueError("设备已切换，请重新选择文件")
        if verify_adb:
            if (not single and not self.ui.peer_file_ready(peer)) or any(
                    j["device"] == peer and j["state"] in ACTIVE | {"queued"} for j in self.jobs):
                raise ValueError("请等当前设备的传输结束后再验证")
        stamp = time.strftime("%m-%d %H:%M")
        jobs = []
        rows = {row.get("path"): row for row in getattr(self.ui, "files", [])} if action in ("下载", ALBUM) else {}
        for name in paths:
            name = validate_line(str(name))
            if not Path(name).is_absolute() or not PurePosixPath(name).name or ".." in PurePosixPath(name).parts:
                raise ValueError("传输路径无效")
            if action in PUSH and (Path(name).is_symlink() or not (
                    Path(name).is_file() or action == "导入" and Path(name).is_dir())):
                raise ValueError("本地文件已移动或不可用")
            # A queued write reads this copy when it starts. Multiple saves
            # before that point need only one more upload of its latest bytes.
            if action == "回写" and any(
                    j["action"] == action and j["state"] == "queued" and j["device"] == peer
                    and j["path"] == name and j["target"] == target for j in self.jobs):
                continue
            jobs.append(dict(id=make_id(), action=action, name=PurePosixPath(name).name,
                             device=peer, label=self.ui.deviceName, time=stamp, path=name,
                             target=buckets[name] if action == ALBUM else target, state="queued",
                             folder=name in folders, bytes=0, total=0))
            if name in rows:
                jobs[-1]["remoteDate"] = rows[name].get("modified", "")
                jobs[-1]["remoteTime"] = rows[name].get("mtime", 0)
                if action == ALBUM:
                    jobs[-1]["photoCount"] = rows[name].get("photoCount", -1)
            if guarded:
                jobs[-1]["guarded"] = True
            if reviewed is not None:
                if binding(Path(name), self.ui._selection) != reviewed[name]:
                    raise ValueError("文件已变化，请重新粘贴")
                jobs[-1].update(pasted=True, folder=reviewed[name]["upload_folder"])
        if jobs:
            if reviewed is not None:
                self._reviewed.update((j["id"], reviewed[j["path"]]) for j in jobs)
            self.jobs[0:0] = reversed(jobs)
            if on_queued:
                # Report the IDs before tick can synchronously fail a command.
                on_queued([job["id"] for job in jobs])
            # A single explicit retry may consult paired wireless debugging.
            # Never persist this choice or attach it to a subsequent request.
            self.tick(force=True, verify_id=jobs[0]["id"] if verify_adb else None,
                      edit=(jobs[0]["id"], edit_guard) if guarded else None)
        return True

    def cast_drop(self, device, instance, epoch, point, files):
        """This gesture expires with its window. Never queue up an old drop for retry."""
        try:
            self.app_drop(device,instance,epoch,files,point=point)
            return "已请求投放，请查看手机端提示和传输记录"
        except ValueError as error:
            return str(error)

    def app_drop(self, device, instance, epoch, files, *, point=None):
        if self.ui.active_file_device(upload=True).casefold() != device or self.ui._selection != epoch:
            raise ValueError("设备已切换")
        if any(j["device"] == device and j["state"] in ACTIVE | {"queued"} for j in self.jobs):
            raise ValueError("请等当前传输结束后重新拖入")
        ident = make_id()
        msg = dict(id=ident, device=device, selection=epoch, instance=instance, files=files, **(point or {}))
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        verb = "kms_drop " if point is None else "cast_drop "
        if len(data.encode()) > 32768 or not self.ui.command(verb + data):
            raise ValueError("未能提交投放请求")
        path = files[0]["path"]
        self.jobs.insert(0, dict(id=ident, action=CAST_DROP, name=Path(path).name, path=path, target="",
                                 device=device, label=self.ui.deviceName, time=time.strftime("%m-%d %H:%M"),
                                 state="waiting", folder=False, bytes=0, total=sum(i["size"] for i in files)))
        self.activity[ident] = time.monotonic()
        self.publish()
        return ident

    def pending_writes(self, device):
        return {j["target"] for j in self.jobs if j["device"] == device
                and j["action"] == "回写" and j["state"] in ACTIVE | {"queued"}}

    def tick(self, *, force=False, verify_id=None, edit=None):
        now = time.monotonic()
        dirty = force
        busy = set()
        for j in self.jobs:
            if j["state"] not in ACTIVE:
                continue
            ident = j["id"]
            filename = f"transfer-{ident}.json"
            report = self.ui.paths.read_json(filename)
            if (isinstance(report, dict) and report.get("id") == ident
                    and str(report.get("device", "")).casefold() == j["device"]
                    and isinstance(report.get("state"), str)
                    and report["state"] in ACTIVE | RETRYABLE | {"done"}
                    and all(type(report.get(k)) is int and 0 <= report[k] < 2**64 for k in ("bytes", "total"))):
                if j["state"] != "cancelling" or report["state"] not in ACTIVE:
                    for key in ("state", "bytes", "total"):
                        if j[key] != report[key]:
                            dirty = True
                            self.activity[ident] = now
                            j[key] = report[key]
                if j["state"] not in ACTIVE:
                    self.activity.pop(ident, None)
                    (self.ui.paths.runtime / filename).unlink(missing_ok=True)
                    saved = report.get("saved")
                    if (j["state"] == "done" and isinstance(saved, str) and Path(saved).name == saved
                            and saved not in ("", ".", "..") and "\0" not in saved):
                        j["saved"] = saved
                        j["directory"] = str(self.ui.paths.downloads)
                        if j["action"] in ("下载", "预览", "编辑", ALBUM):
                            j["savedStamp"] = file_stamp(self.local_file(j, allow_folder=True))
                    self.ui.transfer_finished(j)
                    continue
            if now - self.activity.get(ident, now) > (8 if j["state"] == "cancelling" else 120):
                self._cancel(j)
                j["state"] = "timeout"
                self.activity.pop(ident, None)
                self.ui.transfer_finished(j)
                dirty = True
            else:
                busy.add(j["device"])
        for j in reversed(self.jobs):
            if j["state"] != "queued":
                continue
            source = self._reviewed.get(j["id"])
            if j.get("pasted") and (not source or source["selection"] != self.ui._selection
                                    or j["device"] != self.ui._active_device):
                j["state"] = "interrupted"
                self.ui.transfer_finished(j)
                dirty = True
                continue
            if j.get("guarded") and (not edit or j["id"] != edit[0] or j["device"] in busy
                                     or not self.ui.peer_upload_ready(j["device"])):
                j["state"] = "interrupted"
                self.ui.transfer_finished(j)
                dirty = True
                continue
            if j["device"] in busy:
                continue
            operation = ACTIONS[j["action"]]
            if j["action"] == ALBUM and not self.ui.peer_album_ready(j["device"]):
                j["state"] = "interrupted"
                self.ui.transfer_finished(j)
                dirty = True
                continue
            if j["id"] != verify_id and not self.ui.peer_file_ready(j["device"]):
                if j["action"] not in PUSH or not self.ui.peer_upload_ready(j["device"]):
                    continue
                operation = PUSH[j["action"]]
            req = dict(id=j["id"], device=j["device"], op=operation, path=j["path"], target=j["target"])
            if source:
                try:
                    if (self.ui.active_file_device(upload=True).casefold() != j["device"]
                            or binding(Path(j["path"]), self.ui._selection) != source):
                        raise ValueError()
                except (ValueError, OSError, RuntimeError):
                    j["state"] = "interrupted"
                    self.ui.transfer_finished(j)
                    self.ui.toast.emit("设备或电脑文件已变化，请重新粘贴")
                    dirty = True
                    continue
                req["source_guard"] = source
            if j.get("guarded") and edit[1]:
                req["edit_guard"] = edit[1]
            if j["id"] == verify_id:
                req["verify_adb"] = True
            if j.get("folder") and j["action"] in ("下载", ALBUM):
                req["folder"] = True
            if self.ui.command("transfer " + json.dumps(req, ensure_ascii=False, separators=(",", ":"))):
                j["state"] = "waiting"
                busy.add(j["device"])
                self.activity[j["id"]] = now
            else:
                j["state"] = "failed"
                self.ui.transfer_finished(j)
            dirty = True
        if dirty:
            self.publish()

    def _cancel(self, job):
        prefix = f"peer {job['device']} " if self.ui.multiDevice else ""
        return self.ui.command(prefix + "cancel_transfer " + job["id"])

    def interrupt(self, peer=None):
        self._interrupt(lambda j: peer is None or j["device"] == peer)

    def disconnect_unavailable(self, full, upload, verified):
        def missing(j):
            if j["action"] == ALBUM:
                return not self.ui.peer_album_ready(j["device"])
            if j["device"] in full:
                return False
            if j["action"] in PUSH or j["action"] == CAST_DROP:
                return j["device"] not in upload
            # Only an already dispatched single download can still have a
            # valid one-time confirmation. Never promote a queued download.
            return j["state"] == "queued" or j["device"] not in verified
        self._interrupt(missing)

    def _interrupt(self, matches):
        changed = False
        for j in self.jobs:
            if j["state"] in ACTIVE | {"queued"} and matches(j):
                j["state"] = "interrupted"
                self.activity.pop(j["id"], None)
                # Release outstanding drag acknowledgements and pending edit
                # launches even if the daemon never produces a final report.
                self.ui.transfer_finished(j)
                changed = True
        if changed:
            self.publish()

    def local_file(self, job, *, allow_folder=False):
        name = job.get("saved")
        if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\0" in name:
            return None
        directory = job.get("directory", str(self.ui.paths.downloads))
        if not valid_download_directory(directory):
            return None
        path = Path(directory) / name
        return path if not path.is_symlink() and (path.is_file() or allow_folder and path.is_dir()) else None

    def lookup(self, remote_path):
        for job in self.jobs:
            if job["device"] == self.ui._active_device and job["path"] == remote_path and job["state"] == "done":
                path = self.local_file(job)
                if path:
                    return path
        return None

    def act(self, ident, action):
        if action == "clear":
            self.jobs = [j for j in self.jobs if j["state"] in ACTIVE | {"queued"}]
            self.publish()
            return
        j = next((job for job in self.jobs if job["id"] == ident), None)
        if not j:
            return
        if action == "cancel":
            if j["state"] == "queued":
                j["state"] = "cancelled"
                self.ui.transfer_finished(j)
            elif j["state"] in ACTIVE and self._cancel(j):
                j["state"] = "cancelling"
                self.activity[ident] = time.monotonic()
            self.publish()
        if action in ("retry", "verify") and j["state"] in RETRYABLE and j["action"] != CAST_DROP:
            if j.get("pasted"):
                raise ValueError("请在文件管理中重新粘贴并确认")
            if j.get("guarded"):
                raise ValueError("请在文件管理中重新核对手机版本")
            if j["action"] == ALBUM:
                if action != "retry" or not self.ui.peer_album_ready(j["device"]):
                    raise ValueError("请先恢复原设备的完整传输服务")
                self.add(ALBUM, [j["path"]], device=j["device"], buckets={j["path"]: j["target"]})
                return
            single = (action == "verify" and self.ui.verifiedDownloadReady
                      and ACTIONS[j["action"]] == "get" and (not j.get("folder") or self.ui.verifiedFolderReady))
            if action == "verify" and (not single and j["state"] != "unverified"
                                       or PurePosixPath(j["path"]).name != j["name"]):
                raise ValueError("请重新选择下载项目进行验证")
            ready = self.ui.peer_upload_ready if j["action"] in PUSH else self.ui.peer_file_ready
            if j["device"] != self.ui._active_device or not (single or ready(j["device"])):
                raise ValueError("请先连接并选中原来的设备")
            if j["action"] == "编辑":
                self.ui.queue_edit(j["path"], verify=action == "verify")
                return
            self.add(j["action"], [j["path"]], j["target"], device=j["device"], verify_adb=action == "verify",
                     folders={j["path"]} if j.get("folder") else ())
