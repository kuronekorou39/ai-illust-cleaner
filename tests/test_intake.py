"""取り込み：複数枚のドロップ・貼り付け・一覧での切り替え・まとめて保存"""
import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, PngImagePlugin

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PySide6.QtCore import QCoreApplication, QMimeData, QUrl  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gui import window as window_mod  # noqa: E402
from gui.dialogs import BatchDialog, batch_sources  # noqa: E402
from gui.intake import CLIPBOARD_PNG, expand, mime_paths  # noqa: E402


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def win(app, monkeypatch):
    warnings = []
    monkeypatch.setattr(window_mod.QMessageBox, 'warning', lambda _p, _t, text: warnings.append(text))
    w = window_mod.MainWindow()
    w.warnings = warnings
    yield w
    w.close()
    QApplication.clipboard().clear()   # 残したまま終わると、offscreen の Qt が終了時に落ちる


def _wait(until, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        QCoreApplication.processEvents()
        if until():
            return
        time.sleep(0.01)
    raise TimeoutError


def _shown(win, path):
    return lambda: (win.is_idle() and win.result is not None and win.source is not None
                    and Path(win.source.path) == path)


def _image(path, seed=0, size=(64, 48)):
    rng = np.random.default_rng(seed)
    Image.fromarray(rng.integers(0, 255, (size[1], size[0], 3), dtype=np.uint8)).save(path)
    return path


def _files_mime(*paths):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    return mime


class _Drop:
    def __init__(self, mime):
        self._mime = mime

    def mimeData(self):
        return self._mime


# ---------------------------------------------------------------- 取り込むファイルの決定

def test_mime_paths_and_expand(tmp_path):
    folder = tmp_path / 'more'
    folder.mkdir()
    a, b, c = _image(tmp_path / 'a.png'), _image(tmp_path / 'b.jpg'), _image(folder / 'c.webp')
    for p in (tmp_path / 'memo.txt', folder / 'memo.txt'):
        p.write_text('x')
    paths = mime_paths(_files_mime(a, tmp_path / 'memo.txt', b, folder))
    assert paths == [a, b, folder]
    assert expand([*paths, a]) == [a, b, c]


def test_batch_sources_accepts_other_formats(tmp_path):
    for name in ('a.jpg', 'a_clean.png', 'b.webp', 'c_clean.jpg', 'c.png'):
        _image(tmp_path / name)
    assert [p.name for p in batch_sources(tmp_path)] == ['a.jpg', 'b.webp', 'c.png', 'c_clean.jpg']   # 処理結果は PNG だけ


# ---------------------------------------------------------------- 複数枚

def test_single_image_does_not_show_strip(win, tmp_path):
    a = _image(tmp_path / 'a.png')
    win.open_image(a)
    _wait(_shown(win, a))
    assert win.strip.isHidden() and win.save_all_btn.isHidden()


def test_drop_many_and_switch(win, tmp_path):
    a, b, c = (_image(tmp_path / f'{n}.png', i) for i, n in enumerate('abc'))
    win.dropEvent(_Drop(_files_mime(a, b)))
    _wait(_shown(win, a))
    assert not win.strip.isHidden() and win.save_all_btn.text().startswith('2 枚')
    win.dropEvent(_Drop(_files_mime(c, a)))   # 後から落としたものは加わり、同じファイルは増えない
    _wait(_shown(win, c))
    assert win.strip.paths() == [a, b, c]
    win.strip.list.setCurrentRow(1)           # クリックや矢印キーで選んだとき
    _wait(_shown(win, b))
    assert not win.warnings


def test_remove_from_strip(win, tmp_path):
    a, b, c = (_image(tmp_path / f'{n}.png', i) for i, n in enumerate('abc'))
    win.open_paths([a, b, c])
    _wait(_shown(win, a))
    win.strip._remove_current()
    _wait(_shown(win, b))
    assert win.strip.paths() == [b, c]
    win.strip._keep_current()
    assert win.strip.paths() == [b] and win.strip.isHidden() and win.save_all_btn.isHidden()


def test_broken_file_leaves_the_rest(win, tmp_path):
    bad = tmp_path / 'bad.png'
    bad.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 40)
    a, b = _image(tmp_path / 'a.png'), _image(tmp_path / 'b.png', 1)
    win.open_paths([bad, a, b])
    _wait(_shown(win, a))
    assert len(win.warnings) == 1 and win.strip.paths() == [a, b]
    win.open_image(bad)   # 表示中の画像があれば、そのまま残す
    _wait(lambda: len(win.warnings) == 2 and win.is_idle())
    assert Path(win.source.path) == a and win.strip.current() == a


