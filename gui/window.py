"""メインウィンドウ"""
import tempfile
from dataclasses import replace
from datetime import datetime
from itertools import count
from pathlib import Path

from PySide6.QtCore import QMimeData, QStandardPaths, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QFileDialog, QFrame, QHBoxLayout, QMainWindow, QMessageBox,
                               QScrollArea, QVBoxLayout, QWidget)

from cleaner import metadata as md
from cleaner import mp4meta
from cleaner.denoise import IMAGE_SUFFIXES, save_clean, save_png
from . import __version__, errors, icons, theme
from .dialogs import BATCH_DEFAULT_SUBDIR, BATCH_SUFFIX, BatchDialog, MetaDialog, SaveDialog, VideoDialog
from .imaging import NOISE_CACHE, composite_on_checker, mask_to_qimage, to_qimage
from .info import InfoPanel
from .intake import OPEN_SUFFIXES, expand, mime_image, mime_paths, store_image
from .panel import Panel
from .strip import ImageStrip
from .viewer import Viewer
from .widgets import FrameBar, button, label
from .winchrome import apply_dark_titlebar
from .worker import (FullProcessor, LatestWorker, PreviewProcessor, analyze_source, clamp_preview_rect,
                     load_frame, load_source, render_algos, render_noise)

APP_NAME = 'ai-illust-cleaner'
NO_META_SUFFIX = '_nometa'   # 元の画像のまま、メタデータだけ消して保存するときの既定のファイル名の末尾
OPEN_FILTER = ('画像と動画 (' + ' '.join(f'*{s}' for s in OPEN_SUFFIXES) + ');;すべてのファイル (*)')
FULL_DEBOUNCE_MS = 250    # スライダー操作が止まってから全体処理を始めるまでの待ち
STATUS_SHOW_MS = 6000     # 保存完了などの一時的なメッセージを出しておく時間
LARGE_PIXELS = 6_000_000  # これより大きい画像は、全体の処理に時間がかかる旨を処理中に出す
CLIP_NOTE = 'クリップボードの画像には、元のファイルのメタデータは含まれません'
LARGE_NOTICE = '大きな画像のため、全体の処理に時間がかかります'


