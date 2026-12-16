"""動画：フレームの読み取り・全体の処理・メタデータ・画面での操作"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

from cleaner import mp4meta, video  # noqa: E402
from gui import dialogs, window as window_mod  # noqa: E402

pytestmark = pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='ffmpeg がない')

FRAMES = 24
PROMPT = json.dumps({'3': {'class_type': 'KSampler', 'inputs': {'seed': 42, 'steps': 20, 'positive': ['4', 0]}},
                     '4': {'class_type': 'CLIPTextEncode', 'inputs': {'text': '1girl'}}})
XMP = b"<x:xmpmeta xmlns:x='adobe:ns:meta/'>digitalsourcetype/trainedAlgorithmicMedia</x:xmpmeta>"


def _ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *map(str, args)], check=True)


def _uuid_box(kind, body):
    return struct.pack('>I4s', 24 + len(body), b'uuid') + kind + body


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    """音声・生成情報・位置情報・XMP・C2PA の入った1秒の動画"""
    path = tmp_path_factory.mktemp('video') / 'clip.mp4'
    _ffmpeg('-f', 'lavfi', '-i', f'testsrc2=size=128x96:rate={FRAMES}:duration=1',
            '-f', 'lavfi', '-i', 'sine=duration=1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
            '-metadata', f'prompt={PROMPT}', '-metadata', 'location=+35.0+139.0/', '-metadata', 'title=題名',
            '-metadata', 'creation_time=2026-01-02T03:04:05Z', '-movflags', 'use_metadata_tags', path)
    with open(path, 'ab') as f:
        f.write(_uuid_box(mp4meta.XMP_UUID, XMP))
        f.write(_uuid_box(mp4meta.C2PA_UUID, b'claim_generator_info\xa1dnamefTester'))
    return path


def _streams(path):
    """映像と音声のデータのハッシュ"""
    return subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0', '-c', 'copy', '-f', 'streamhash', '-'],
                          check=True, capture_output=True).stdout


def _groups(path):
    return set(mp4meta.read(path).groups())


# ---------------------------------------------------------------- 読み取りと処理

def test_probe(clip):
    info = video.probe(clip)
    assert (info.width, info.height, info.fps, info.frames, info.audio) == (128, 96, FRAMES, FRAMES, 'aac')


def test_seek_returns_the_same_frames(clip):
    info = video.probe(clip)
    every = list(video.read_frames(info))
    assert len(every) == FRAMES
    for i in (0, 1, 7, FRAMES - 1):
        assert np.array_equal(video.read_frame(info, i)[0], every[i])


def test_preview_frame_matches_whole_processing(clip):
    """画面で見ている1枚と、保存する動画のフレームが、同じ画像からノイズ除去される"""
    info = video.probe(clip)
    whole = list(video.clean_frames(info, lambda rgb: rgb))
    assert len(whole) == FRAMES
    for i in (0, 1, 2, 10, FRAMES - 2, FRAMES - 1):
        assert np.array_equal(video.read_frame(info, i)[1], whole[i])


@pytest.mark.parametrize('n', [1, 2, 3, 4, 6])
def test_windows_cover_short_clips(n):
    frames = [np.full((16, 16, 3), i, np.uint8) for i in range(n)]
    got = [(t.rgb[0, 0, 0], sorted(o.rgb[0, 0, 0] for o in others)) for t, others in video._windows(frames)]
    r = video.RADIUS
    assert got == [(i, [j for j in range(max(0, i - r), min(n, i + r + 1)) if j != i]) for i in range(n)]


def test_process_keeps_length_audio_and_metadata(clip, tmp_path):
    out = tmp_path / 'out.mp4'
    video.process_video(clip, out)
    before, after = video.probe(clip), video.probe(out)
    assert (after.frames, after.fps, after.audio) == (before.frames, before.fps, before.audio)
    assert _streams(clip).splitlines()[1] == _streams(out).splitlines()[1]   # 音声は元のまま
    assert _groups(out) == {'gen', 'xmp', 'other'}   # C2PA は署名が合わなくなるので引き継がない
    assert mp4meta.read(out).gen.settings['シード値'] == '42'
    a, b = (np.array(list(video.read_frames(i)), np.float32) for i in (before, after))
    assert abs((a - b).mean()) < 0.5   # 明るさがずれない


def test_process_removes_metadata(clip, tmp_path):
    out = tmp_path / 'out.mp4'
    video.process_video(clip, out, remove=('gen', 'xmp', 'other'))
    assert _groups(out) == set()
    assert b'KSampler' not in out.read_bytes()


def test_cancel_leaves_nothing(clip, tmp_path):
    with pytest.raises(video.Cancelled):
        video.process_video(clip, tmp_path / 'out.mp4', progress=lambda done, total: done < 3)
    assert list(tmp_path.iterdir()) == []


def test_variable_rate_and_rotation(clip, tmp_path):
    turned = tmp_path / 'turned.mp4'
    _ffmpeg('-display_rotation', '90', '-i', clip, '-c', 'copy', turned)
    info = video.probe(turned)
    assert (info.width, info.height) == (96, 128)
    assert video.read_frame(info, 3)[0].shape == (128, 96, 3)
    uneven = tmp_path / 'uneven.mp4'
    _ffmpeg('-i', clip, '-vf', "select='not(between(n,5,9))'", '-fps_mode', 'vfr', '-c:a', 'copy', uneven)
    out = tmp_path / 'out.mp4'
    video.process_video(uneven, out)
    assert abs(video.probe(out).duration - 1) < 0.1   # 音声とずれない


def test_errors(tmp_path, monkeypatch):
    bad = tmp_path / 'bad.mp4'
    bad.write_bytes(b'not a video')
    with pytest.raises(video.VideoError):
        video.probe(bad)
    monkeypatch.setattr(video.shutil, 'which', lambda *a, **k: None)
    with pytest.raises(video.FfmpegMissing):
        video.probe(bad)


# ---------------------------------------------------------------- メタデータ

def test_read_metadata(clip):
    meta = mp4meta.read(clip)
    assert set(meta.groups()) == {'gen', 'xmp', 'c2pa', 'other'}
    assert meta.gen.settings['シード値'] == '42'
    values = {e.key: e.value for e in meta.entries}
    assert values['title'] == '題名'
    assert values['作成日時'].startswith('2026-01-02 03:04:05')
    assert 'Tester' in values['マニフェスト']
    assert any('AI 生成' in n for n in meta.notes) and any('位置情報' in n for n in meta.notes)


@pytest.mark.parametrize('remove', [{'gen'}, {'c2pa'}, {'xmp'}, {'other'}, {'gen', 'xmp', 'c2pa', 'other'}])
def test_strip_touches_only_the_selected(clip, tmp_path, remove):
    digest = hashlib.sha256(clip.read_bytes()).digest()
    out = tmp_path / 'out.mp4'
    mp4meta.strip_file(clip, out, remove)
    assert _groups(out) == _groups(clip) - remove
    assert _streams(out) == _streams(clip)
    assert out.stat().st_size == clip.stat().st_size
    assert hashlib.sha256(clip.read_bytes()).digest() == digest   # 元のファイルは変わらない
    data = out.read_bytes()
    assert (b'KSampler' in data) == ('gen' not in remove)
    assert (b'+35.0+139.0' in data) == ('other' not in remove)


def test_generation_in_comment(tmp_path, clip):
    path = tmp_path / 'comment.mp4'
    _ffmpeg('-i', clip, '-map_metadata', '-1', '-c', 'copy', '-metadata', 'comment=' + json.dumps({'prompt': PROMPT}), path)
    meta = mp4meta.read(path)
    assert 'gen' in meta.groups()
    assert meta.gen.settings['シード値'] == '42'


def test_broken_boxes_do_not_crash(clip, tmp_path):
    data = clip.read_bytes()
    rng = np.random.default_rng(0)
    path = tmp_path / 'broken.mp4'
    moov = data.index(b'moov')
    for _ in range(200):
        broken = bytearray(data)
        for i in rng.integers(moov - 4, len(data), 20):
            broken[i] = rng.integers(0, 256)
        path.write_bytes(broken[:rng.integers(moov, len(data))])
        mp4meta.read(path)


# ---------------------------------------------------------------- 画面

@pytest.fixture
def win(monkeypatch):
    QApplication.instance() or QApplication([])
    warnings = []
    monkeypatch.setattr(window_mod.QMessageBox, 'warning', lambda _p, _t, text: warnings.append(text))
    w = window_mod.MainWindow()
    w.warnings = warnings
    yield w
    w.close()


def _wait(until, timeout=30):
    end = time.time() + timeout
    while not until():
        assert time.time() < end
        QCoreApplication.processEvents()
        time.sleep(0.01)


def _ready(win):
    return lambda: win.is_idle() and win.result is not None


def test_frame_switch_keeps_settings_and_view(win, clip):
    win.open_image(clip)
    _wait(_ready(win))
    assert win.source.video and not win.frame_bar.isHidden() and win.panel.cutout_box.isHidden()
    assert win.panel.params().mode == 'soft'
    win.panel.dark.set_value(40)
    win.viewer.zoom_by(3)
    zoom = win.viewer.zoom
    for v in (5, 9, 12):   # 続けて動かしても、最後の位置になる
        win.frame_bar.slider.setValue(v)
    _wait(lambda: win.source.frame == 12 and _ready(win)())
    assert win.viewer.zoom == zoom
    assert win.result['params'].dark == 40
    assert win.result['source_id'] == win.source.id
    assert not win.warnings


def test_mode_is_kept_separately_for_images(win, clip, tmp_path):
    from PIL import Image
    png = tmp_path / 'a.png'
    Image.new('RGB', (64, 48), 'white').save(png)
    win.open_image(clip)
    _wait(_ready(win))
    win.open_image(png)
    _wait(lambda: win.source.video is None and _ready(win)())
    assert win.panel.params().mode == 'l0'
    assert win.frame_bar.isHidden() and not win.panel.cutout_box.isHidden()


@pytest.mark.parametrize('apply', [True, False])
def test_save_from_window(win, clip, tmp_path, monkeypatch, apply):
    out = tmp_path / 'saved.mp4'
    win.open_image(clip)
    _wait(_ready(win))
    monkeypatch.setattr(dialogs.SaveDialog, 'exec', lambda self: (self.apply if apply else self.original).setChecked(True) or 1)
    monkeypatch.setattr(window_mod.QFileDialog, 'getSaveFileName', lambda *a: (str(out), ''))
    win.save()
    _wait(lambda: out.exists() and win.is_idle())
    assert not win.warnings
    assert _groups(out) == set()
    assert (_streams(out) == _streams(clip)) == (not apply)


def test_cancel_from_dialog(win, clip, tmp_path):
    win.open_image(clip)
    _wait(_ready(win))
    dlg = dialogs.VideoDialog(win, clip, tmp_path / 'out.mp4', win._params(), set())
    dlg.reject()
    assert dlg.exec() == QDialog.Rejected
    assert dlg.error == '' and list(tmp_path.iterdir()) == []
