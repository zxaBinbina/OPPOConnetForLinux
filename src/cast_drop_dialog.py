"""Review an explicit drop on a live phone image. Never reuse a gesture."""
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget,
                               QPushButton, QSpinBox, QVBoxLayout)

import cast_drop


class DropDialog(QDialog):
    def __init__(self, viewer, owner, files, location):
        super().__init__(viewer)
        self.viewer = viewer
        self.owner, self.files = owner, files
        self.location = location
        self.request = None
        self.setWindowTitle("从电脑发送文件")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(460, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(QLabel(f"发送到当前投屏设备 · {len(files)} 项"))
        items = QListWidget(self)
        items.addItems([Path(i["path"]).name + ("  ·  文件夹" if i["folder"] else "") for i in files])
        layout.addWidget(items, 1)
        self.note = QLabel(self)
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("取消")
        cancel.setDefault(True)
        buttons.rejected.connect(self.reject)
        if owner["cast"] and cast_drop.app_supported(files):
            self.note.setText("投放到手机当前应用前，请核对手机屏幕尺寸。下方默认使用视频尺寸，画面缩放时需改成手机当前分辨率。请保持接收应用在前台。")
            dimensions = QHBoxLayout()
            dimensions.addWidget(QLabel("手机屏幕像素"))
            self.width_box, self.height_box = QSpinBox(self), QSpinBox(self)
            for control, value in zip((self.width_box, self.height_box), location[2:4]):
                control.setRange(128, 16384)
                control.setValue(value)
            dimensions.addWidget(self.width_box)
            dimensions.addWidget(QLabel("×"))
            dimensions.addWidget(self.height_box)
            layout.addLayout(dimensions)
            self._button(buttons, "投放到应用", "app")
        else:
            self.note.setText("仅发送到手机接收目录。普通整屏投屏可向支持的应用投放最多 16 个文件，合计小于 2 GiB。")
        self._button(buttons, "发送到接收目录", "inbox")
        layout.addWidget(buttons)
        self.guard = QTimer(self)
        self.guard.timeout.connect(self.check)
        self.guard.start(300)
        self.expiry = QTimer(self)
        self.expiry.setSingleShot(True)
        self.expiry.timeout.connect(self.reject)
        self.expiry.start(30000)

    def _button(self, box, label, mode):
        button = QPushButton(label)
        button.setAutoDefault(False)
        button.setObjectName("drop-" + mode)
        button.clicked.connect(lambda: self.submit(mode))
        box.addButton(button, QDialogButtonBox.ButtonRole.ActionRole)

    def check(self):
        canvas = self.viewer.canvas
        canvas._read_rotation()
        if (canvas.covered or canvas.image is None or not self.viewer.isVisible() or self.viewer.isMinimized()
                or canvas.device_rotation != self.location[4] or
                cast_drop.owner(canvas.paths, canvas.cid, canvas.instance) != self.owner):
            self.reject()
            return False
        return True

    def submit(self, action):
        if not self.check():
            return
        request = dict(owner=self.owner, files=self.files, action=action)
        if action == "app":
            try:
                request["point"] = cast_drop.point(*self.location[:4], self.width_box.value(),
                                                   self.height_box.value(), self.location[4])
            except ValueError as error:
                self.note.setText(str(error))
                return
        self.request = request
        self.accept()