class Task(QThread):
    """関数を1回だけ裏で実行する。失敗したら、例外を describe で文にして渡す"""
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, arg, parent, describe=errors.details):
        super().__init__(parent)
        self._fn, self._arg, self._describe = fn, arg, describe
        self.finished.connect(self.deleteLater)

    def run(self):
        try:
            self.done.emit(self._fn(self._arg))
        except Exception as e:
            self.failed.emit(self._describe(e))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'{APP_NAME} {__version__}')
        self.setWindowIcon(icons.app_icon())
        self.resize(1440, 900)
        self.setMinimumSize(1180, 720)
        self.setAcceptDrops(True)

        self.source = None
        self.result = None          # 最後に表示した全体処理の結果
        self._algos_key = None      # 4通りの比較で表示中のノイズの (画像, 表示方式)
        self._save_choice = (True, frozenset())   # 前回の保存の設定 (処理を反映するか, 残すと選んだ種類)
        self._awaiting = False      # 現在の設定での全体処理の結果を待っているか
        self._analyzing = 0         # 実行中の指標計算の数
        self._toggles = ()          # 表示中の画像で、透過をクリックで反転させた位置
        self._picks = {}            # 画像ごとの _toggles（ファイルの Path -> 位置の並び）
        self._clip_dir = None       # 貼り付けた画像を置く一時フォルダ（閉じるときに消す）
        self._clips = set()         # 貼り付けた画像の Path
        self._last_dir = None       # 前回の保存先
        self._smoothed = (None, None)   # (条件, 平滑化結果)。プレビューで使い回す
        self._tasks = set()         # 実行中の Task（閉じるときに終わるのを待つ）
        self._load_ids = count(1)
        self._loading = None        # 最後に頼んだ読み込みの番号（古い読み込みの結果は捨てる）

        self.viewer = Viewer()
        self.info_panel = InfoPanel()
        self.panel = Panel()
        self.frame_bar = FrameBar()
        self.frame_bar.hide()
        self.strip = ImageStrip()
        self._build()

        self.full = LatestWorker(FullProcessor(), self)
        self.preview = LatestWorker(PreviewProcessor(), self)
        self.full.done.connect(self._on_full)
        self.preview.done.connect(self._on_preview)
        self.frames = LatestWorker(load_frame, self)
        self.frames.done.connect(self._on_frame)
        self.frame_bar.changed.connect(self._request_frame)
        for w in (self.full, self.preview, self.frames):
            w.failed.connect(self._on_failed)
            w.start()
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self._submit_full)
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self.status.setText(''))

        self.panel.changed.connect(self._on_params)
        self.panel.maskToggled.connect(self.viewer.set_show_mask)
        self.panel.pick.toggled.connect(self.viewer.set_pick_mode)
        self.panel.pick_clear.clicked.connect(self._clear_toggles)
        self.viewer.picked.connect(self._on_picked)
        self.panel.noiseChanged.connect(self._on_noise_changed)
        self.panel.compareAlgos.connect(self._on_compare_algos)
        self.viewer.algoPicked.connect(self._on_algo_picked)
        self.info_panel.metaRequested.connect(self.open_meta)
        self.info_panel.openRequested.connect(self.choose_image)
        self.info_panel.batchRequested.connect(lambda: self.open_batch())
        self.viewer.openRequested.connect(self.choose_image)
        self.strip.picked.connect(self._load)
        self.strip.changed.connect(self._sync_enabled)
        for keys, action in ((QKeySequence.Paste, self.paste), (QKeySequence.Open, self.choose_image),
                             (QKeySequence.Save, self.save_btn.click)):
            QShortcut(keys, self, action)
        self._sync_enabled()

    # ---- 画面の組み立て ----

    def _build(self):
        # 左の列：ファイル・メタデータ・結果（縦に送れる）と、下に固定した保存
        self.status = label('', 'small')
        self.status.setWordWrap(True)
        self.save_btn = button('保存', 'primary')
        self.save_btn.clicked.connect(self.save)
        self.save_all_btn = button('', 'secondary')
        self.save_all_btn.clicked.connect(self.save_all)
        foot = QFrame()
        foot.setObjectName('leftFoot')
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(20, 12, 20, 20)
        fl.setSpacing(8)
        fl.addWidget(self.status)
        fl.addWidget(self.save_btn)
        fl.addWidget(self.save_all_btn)

        root = QWidget()
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self._column(self.info_panel, theme.LEFT_PANEL_WIDTH, foot))
        lay.addWidget(self._line())
        center = QVBoxLayout()
        center.setSpacing(0)
        center.addWidget(self.viewer, 1)
        center.addWidget(self.frame_bar)
        center.addWidget(self.strip)
        lay.addLayout(center, 1)
        lay.addWidget(self._line())
        lay.addWidget(self._column(self.panel, theme.PANEL_WIDTH))
        self.setCentralWidget(root)

    @staticmethod
    def _column(body, width, foot=None):
        """左右のパネルの列。中身は低い画面では縦に送れ、foot は下に固定する"""
        area = QScrollArea()
        area.setObjectName('panelScroll')
        area.setWidget(body)
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        col = QFrame()
        col.setObjectName('column')
        col.setFixedWidth(width)
        lay = QVBoxLayout(col)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(area, 1)
        if foot is not None:
            lay.addWidget(foot)
        return col

    @staticmethod
    def _line():
        """パネルと画像の間の境界線"""
        line = QFrame()
        line.setObjectName('columnLine')
        line.setFixedWidth(1)
        return line

    def showEvent(self, e):
        apply_dark_titlebar(self)
        super().showEvent(e)

    def _sync_enabled(self):
        has = self.source is not None
        self.panel.setEnabled(has)
        self.save_btn.setVisible(has)
        self.save_btn.setEnabled(has)
        images = len(self._listed_images())
        self.save_all_btn.setVisible(has and images > 1)
        self.save_all_btn.setText(f'{images} 枚をまとめて保存')
        self.viewer.set_busy(self._awaiting or self._analyzing > 0)
        large = has and self.source.rgb.shape[0] * self.source.rgb.shape[1] > LARGE_PIXELS
        self.viewer.set_notice(LARGE_NOTICE if large and self._awaiting else None)

    def _say(self, text):
        self.status.setText(text)
        self._status_timer.start(STATUS_SHOW_MS)

    def is_idle(self):
        return not self._awaiting and not self.frames.is_busy() and self._analyzing == 0

    # ---- 画像を開く ----

    def choose_image(self):
        start = str(self._folder_of(Path(self.source.path))) if self.source else ''
        paths, _ = QFileDialog.getOpenFileNames(self, '開く', start, OPEN_FILTER)
        self.open_paths(paths)

    def open_image(self, path):
        self.open_paths([path])

    def open_paths(self, paths):
        """ファイルを一覧に加え、そのうち最初のものを表示する。フォルダ1つだけなら一括処理を開く"""
        paths = [Path(p).absolute() for p in paths]
        if len(paths) == 1 and paths[0].is_dir():
            self.open_batch(paths[0])
            return
        files = expand(paths)
        if not files:
            return
        for p in files:   # 開き直したら、クリックでの切り替えは最初から
            self._picks.pop(p, None)
        self.strip.add(files)
        self._load(files[0])

    def paste(self):
        """クリップボードのファイルか画像を取り込む"""
        mime = QApplication.clipboard().mimeData() or QMimeData()   # 空のときは None が返ることがある
        paths = mime_paths(mime)
        if paths:   # エクスプローラーなどでコピーしたファイルは、ドロップと同じに扱う
            self.open_paths(paths)
            return
        image = mime_image(mime)
        if image is None:
            self._say('クリップボードに画像がありません')
            return
        self._run_task(store_image, (image, self._new_clip()), self.open_image, self._on_paste_failed, errors.summary)

    def _new_clip(self):
        """貼り付けた画像を置く場所。ほかの処理がファイルを前提にしているので、一時フォルダに書いてから開く"""
        if self._clip_dir is None:
            self._clip_dir = tempfile.TemporaryDirectory(prefix=f'{APP_NAME}-', ignore_cleanup_errors=True)
        base = Path(self._clip_dir.name).absolute() / f'クリップボード_{datetime.now():%Y%m%d_%H%M%S}.png'
        path = base
        for n in count(2):
            if path not in self._clips:
                break
            path = base.with_stem(f'{base.stem}_{n}')
        self._clips.add(path)
        return path

    def _on_paste_failed(self, msg):
        QMessageBox.warning(self, APP_NAME, f'クリップボードの画像を開けませんでした。\n\n{msg}')

    def _folder_of(self, src):
        """開く・保存するときに最初に出すフォルダ。貼り付けた画像は元のフォルダが無いので、前回の保存先かピクチャ"""
        if src not in self._clips:
            return src.parent
        return self._last_dir or Path(QStandardPaths.writableLocation(QStandardPaths.PicturesLocation))

    def _listed_images(self):
        """一覧のうち、まとめて保存できるもの（動画は1本ずつ保存する）"""
        return [p for p in self.strip.paths() if p.suffix.lower() in IMAGE_SUFFIXES]

    def _load(self, path):
        """裏で読み込み、読めたら表示する。大きい画像や壊れたファイルでも画面は止まらない"""
        self.strip.select(path)
        load_id = self._loading = next(self._load_ids)
        self._run_task(load_source, path, lambda src: self._on_loaded(load_id, src),
                       lambda msg: self._on_load_failed(load_id, path, msg), errors.summary)

    def _on_load_failed(self, load_id, path, msg):
        if load_id != self._loading:
            return
        QMessageBox.warning(self, APP_NAME, f'ファイルを開けませんでした。\n{path}\n\n{msg}')
        shown = Path(self.source.path) if self.source else None
        if path != shown:
            self.strip.remove(path)
        rest = self.strip.paths()
        if shown in rest:   # 表示中の画像に印を戻す
            self.strip.select(shown)
        elif rest:
            self._load(rest[0])

    def _on_loaded(self, load_id, src):
        if load_id != self._loading:
            return   # 読み込み中に別の画像が開かれた
        path = Path(src.path)
        if path in self._clips and not src.metadata.entries:
            src.metadata.notes.append(CLIP_NOTE)
        self._toggles = self._picks.get(path, ())
        self.panel.set_toggle_count(len(self._toggles))
        self.panel.pick.setChecked(False)
        self.setWindowTitle(f'{path.name} — {APP_NAME} {__version__}')
        self.panel.compare.setChecked(False)
        self.panel.set_video(src.video is not None)
        if src.video:
            self.frame_bar.set_video(src.video)
        self.frame_bar.setVisible(src.video is not None)
        self.info_panel.set_source(src)
        self._show_source(src)

    def _request_frame(self, index):
        self.frames.submit((self.source.video, self.source.metadata, index))

    def _on_frame(self, src):
        if self.source.video is src.video and src.frame == self.frame_bar.slider.value():   # 動かしている途中のものは捨てる
            self.info_panel.clear_metrics()
            self._show_source(src, keep_view=True)

    def _show_source(self, src, keep_view=False):
        self.source = src
        self.result = None
        NOISE_CACHE.clear()   # 前の画像のノイズは使わない
        self._smoothed = (None, None)
        self._awaiting = False
        self._debounce.stop()
        self.viewer.set_source(to_qimage(src.display), keep_view)
        self._algos_key = None
        if self.viewer.mode == 'algos':
            self._render_algos()
        self._sync_enabled()
        self._run_task(analyze_source, (src, self.panel.noise_key()), self._on_analysis)
        self._on_params(False)   # 開いたらすぐノイズ除去する

    def _run_task(self, fn, arg, on_done, on_failed=None, describe=errors.details):
        task = Task(fn, arg, self, describe)
        self._tasks.add(task)
        task.finished.connect(lambda: self._tasks.discard(task))
        task.done.connect(on_done)
        task.done.connect(self._on_task_done)
        task.failed.connect(self._on_task_done)
        task.failed.connect(on_failed or self._show_error)
        self._analyzing += 1
        self._sync_enabled()
        task.start()

    def _on_task_done(self, _):
        self._analyzing -= 1
        self._sync_enabled()

    def _is_current(self, r):
        return self.source is not None and r['source_id'] == self.source.id

    def _on_analysis(self, r):
        if self._is_current(r):
            if r['noise_key'] == self.panel.noise_key():   # 違えば切り替え時の描き直しに任せる
                self.viewer.set_layer('noise_orig', to_qimage(r['noise']))
            self.info_panel.set_analysis(r['metrics'], r['uniform_bg'])

    # ---- ノイズの表示方式 ----

    def _on_noise_changed(self, *_):
        self.viewer.set_noise(*self.panel.noise_key())
        if self.source is None:
            return
        self.viewer.clear_patch()
        self._run_task(render_noise, (self.source, self.result, self.panel.noise_key()), self._on_noise_rendered)
        if self.viewer.mode == 'algos':
            self._render_algos()

    def _on_noise_rendered(self, r):
        if not self._is_current(r) or r['noise_key'] != self.panel.noise_key():
            return
        self.viewer.set_layer('noise_orig', to_qimage(r['orig']))
        if r['after'] is not None and r['result'] is self.result:
            self.viewer.set_layer('noise_result', to_qimage(r['after']))

    # ---- 抽出方式の4通り比較 ----

    def _on_compare_algos(self, on):
        if self.source is None:
            return
        if on:
            self.viewer.set_mode('algos')
            self._render_algos()
        else:
            self.viewer.set_mode(self.viewer.compare_mode)

    def _render_algos(self):
        key = (self.source.id, self.panel.noise_key()[1])
        if key != self._algos_key:
            self._algos_key = key
            self._run_task(render_algos, (self.source, key[1]), self._on_algos_rendered)

    def _on_algos_rendered(self, r):
        if self._is_current(r) and r['style'] == self.panel.noise_key()[1]:
            for k, rgb in r['layers'].items():
                self.viewer.set_layer(f'algo_{k}', to_qimage(rgb))

    def _on_algo_picked(self, key):
        self.panel.set_algo(key)
        self.panel.compare.setChecked(False)   # 選んだら元の表示に戻る

    # ---- 処理 ----

    def _params(self):
        return replace(self.panel.params(), toggles=self._toggles)

    def _on_picked(self, x, y):
        self._set_toggles(self._toggles + ((x, y),))

    def _clear_toggles(self):
        self._set_toggles(())

    def _set_toggles(self, toggles):
        self._toggles = self._picks[Path(self.source.path)] = toggles
        self.panel.set_toggle_count(len(toggles))
        self._on_params(False)

    def _on_params(self, interactive):
        if self.source is None:
            return
        params = self._params()
        if self.result is not None and self.result['params'] == params:
            self._debounce.stop()
            self._awaiting = False
            self.viewer.clear_patch()
            self._sync_enabled()
            return
        self._awaiting = True
        self._sync_enabled()
        self._submit_preview(params)
        self._debounce.start(FULL_DEBOUNCE_MS if interactive else 0)

    def _submit_preview(self, params):
        rect = self.viewer.visible_image_rect()
        if rect is None:
            return
        rect = clamp_preview_rect(rect, self.viewer.view_center())
        key, smoothed = self._smoothed
        reuse = smoothed if key == (self.source.id, params.smooth_key) else None
        self.preview.submit((self.source, params, rect, reuse, self.panel.noise_key()))

    def _submit_full(self):
        if self.source is not None:
            self.full.submit((self.source, self._params(), self.panel.noise_key()))

    def _on_preview(self, r):
        current = self.source is not None and r['source_id'] == self.source.id
        if current and self._awaiting and r['params'] == self._params():
            view = r['display']
            last = self.result
            if r['params'].cutout and last is not None and last['params'].cutout_key == r['params'].cutout_key:
                # 透過の設定が変わっていなければ、前回の全体処理の透明部分を借りて見た目をそろえる
                x0, y0, x1, y1 = r['rect']
                view = composite_on_checker(view, last['alpha'][y0:y1, x0:x1], (x0, y0))
            fresh = r['noise'] is not None and r['noise_key'] == self.panel.noise_key()
            noise_img = to_qimage(r['noise']) if fresh else None
            self.viewer.set_patch(r['rect'], to_qimage(view), noise_img, mask_to_qimage(r['mask']))

    def _on_full(self, r):
        if self.source is None or r['source_id'] != self.source.id:
            return
        self._smoothed = ((r['source_id'], r['params'].smooth_key), r['smoothed'])
        if r['params'] != self._params():
            return   # 設定が変わった後に届いた古い結果。新しい結果を待つ
        self.result = r
        self._awaiting = False
        self.viewer.set_layer('result', to_qimage(r['view']))
        if r['noise_key'] == self.panel.noise_key():
            self.viewer.set_layer('noise_result', to_qimage(r['noise']))
        else:   # 処理中に表示方式が切り替わった
            self._on_noise_changed()
        self.viewer.set_layer('mask', mask_to_qimage(r['mask']))
        self.viewer.clear_patch()
        self.info_panel.set_metrics('after', r['metrics'])
        self.panel.show_tolerance(r['tolerance'])
        self._sync_enabled()

    def _on_failed(self, trace):
        self._awaiting = False
        self._sync_enabled()
        self._show_error(trace)

    def _show_error(self, text):
        if text != errors.OUT_OF_MEMORY:
            text = f'処理中にエラーが起きました。\n\n{text}'
        QMessageBox.warning(self, APP_NAME, text)

    # ---- 保存・一括処理・メタデータ ----

    def save(self):
        """処理を反映するか、どの種類のメタデータを消すかを選んで保存する"""
        info = self.source.metadata
        # 動画は保存のときに全フレームを処理するので、表示中のフレームの結果を待たない
        ready = self.source.video is not None or (self.result is not None and not self._awaiting)
        apply, keep = self._save_choice
        dlg = SaveDialog(self, info, ready, apply, keep, video=self.source.video is not None)
        if not dlg.exec():
            return
        apply, remove = dlg.apply_processing(), dlg.selected()
        shown = set(dlg.boxes)   # この画像に無かった種類の選択は、前回のまま持ち越す
        self._save_choice = (apply, frozenset((keep - shown) | (shown - remove)))
        src = Path(self.source.path)
        if self.source.video:
            self._save_video(src, apply, remove)
            return
        keep_format = not apply and info.strippable
        suffix = BATCH_SUFFIX if apply else NO_META_SUFFIX
        ext = src.suffix if keep_format else '.png'
        path, _ = QFileDialog.getSaveFileName(self, '保存', str(self._folder_of(src) / f'{src.stem}{suffix}{ext}'),
                                              f'{info.format if keep_format else "PNG"} (*{ext})')
        if not path:
            return
        if not keep_format and Path(path).suffix.lower() != '.png':
            QMessageBox.warning(self, APP_NAME, '処理した画像は PNG で保存します。拡張子を .png にしてください。')
            return
        try:
            if apply:
                save_clean(self.result['result'], self.result['alpha'], self.source.meta, path, remove)
            elif keep_format:   # 画素には触れず、ファイルから選んだ部分だけを取り除く
                md.strip_file(src, path, remove)
            else:               # 部分的に消せない形式は、PNG として保存し直す
                save_png(self.source.rgb, self.source.alpha, self.source.meta, path, strip_meta=True)
        except Exception as e:
            QMessageBox.warning(self, APP_NAME, f'保存できませんでした。\n{path}\n\n{e}')
            return
        self._last_dir = Path(path).parent
        self._say(f'保存しました：{Path(path).name}')

    def _save_video(self, src, apply, remove):
        suffix, ext = (BATCH_SUFFIX, '.mp4') if apply else (NO_META_SUFFIX, src.suffix)
        path, _ = QFileDialog.getSaveFileName(self, '保存', str(src.with_name(f'{src.stem}{suffix}{ext}')),
                                              f'動画 (*{ext})')
        if not path:
            return
        dst = Path(path)
        if dst.suffix.lower() != ext.lower():
            QMessageBox.warning(self, APP_NAME, f'拡張子を {ext} にしてください。')
            return
        saved = lambda _=None: self._say(f'保存しました：{dst.name}')
        failed = lambda msg: QMessageBox.warning(self, APP_NAME, f'保存できませんでした。\n{path}\n\n{msg}')
        if apply:
            dlg = VideoDialog(self, src, dst, self._params(), remove)
            if dlg.exec():
                saved()
            elif dlg.error:
                failed(dlg.error)
        else:   # 大きなファイルの写しで画面が止まらないよう、裏で実行する
            self._run_task(lambda a: mp4meta.strip_file(*a), (src, dst, remove), saved, failed, errors.summary)

    def save_all(self):
        """一覧の画像すべてに、表示中と同じ設定を反映して保存する"""
        files = self._listed_images()
        BatchDialog(self, self.panel.image_params(), files=files, toggles=self._picks,
                    out_dir=self._folder_of(files[0]) / BATCH_DEFAULT_SUBDIR).exec()

    def open_batch(self, folder=None):
        BatchDialog(self, self.panel.image_params(), folder).exec()

    def open_meta(self):
        MetaDialog(self, self.source.metadata).exec()

    # ---- ドラッグ＆ドロップ ----

    def dragEnterEvent(self, e):
        if mime_paths(e.mimeData()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.open_paths(mime_paths(e.mimeData()))

    def closeEvent(self, e):
        self.full.stop()
        self.preview.stop()
        self.frames.stop()
        self.strip.stop()
        for task in tuple(self._tasks):
            task.wait()
        if self._clip_dir is not None:
            self._clip_dir.cleanup()
        super().closeEvent(e)
