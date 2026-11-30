from bisect import bisect_right
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pymupdf
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QGraphicsScene,
    QGraphicsView, QHBoxLayout, QLabel, QMainWindow, QMenu, QMessageBox, QPushButton,
    QSpinBox, QSplitter, QStackedWidget, QVBoxLayout, QWidget)

from page_layout import PageLayout
from engine import History, Translator, extract_page, fingerprint

ASSETS = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PaperReaderOffline"


class PageView(QGraphicsView):
    paragraph_clicked = Signal(int, int)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setBackgroundBrush(QColor("#e8edeb"))
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.zoom = 100
        self.tiles = {}
        self.anchor = None
        self.chosen = []
        self.ink = {}
        self.stroke = None
        self.mark = None

    def reset_document(self, width, height):
        self.scene().clear()
        self.tiles.clear()
        self.anchor = self.stroke = None
        self.chosen.clear()
        self.ink.clear()
        self.mark = None
        self.scene().setSceneRect(0, 0, width, height)
        self.fit_width()

    def display(self, index, image, scale, x, y, paragraphs):
        item = self.scene().addPixmap(QPixmap.fromImage(image))
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        item.setScale(1 / scale)
        item.setPos(x, y)
        boxes = [p.rect + (x, y, x, y) for p in paragraphs]
        self.tiles[index] = item, boxes

    def discard(self, index):
        item, _ = self.tiles.pop(index)
        self.scene().removeItem(item)

    def fit_width(self):
        width = self.sceneRect().width()
        if width:
            self.resetTransform()
            factor = max(1, self.viewport().width() - 12) / width * self.zoom / 100
            self.scale(factor, factor)

    def set_zoom(self, percent):
        self.zoom = percent
        self.fit_width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_width()

    def select(self, page, index):
        if self.mark is not None:
            self.scene().removeItem(self.mark)
        box = self.tiles[page][1][index]
        self.mark = self.scene().addRect(box.x0, box.y0, box.width, box.height,
            QPen(QColor("#238077"), 2), QColor(66, 169, 144, 45))
        self.ensureVisible(self.mark, 5, 12)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            step = event.angleDelta().y() or event.pixelDelta().y()
            if step:
                local = event.position().toPoint()
                anchor = self.mapToScene(local)
                zoom = self.reader.zoom
                zoom.setValue(zoom.value() + (10 if step > 0 else -10))
                shift = self.mapFromScene(anchor) - local
                for bar, delta in [(self.horizontalScrollBar(), shift.x()), (self.verticalScrollBar(), shift.y())]:
                    bar.setValue(bar.value() + delta)
            event.accept()
        else:
            super().wheelEvent(event)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        for _, box, _ in self.chosen:
            painter.fillRect(QRectF(box.x0, box.y0, box.width, box.height), QColor(45, 136, 223, 85))
        pen = QPen(QColor(255, 210, 0, 105), 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for page, (item, _) in self.tiles.items():
            painter.save()
            painter.translate(item.pos())
            paths = self.ink.get(page, [])
            if self.stroke and self.stroke[0] == page:
                paths = [*paths, self.stroke[1]]
            for points in paths:
                path = QPainterPath(QPointF(*points[0]))
                for coords in points[1:]:
                    path.lineTo(QPointF(*coords))
                if len(points) == 1:
                    painter.drawPoint(QPointF(*points[0]))
                else:
                    painter.drawPath(path)
            painter.restore()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self.setFocus()
        self.chosen.clear()
        self.viewport().update()
        q = self.mapToScene(event.position().toPoint())
        for page, (item, boxes) in self.tiles.items():
            local = q - item.pos()
            if not item.sceneBoundingRect().contains(q):
                continue
            if self.reader.pen.isChecked():
                self.stroke = page, [[local.x(),local.y()]]
                return
            self.sequence = []
            for num in sorted(self.tiles):
                pos = self.tiles[num][0].pos()
                offset = (pos.x(), pos.y(), pos.x(), pos.y())
                for c,r,line in self.reader.layouts[num].glyphs(self is self.reader.chinese):
                    self.sequence.append((c,r+offset,(num,line)))
            point = pymupdf.Point(q.x(), q.y())
            self.anchor = next((i for i,(_,r,_) in enumerate(self.sequence) if r.contains(point)), None)
            self.press_pos = event.position().toPoint()
            self.clicked = next(((page,i) for i,r in enumerate(boxes) if r.contains(point)), None)
            return

    def mouseMoveEvent(self,event):
        q = self.mapToScene(event.position().toPoint())
        if self.stroke:
            page,points = self.stroke
            if page in self.tiles and self.tiles[page][0].sceneBoundingRect().contains(q):
                local = q - self.tiles[page][0].pos()
                points.append([local.x(), local.y()])
        elif self.anchor is not None:
            point = pymupdf.Point(q.x(), q.y())
            end = min(range(len(self.sequence)), key=lambda i: point.distance_to(self.sequence[i][1]))
            lo,hi = sorted((self.anchor,end))
            self.chosen = self.sequence[lo:hi+1]
        self.viewport().update()

    def mouseReleaseEvent(self,event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.stroke:
                page,points = self.stroke
                self.reader.save_stroke(self,page,points)
                self.stroke = None
            elif self.anchor is not None and (event.position().toPoint()-self.press_pos).manhattanLength() < 3 and self.clicked:
                self.chosen.clear()
                self.paragraph_clicked.emit(*self.clicked)
            self.anchor = None
            self.viewport().update()
        super().mouseReleaseEvent(event)

    def copy_selection(self):
        if not self.chosen:
            return False
        chunks = []
        last = self.chosen[0][2]
        for c,_,row in self.chosen:
            if row != last:
                chunks.append("\n")
            chunks.append(c)
            last = row
        QApplication.clipboard().setText("".join(chunks))
        return True

    def keyPressEvent(self,event):
        if event.matches(QKeySequence.StandardKey.Copy) and self.copy_selection():
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self,event):
        if self.chosen:
            menu = QMenu(self)
            menu.addAction("复制选中文字", self.copy_selection)
            menu.exec(event.globalPos())


def make_button(label, action, primary=False):
    button = QPushButton(label)
    if primary:
        button.setObjectName("primary")
    button.clicked.connect(action)
    return button


class Reader(QMainWindow):
    def __init__(self, storage=DATA, model_dir=ASSETS / "model"):
        super().__init__()
        self.history = History(storage)
        self.history.db.execute("CREATE TABLE IF NOT EXISTS marks(id INTEGER PRIMARY KEY, doc TEXT, page INTEGER, side INTEGER, points TEXT)")
        self.history.db.execute("CREATE TABLE IF NOT EXISTS library(document TEXT PRIMARY KEY, path TEXT NOT NULL, opened INTEGER NOT NULL)")
        self.doc = None
        self.pages = {}
        self.values = {}
        self.page_index = 0
        self.full = False
        self.background_page = 0
        self.active = False
        self.error = ""
        self.selection = None
        self.jobs, self.results = queue.Queue(), queue.Queue()
        threading.Thread(target=self.work, args=(model_dir,), daemon=True).start()
        self.setWindowTitle("双栏文献阅读器")
        self.resize(1220, 820)
        self.setMinimumSize(760, 480)
        self.setAcceptDrops(True)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(18, 14, 18, 10)
        toolbar = QHBoxLayout()
        self.title = QLabel("双栏文献阅读器")
        self.title.setObjectName("title")
        self.title.setMinimumWidth(0)
        toolbar.addWidget(self.title, 1)
        documents = self.menuBar().addMenu("文献")
        new_window = documents.addAction("新建窗口")
        new_window.setShortcut(QKeySequence.StandardKey.New)
        new_window.triggered.connect(self.new_window)
        recent = self.menuBar().addMenu("阅读记录")
        recent.aboutToShow.connect(lambda: self.populate_history(recent))
        toolbar.addWidget(make_button("打开 PDF", self.browse, True))
        self.prev = make_button("上一页", lambda: self.page_spin.stepDown())
        self.next = make_button("下一页", lambda: self.page_spin.stepUp())
        toolbar.addWidget(self.prev)
        self.page_spin = QSpinBox()
        self.page_spin.setRange(1, 1)
        self.page_spin.setKeyboardTracking(False)
        self.page_spin.setAccessibleName("当前页码")
        self.page_spin.valueChanged.connect(lambda value: self.show_page(value - 1))
        toolbar.addWidget(self.page_spin)
        self.count = QLabel("/ 0")
        toolbar.addWidget(self.count)
        toolbar.addWidget(self.next)
        self.all_button = make_button("翻译全文", self.toggle_full)
        toolbar.addWidget(self.all_button)
        layout.addLayout(toolbar)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        welcome = QWidget()
        welcome.setObjectName("welcome")
        center = QVBoxLayout(welcome)
        center.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for text, name in [("将英文 PDF 拖到这里", "heading"),
                           ("左侧阅读原文，右侧按原版式显示中文。", "muted")]:
            label = QLabel(text)
            label.setObjectName(name)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            center.addWidget(label)
        center.addSpacing(12)
        center.addWidget(make_button("选择 PDF 文件", self.browse, True),
                         alignment=Qt.AlignmentFlag.AlignCenter)
        self.stack.addWidget(welcome)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.original, self.chinese = PageView(), PageView()
        self.syncing = False
        for source, target in [(self.original, self.chinese), (self.chinese, self.original)]:
            source.paragraph_clicked.connect(self.select)
            source.setAcceptDrops(False)
            for axis in ["verticalScrollBar", "horizontalScrollBar"]:
                first, second = getattr(source, axis)(), getattr(target, axis)()
                first.valueChanged.connect(lambda value, a=first, b=second: self.sync_scroll(a, b, value))
        self.pen = QPushButton("荧光笔")
        self.pen.setCheckable(True)
        self.pen.setStyleSheet("QPushButton:checked {background:#ffe06a;color:#342900}")
        toolbar.addWidget(self.pen)
        toolbar.addWidget(make_button("撤销标记", self.undo_stroke))
        self.original.reader = self.chinese.reader = self
        zoom = self.zoom = QSpinBox()
        zoom.setRange(60, 300)
        zoom.setSingleStep(10)
        zoom.setValue(100)
        zoom.setSuffix("%")
        zoom.setAccessibleName("双页缩放")
        zoom.valueChanged.connect(self.original.set_zoom)
        zoom.valueChanged.connect(self.chinese.set_zoom)
        toolbar.addWidget(QLabel("缩放"))
        toolbar.addWidget(zoom)
        for name, viewer in [("英文原文", self.original), ("简体中文", self.chinese)]:
            pane = QWidget()
            column = QVBoxLayout(pane)
            column.setContentsMargins(0, 0, 0, 0)
            header = QHBoxLayout()
            label = QLabel(name)
            label.setObjectName("paneTitle")
            header.addWidget(label)
            header.addStretch()
            column.addLayout(header)
            column.addWidget(viewer)
            splitter.addWidget(pane)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([560, 560])
        self.stack.addWidget(splitter)
        foot = QHBoxLayout()
        self.status = QLabel("离线模式  ·  文献和译文仅保存在本机")
        self.status.setWordWrap(True)
        foot.addWidget(self.status, 1)
        self.retry = make_button("重试翻译", self.resume)
        foot.addWidget(self.retry)
        self.retry.hide()
        layout.addLayout(foot)
        self.set_controls()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(100)

    def set_controls(self):
        for widget in [self.page_spin, self.all_button]:
            widget.setEnabled(self.doc is not None)
        self.prev.setEnabled(self.doc is not None and self.page_index > 0)
        self.next.setEnabled(self.doc is not None and self.page_index + 1 < len(self.doc))

    def new_window(self):
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            command.append(str(Path(__file__).resolve()))
        subprocess.Popen(command)

    def populate_history(self, menu):
        menu.clear()
        rows = self.history.db.execute(
            "SELECT path, COALESCE(page, 0), opened FROM library "
            "LEFT JOIN positions USING(document) ORDER BY opened DESC"
        ).fetchall()
        if not rows:
            menu.addAction("尚无阅读记录").setEnabled(False)
        for path, page, opened in rows:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(opened / 1_000_000_000))
            action = menu.addAction(f"{Path(path).name.replace('&', '&&')}   ·   第 {page+1} 页   ·   {stamp}")
            action.setToolTip(path)
            action.triggered.connect(lambda checked=False, file=path: self.open_file(file))

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "打开英文文献", "", "PDF 文献 (*.pdf)")
        if path:
            self.open_file(path)

    def dragEnterEvent(self, event):
        if any(u.toLocalFile().lower().endswith(".pdf") for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            if url.toLocalFile().lower().endswith(".pdf"):
                self.open_file(url.toLocalFile())
                event.acceptProposedAction()
                break

    def open_file(self, path):
        incoming = None
        try:
            incoming = pymupdf.open(path)
            if not incoming.is_pdf or not len(incoming):
                raise ValueError("请选择包含页面的 PDF 文件。")
            if incoming.needs_pass:
                raise ValueError("请先用密码解锁 PDF，再打开解锁后的副本。")
            identity = fingerprint(path)
        except Exception as exc:
            if incoming is not None:
                incoming.close()
            QMessageBox.warning(self, "无法打开文献", str(exc))
            return
        if self.doc is not None:
            self.doc.close()
        self.doc, self.identity = incoming, identity
        self.pages, self.values = {}, {}
        with self.history.db:
            self.history.db.execute("INSERT OR REPLACE INTO library VALUES (?, ?, ?)",
                                    (identity, str(Path(path).resolve()), time.time_ns()))
        self.full, self.error = True, ""
        self.background_page = 0
        self.retry.hide()
        self.all_button.setText("暂停预翻译")
        self.setWindowTitle(f"{Path(path).name}  ·  双栏文献阅读器")
        self.title.setText(self.fontMetrics().elidedText(Path(path).stem, Qt.TextElideMode.ElideRight, 270))
        self.title.setToolTip(str(path))
        self.page_spin.blockSignals(True)
        self.page_spin.setRange(1, len(self.doc))
        self.page_spin.blockSignals(False)
        self.count.setText(f"/ {len(self.doc)}")
        self.stack.setCurrentIndex(1)
        self.offsets, self.widths, self.layouts = [], [], {}
        height = 0
        for page in self.doc:
            self.offsets.append(height)
            self.widths.append(page.rect.width)
            height += page.rect.height + 12
        for view in (self.original, self.chinese):
            view.reset_document(max(self.widths), height - 12)
        self.show_page(min(self.history.position(identity), len(self.doc) - 1))

    def paragraphs(self, index):
        if index not in self.pages:
            blocks = extract_page(self.doc[index])
            self.pages[index] = blocks
            for p in blocks:
                if p.key not in self.values:
                    self.values[p.key] = self.history.lookup(p.key)
        return self.pages[index]

    def show_page(self, index):
        if self.doc is None:
            return
        for view in (self.original, self.chinese):
            view.verticalScrollBar().setValue(round(self.offsets[index] * view.transform().m22()))
        self.refresh_pages(index)

    def refresh_pages(self, requested=None):
        views = (self.original, self.chinese)
        spans = [v.mapToScene(v.viewport().rect()).boundingRect() for v in views]
        def page_at(y):
            return max(0, bisect_right(self.offsets, y) - 1)
        index = requested if requested is not None else page_at(spans[0].top() + min(50, spans[0].height()/3))
        first = min(index, page_at(min(r.top() for r in spans)))
        last = max(index, page_at(max(r.bottom() for r in spans)))
        wanted = set(range(first, last + 1))
        for number in self.layouts.keys() - wanted:
            del self.layouts[number]
            for view in views:
                view.discard(number)
        for number in sorted(wanted - self.layouts.keys()):
            blocks = self.paragraphs(number)
            layout = PageLayout(self.doc[number], blocks)
            self.layouts[number] = layout
            layout.update(blocks, self.values)
            x = (self.original.sceneRect().width() - self.widths[number]) / 2
            for view, image in zip(views, (layout.original, layout.image)):
                view.display(number, image, layout.scale, x, self.offsets[number], blocks)
                view.ink[number] = [json.loads(r[0]) for r in self.history.db.execute("SELECT points FROM marks WHERE doc=? AND page=? AND side=? ORDER BY id",(self.identity,number,int(view is self.chinese)))]
            self.idle = False
        if self.page_index == index and requested is None:
            return
        self.page_index = index
        self.selection = None
        for view in views:
            if view.mark is not None:
                view.scene().removeItem(view.mark)
                view.mark = None
        self.page_spin.blockSignals(True)
        self.page_spin.setValue(index + 1)
        self.page_spin.blockSignals(False)
        self.history.bookmark(self.identity, index)
        self.set_controls()
        self.update_status()

    def select(self, page, index):
        if page not in self.layouts or index < 0 or index >= len(self.paragraphs(page)):
            return
        self.selection = (page, index)
        self.original.select(page, index)
        self.chinese.select(page, index)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and self.selection is not None:
            page, index = self.selection
            p = self.paragraphs(page)[index]
            value = self.values.get(p.key) if self.chinese.hasFocus() else p.text
            QApplication.clipboard().setText(value or p.text)
            return
        super().keyPressEvent(event)

    def sync_scroll(self, source, target, value):
        if self.syncing or not source.maximum():
            return
        self.syncing = True
        try:
            target.setValue(round(value / source.maximum() * target.maximum()))
        finally:
            self.syncing = False

    def save_stroke(self, view, page, points):
        with self.history.db:
            self.history.db.execute("INSERT INTO marks(doc,page,side,points) VALUES(?,?,?,?)",
                (self.identity, page, int(view is self.chinese), json.dumps(points)))
        view.ink.setdefault(page, []).append(points)

    def undo_stroke(self):
        if self.doc is None:
            return
        row = self.history.db.execute("SELECT id,page,side FROM marks WHERE doc=? ORDER BY id DESC LIMIT 1",(self.identity,)).fetchone()
        if row:
            key,page,side = row
            with self.history.db:
                self.history.db.execute("DELETE FROM marks WHERE id=?", (key,))
            view = self.chinese if side else self.original
            if view.ink.get(page):
                view.ink[page].pop()
            view.viewport().update()

    def toggle_full(self):
        self.full = not self.full
        self.background_page = 0
        self.all_button.setText("暂停预翻译" if self.full else "翻译全文")
        self.update_status()

    def resume(self):
        self.error = ""
        self.retry.hide()
        self.update_status()

    def work(self, model_dir):
        model = None
        while True:
            identity, p = self.jobs.get()
            try:
                if model is None:
                    model = Translator(model_dir)
                self.results.put((identity, p.key, model.translate(p.text), ""))
            except Exception as exc:
                logging.exception("Local translation failed")
                self.results.put((identity, p.key, "", str(exc)))

    def tick(self):
        if self.doc is not None:
            self.refresh_pages()
        if self.active:
            try:
                identity, key, value, error = self.results.get_nowait()
            except queue.Empty:
                return
            self.active = False
            if error and identity == self.identity:
                self.error = error
                self.retry.show()
            if value:
                self.history.save(key, value)
                if key in self.values:
                    self.values[key] = value
                    for number, layout in self.layouts.items():
                        if layout.update(self.paragraphs(number), self.values):
                            self.chinese.tiles[number][0].setPixmap(QPixmap.fromImage(layout.image))
            self.update_status()
        if self.doc is None or self.error:
            return
        if getattr(self, "idle", False) and not self.full:
            return
        index = self.page_index
        missing = self.next_paragraph(index)
        if not missing:
            for number in self.layouts:
                missing = self.next_paragraph(number)
                if missing:
                    break
        if not missing and self.full:
            if self.background_page >= len(self.doc):
                self.toggle_full()
                self.status.setText("全文处理完成  ·  可提取的段落均已保存")
            else:
                missing = self.next_paragraph(self.background_page)
                if not missing:
                    self.background_page += 1
                    self.update_status()
        if missing:
            self.active = True
            self.jobs.put((self.identity, missing))
        else:
            self.idle = True

    def next_paragraph(self, index):
        return next((p for p in self.paragraphs(index) if self.values[p.key] is None), None)

    def update_status(self):
        self.idle = False
        if self.error:
            self.status.setText("离线翻译暂停  ·  " + self.error)
            return
        paragraphs = self.paragraphs(self.page_index)
        if not paragraphs:
            self.status.setText(f"第 {self.page_index + 1} 页  ·  此页没有可替换的英文文本，两侧显示原页")
            return
        done = sum(self.values[p.key] is not None for p in paragraphs)
        extra = f"  ·  全文预翻译 {self.background_page}/{len(self.doc)} 页" if self.full else ""
        self.status.setText(f"离线模式  ·  第 {self.page_index + 1} 页  ·  已译 {done} / {len(paragraphs)} 段{extra}")


STYLE = """
QMenuBar {background: #f4f6f3; padding: 6px 12px 3px; spacing: 8px; color: white; font-size: 16px; font-weight: 700;}
QMenuBar::item {background: #205441; color: white; padding: 7px 19px; border: 1px solid #194536; border-radius: 5px;}
QMenuBar::item:selected {background: #2e7159;}
QMenuBar::item:pressed {background: #143d2f;}
QMainWindow, QWidget#welcome {background: #f4f6f3; color: #233731;}
QLabel {color: #354a40;}
QLabel#title, QLabel#paneTitle {font-weight: 600;}
QLabel#title {font-size: 17px;}
QLabel#heading {font-size: 26px; font-weight: 600; color: #1b443a;}
QLabel#muted {font-size: 15px; padding: 5px; color: #66766d;}
QPushButton, QSpinBox {background: white; color: #254238; padding: 5px 9px; border: 1px solid #cad4cb; border-radius: 5px;}
QPushButton:hover {background: #e7f0e9;}
QPushButton:disabled {color: #9ca6a0; background: #eff2ee;}
QPushButton#primary {background: #20634f; color: white; padding: 7px 17px;}
QSplitter::handle {width: 7px; background: #f4f6f3;}
"""


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=DATA / "reader.log", level=logging.WARNING, encoding="utf-8")
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyleSheet(STYLE)
    window = Reader()
    window.show()
    if len(sys.argv) > 1:
        window.open_file(sys.argv[1])
    sys.exit(app.exec())
