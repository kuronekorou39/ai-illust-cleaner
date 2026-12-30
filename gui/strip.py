"""取り込んだ画像の一覧（画像の下に並べるサムネイル）"""
from pathlib import Path
from queue import SimpleQueue

import numpy as np
from PIL import Image
from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QVBoxLayout)

from cleaner.denoise import load_image
from cleaner.video import VIDEO_SUFFIXES, probe, read_frames
from . import icons, theme
from .imaging import composite_on_white, to_qimage
from .widgets import button, label

THUMB_SIDE = 56
THUMB_SCALE = 2        # 高DPIでもぼけないよう大きめに作る
ITEM_SIDE = THUMB_SIDE + 8   # 選択中の枠の大きさ
CELL_SIDE = ITEM_SIDE + 6
STRIP_HEIGHT = CELL_SIDE + 14   # 横のスクロールバーの分を足す
PICK_DELAY_MS = 120    # 矢印キーで続けて動かしている間は、途中の画像を読み込まない


def make_thumb(path):
    if path.suffix.lower() in VIDEO_SUFFIXES:
        rgb = next(read_frames(probe(path), 0, 1))
    else:
        _, rgb, alpha = load_image(path)
        rgb = composite_on_white(rgb, alpha)
    im = Image.fromarray(rgb)
    im.thumbnail((THUMB_SIDE * THUMB_SCALE,) * 2)
    return to_qimage(np.asarray(im))


class ThumbLoader(QThread):
    """頼まれた順に、裏でサムネイルを作る"""
    loaded = Signal(object, QImage)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queue = SimpleQueue()
        self._running = True

    def add(self, path):
        self._queue.put(path)
        if not self.isRunning():
            self.start()

    def stop(self):
        self._running = False
        self._queue.put(None)
        self.wait()

    def run(self):
        while (path := self._queue.get()) is not None and self._running:
            try:
                self.loaded.emit(path, make_thumb(path))
            except Exception:   # 開けないファイルは仮の絵のまま。理由は、選んだときに出す
                pass


class ImageStrip(QFrame):
    """2件以上取り込んだときだけ出す。クリックか左右キーで表示する画像を切り替える"""
    picked = Signal(object)   # 選ばれたファイルの Path
    changed = Signal()        # 件数が変わった

    def __init__(self):
        super().__init__()
        self.setObjectName('strip')
        self._items = {}         # Path -> 一覧の項目
        self._requested = set()  # サムネイルを頼んだもの
        self.list = QListWidget()
        self.list.setObjectName('stripList')
        self.list.setAccessibleName('取り込んだ画像')
        self.list.setViewMode(QListWidget.IconMode)
        self.list.setFlow(QListWidget.LeftToRight)
        self.list.setWrapping(False)
        self.list.setMovement(QListWidget.Static)
        self.list.setIconSize(QSize(THUMB_SIDE, THUMB_SIDE))
        self.list.setGridSize(QSize(CELL_SIDE, CELL_SIDE))
        self.list.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setFixedHeight(STRIP_HEIGHT)
        self.list.currentItemChanged.connect(self._on_current)

        self.count = label('', 'monoMuted')
        remove = button('外す', 'link')
        remove.setToolTip('表示中の画像を一覧から外します')
        remove.clicked.connect(self._remove_current)
        only = button('ほかを外す', 'link')
        only.setToolTip('表示中の画像だけを残します')
        only.clicked.connect(self._keep_current)
        side = QVBoxLayout()
        side.setSpacing(0)
        side.addWidget(self.count, 0, Qt.AlignRight)
        side.addWidget(remove, 0, Qt.AlignRight)
        side.addWidget(only, 0, Qt.AlignRight)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 16, 6)
        lay.setSpacing(12)
        lay.addWidget(self.list, 1)
        lay.addLayout(side)

        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(PICK_DELAY_MS)
        self._delay.timeout.connect(self._emit_current)
        self._thumbs = ThumbLoader(self)
        self._thumbs.loaded.connect(self._on_thumb)
        self.hide()

    def paths(self):
        return list(self._items)

    def current(self):
        item = self.list.currentItem()
        return None if item is None else item.data(Qt.UserRole)

    # ---- 出し入れ ----

    def add(self, paths):
        placeholder = QIcon(icons.pixmap('image', theme.MUTED, THUMB_SIDE // 2))
        for p in paths:
            if p not in self._items:
                item = QListWidgetItem(placeholder, '')
                item.setData(Qt.UserRole, p)
                item.setSizeHint(QSize(ITEM_SIDE, ITEM_SIDE))
                item.setToolTip(p.name)
                item.setData(Qt.AccessibleTextRole, p.name)
                self._items[p] = item
                self.list.blockSignals(True)
                self.list.addItem(item)
                self.list.blockSignals(False)
        self._sync()

    def remove(self, path):
        item = self._items.pop(path, None)
        if item is not None:
            self._requested.discard(path)
            self.list.blockSignals(True)
            self.list.takeItem(self.list.row(item))
            self.list.blockSignals(False)
            self._sync()

    def select(self, path):
        """選んだ印だけを移す（picked は出さない）"""
        self._delay.stop()
        self.list.blockSignals(True)
        self.list.setCurrentItem(self._items[path])
        self.list.blockSignals(False)
        self._sync_count()

    def stop(self):
        self._delay.stop()
        self._thumbs.stop()

    def _remove_current(self):
        self.remove(self.current())
        self._emit_current()   # 隣の画像に移る

    def _keep_current(self):
        for p in self.paths():
            if p != self.current():
                self.remove(p)

    # ---- 表示 ----

    def _sync(self):
        many = len(self._items) > 1
        self.setVisible(many)
        if many:   # 1件だけのときは一覧を出さないので、サムネイルも作らない
            for p in self._items:
                if p not in self._requested:
                    self._requested.add(p)
                    self._thumbs.add(p)
        self._sync_count()
        self.changed.emit()

    def _sync_count(self):
        self.count.setText(f'{self.list.currentRow() + 1} / {len(self._items)}')

    def _on_thumb(self, path, image):
        if path in self._items:
            self._items[path].setIcon(QIcon(QPixmap.fromImage(image)))

    def _on_current(self, *_):
        self._sync_count()
        self._delay.start()

    def _emit_current(self):
        if self.current() is not None:
            self.picked.emit(self.current())
