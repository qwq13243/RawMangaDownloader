import sys
import re
from PySide6.QtWidgets import QWidget, QVBoxLayout, QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QApplication
from PySide6.QtGui import QPixmap, Qt, QWheelEvent, QMouseEvent, QKeyEvent, QPainter
from PySide6.QtCore import Signal, QPoint
from PySide6.QtCore import Signal, QPoint, QTimer


def natural_sort_key(s):
    return[int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]

class ReaderView(QGraphicsView):
    click_left = Signal()
    click_right = Signal()

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        # 增加平滑缩放和抗锯齿渲染
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.click_pos = QPoint()

    def wheelEvent(self, event: QWheelEvent):
        if event.angleDelta().y() > 0:
            self.scale(1.15, 1.15)
        else:
            self.scale(1 / 1.15, 1 / 1.15)

    def mousePressEvent(self, event: QMouseEvent):
        self.click_pos = event.pos()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        super().mouseReleaseEvent(event)
        if (event.pos() - self.click_pos).manhattanLength() < 5:
            if event.button() == Qt.LeftButton:
                self.click_left.emit()
            elif event.button() == Qt.RightButton:
                self.click_right.emit()

class MangaReader(QWidget):
    finished_reading = Signal()

    def __init__(self, images, parent=None):
        super().__init__(parent)
        self.setWindowFlag(Qt.Window) # 确保作为独立窗口浮动
        self.images = sorted(images, key=natural_sort_key)
        self.current_index = 0
        
        self.setWindowTitle("内置阅读器")
        
        self.scene = QGraphicsScene(self)
        self.view = ReaderView(self.scene, self)
        self.view.click_left.connect(self.next_page)
        self.view.click_right.connect(self.prev_page)
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        
        self.pixmap_item = QGraphicsPixmapItem()
        # 图元本身设置平滑转换，避免低分辨率模糊
        self.pixmap_item.setTransformationMode(Qt.SmoothTransformation)
        self.scene.addItem(self.pixmap_item)
        
        self.load_image()

    def load_image(self):
        if 0 <= self.current_index < len(self.images):
            pixmap = QPixmap(self.images[self.current_index])
            self.pixmap_item.setPixmap(pixmap)
            self.scene.setSceneRect(self.pixmap_item.boundingRect())
            self.setWindowTitle(f"阅读器 - 第 {self.current_index + 1} / {len(self.images)} 页")
            
            screen = QApplication.primaryScreen().availableGeometry()
            target_w = min(pixmap.width() + 40, screen.width() - 100)
            target_h = min(pixmap.height() + 40, screen.height() - 100)
            self.resize(target_w, target_h)
            
            # 使用 QTimer 延迟 10 毫秒执行缩放，等待窗口真正计算好尺寸
            QTimer.singleShot(10, self.fit_image)

    def fit_image(self):
        # 封装的缩放方法
        if self.pixmap_item.pixmap() and not self.pixmap_item.pixmap().isNull():
            self.view.fitInView(self.pixmap_item, Qt.KeepAspectRatio)

    def resizeEvent(self, event):
        # 当窗口被用户拉伸或初始展示时，自动贴合尺寸
        super().resizeEvent(event)
        self.fit_image()

    def next_page(self):
        if self.current_index < len(self.images) - 1:
            self.current_index += 1
            self.load_image()
        else:
            self.finished_reading.emit()
            self.close()

    def prev_page(self):
        if self.current_index > 0:
            self.current_index -= 1
            self.load_image()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key_Right:
            self.next_page()
        elif event.key() == Qt.Key_Left:
            self.prev_page()
        else:
            super().keyPressEvent(event)