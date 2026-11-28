from PySide6.QtCore import QObject, QRunnable, QRect, QTimer, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QProgressBar


class TaskSignals(QObject):
    finished = Signal(object, object)
    progress = Signal(str, int)


class BackgroundTask(QRunnable):
    def __init__(self, operation, *, report_progress=False):
        super().__init__()
        self.operation = operation
        self.signals = TaskSignals()
        self.report_progress = report_progress

    def run(self):
        try:
            if self.report_progress:
                result = self.operation(report=self.signals.progress.emit)
            else:
                result = self.operation()
        except Exception as error:
            self.signals.finished.emit(None, str(error) or type(error).__name__)
        else:
            self.signals.finished.emit(result, None)


class LoadingProgressBar(QProgressBar):
    def __init__(self, caption):
        super().__init__()
        self.setRange(0, 0)
        self.setTextVisible(False)
        self.setAccessibleName(caption)
        self.setFixedSize(114, 13)
        self.offset = 0
        self.animation = QTimer(self)
        self.animation.setInterval(40)
        self.animation.timeout.connect(self.advance_animation)

    def showEvent(self, event):
        super().showEvent(event)
        self.animation.start()

    def hideEvent(self, event):
        self.animation.stop()
        super().hideEvent(event)

    def advance_animation(self):
        if self.maximum() == 0:
            self.offset += 4
            self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor("#79505a"))
            track = self.rect().adjusted(1, 1, -1, -1)
            painter.fillRect(track, QColor("#303640"))
            painter.setClipRect(track)
            if self.maximum() == 0:
                width = track.width() // 3
                left = track.left() + self.offset % (track.width() + width) - width
            else:
                width = round(track.width() * max(self.value(), 0) / self.maximum())
                left = track.left()
            painter.fillRect(QRect(left, track.top(), width, track.height()), QColor("#e37584"))


def busy_bar(caption):
    return LoadingProgressBar(caption)