def test_folder_alone_opens_batch(win, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(win, 'open_batch', opened.append)
    win.dropEvent(_Drop(_files_mime(tmp_path)))
    assert opened == [tmp_path]


# ---------------------------------------------------------------- まとめて保存

def _ring(path, size=96):
    """白い背景に、中が白い黒の輪（中は、クリックしたときだけ透明になる）"""
    yy, xx = np.mgrid[:size, :size]
    r = np.hypot(yy - size / 2, xx - size / 2)
    rgb = np.full((size, size, 3), 255, np.uint8)
    rgb[(r > 20) & (r < 30)] = 0
    Image.fromarray(rgb).save(path)
    return path


def test_save_all_matches_what_was_shown(win, tmp_path, monkeypatch):
    a, b = _ring(tmp_path / 'a.png'), _ring(tmp_path / 'b.png')
    win.open_paths([a, b])
    _wait(_shown(win, a))
    win.panel.cutout.setChecked(True)
    win._on_picked(48, 48)
    _wait(lambda: win.is_idle() and win.result['params'].toggles)
    seen = win.result['alpha'].copy()
    win.strip.list.setCurrentRow(1)
    _wait(_shown(win, b))
    assert win._toggles == ()
    win.strip.list.setCurrentRow(0)   # 戻っても、クリックでの切り替えは残っている
    _wait(_shown(win, a))
    assert win._toggles == ((48, 48),)

    def run(dlg):
        dlg._start()
        _wait(lambda: dlg._thread is None)
    monkeypatch.setattr(BatchDialog, 'exec', run)
    win.save_all()
    out = {n: np.asarray(Image.open(tmp_path / 'clean' / f'{n}_clean.png'))[..., 3] for n in 'ab'}
    assert np.array_equal(out['a'], seen)
    assert out['a'][48, 48] == 0 and out['b'][48, 48] == 255


def test_image_params_do_not_depend_on_open_video(app):
    from gui.panel import Panel
    p = Panel()
    p.cutout.setChecked(True)
    before = p.params()
    p.set_video(True)
    assert p.params() != before and p.image_params() == before


# ---------------------------------------------------------------- 貼り付け（offscreen のクリップボードは、OS のものとは別）

def test_paste_pixels(win, tmp_path, monkeypatch):
    rgb = np.asarray(Image.open(_image(tmp_path / 'a.png')))
    QApplication.clipboard().setImage(QImage(rgb.tobytes(), 64, 48, 192, QImage.Format_RGB888).copy())
    win.paste()
    _wait(lambda: win.is_idle() and win.result is not None)
    clip = Path(win.source.path)
    assert np.array_equal(win.source.rgb, rgb)
    assert window_mod.CLIP_NOTE in win.info_panel.notes.text()
    monkeypatch.setattr(win, '_last_dir', tmp_path)
    assert win._folder_of(clip) == tmp_path   # 一時フォルダを保存先として出さない

    win.paste()   # 同じ秒のうちに続けて貼り付けても、別の画像として加わる
    _wait(lambda: win.is_idle() and len(win.strip.paths()) == 2)
    win.close()
    assert not clip.exists()


def test_paste_png_keeps_metadata(win, tmp_path):
    info = PngImagePlugin.PngInfo()
    info.add_text('parameters', 'cat\nSteps: 20, Seed: 1')
    src = tmp_path / 'a.png'
    Image.new('RGB', (64, 48)).save(src, pnginfo=info)
    mime = QMimeData()
    mime.setData(CLIPBOARD_PNG, src.read_bytes())
    QApplication.clipboard().setMimeData(mime)
    win.paste()
    _wait(lambda: win.is_idle() and win.result is not None)
    assert win.source.metadata.gen.prompt == 'cat'
    assert window_mod.CLIP_NOTE not in win.info_panel.notes.text()


def test_paste_without_image(win):
    for prepare in (QApplication.clipboard().clear, lambda: QApplication.clipboard().setText('メモ')):
        prepare()
        win.status.setText('')
        win.paste()
        assert win.status.text() and win.source is None


def test_paste_files(win, tmp_path):
    a, b = _image(tmp_path / 'a.png'), _image(tmp_path / 'b.png', 1)
    QApplication.clipboard().setMimeData(_files_mime(a, b))
    win.paste()
    _wait(_shown(win, a))
    assert win.strip.paths() == [a, b]
