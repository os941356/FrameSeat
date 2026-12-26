"""Second video output for the shared capture and frame-generation session."""
import ctypes
from ctypes import wintypes

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QLabel, QStackedLayout, QWidget


class VideoSurface(QWidget):
    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_PaintOnScreen)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEngine(self):
        return None

    def paintEvent(self, event):
        pass  # The shared renderer presents directly to this HWND.


class MirrorView(QWidget):
    def __init__(self, hdr, gl, screen):
        super().__init__()
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle('FrameSeat 第二畫面')
        self.setScreen(screen)
        area = screen.availableGeometry()
        self.resize(area.width() * 2 // 3, area.height() * 2 // 3)
        self.move(area.center() - self.rect().center())

        self.hdr = hdr
        self.gl = gl
        self.gl.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.surface = VideoSurface()
        self.message = QLabel('等待遊戲影像…')
        self.message.setAlignment(Qt.AlignCenter)
        self.stack = QStackedLayout(self)
        for widget in (self.message, self.surface, self.gl):
            self.stack.addWidget(widget)
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self.update_output)
        self.timer.start()

    def update_output(self):
        if not self.hdr.isVisible():
            self.stack.setCurrentWidget(self.gl)
            return
        renderer = self.hdr.renderer
        if renderer is None:
            self.message.setText(self.hdr.problem or '等待遊戲影像…')
            self.stack.setCurrentWidget(self.message)
            return
        self.stack.setCurrentWidget(self.surface)
        hwnd = int(self.surface.winId())
        rect = wintypes.RECT()
        if ctypes.windll.user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            try:
                renderer.set_mirror(hwnd, max(1, rect.right), max(1, rect.bottom))
            except RuntimeError as error:
                self.message.setText(f'第二畫面無法顯示：{error}')
                self.stack.setCurrentWidget(self.message)
                renderer.set_mirror(0, 0, 0)

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def mouseDoubleClickEvent(self, event):
        self.toggle_fullscreen()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_F11:
            self.toggle_fullscreen()
        elif event.key() == Qt.Key_F9:
            self.close()
        elif event.key() == Qt.Key_Escape:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.close()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        self.timer.stop()
        if self.hdr.renderer:
            self.hdr.renderer.set_mirror(0, 0, 0)
        if self.gl.isValid():
            self.gl.makeCurrent()
            self.gl.cleanup_nvc()
            self.gl.doneCurrent()
        super().closeEvent(event)
