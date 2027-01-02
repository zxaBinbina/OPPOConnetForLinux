"""QVideoSink -> QPainter fallback for Qt Quick's software scene graph."""
from PySide6.QtCore import Qt, QTimer, QRectF, Property, Signal
from PySide6.QtGui import QImage, QTransform, QPainter
from PySide6.QtQuick import QQuickPaintedItem


class VideoSurface(QQuickPaintedItem):
    """Sample the most recent frame. Never queue decoded frames on the UI thread."""
    changed = Signal()

    def __init__(self, parent=None):
        # Register PySide's QVideoSink wrapper before QML constructs the
        # source binding. Importing here keeps multimedia an optional module
        # for the rest of the client.
        from PySide6.QtMultimedia import QVideoSink
        super().__init__(parent)
        self._sink_type = QVideoSink
        self._sink = None
        self._image = QImage()
        self._stamp = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._sample)
        self.visibleChanged.connect(self._sync)
        self.windowChanged.connect(self._sync)

    def _set_source(self, value):
        if value is not None and not isinstance(value, self._sink_type):
            value = value.findChild(self._sink_type)
        self._sink = value
        self._stamp = None
        self._image = QImage()
        self._sync()
        self.update()
        self.changed.emit()

    source = Property("QObject*", lambda self: self._sink, _set_source, notify=changed)

    def _sync(self, *_):
        if self.window() and self.isVisible() and self._sink is not None:
            self._timer.start(33)
        else:
            self._timer.stop()

    def _sample(self):
        try:
            frame = self._sink.videoFrame()
        except (RuntimeError, AttributeError):
            self._timer.stop()
            return
        if not frame.isValid():
            return
        stamp = frame.startTime(), frame.endTime(), frame.rotation(), frame.mirrored()
        if stamp[0] >= 0 and stamp == self._stamp:
            return
        self._stamp = stamp
        image = frame.toImage()
        if not image.isNull():
            if frame.rotation().value:
                image = image.transformed(QTransform().rotate(frame.rotation().value))
            if frame.mirrored():
                image = image.flipped(Qt.Orientation.Horizontal)
            self._image = image
            self.update()

    def paint(self, painter):
        if self._image.isNull():
            return
        painter.fillRect(self.boundingRect(), Qt.GlobalColor.black)
        target = self._image.size().scaled(self.size().toSize(), Qt.AspectRatioMode.KeepAspectRatio)
        rect = QRectF(0, 0, target.width(), target.height())
        rect.moveCenter(self.boundingRect().center())
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(rect, self._image)
