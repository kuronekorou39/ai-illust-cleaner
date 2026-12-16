"""動画のノイズ除去（1フレームずつ denoise.clean にかけ、音声は元のまま残す）

静止画と同じ処理だけでは、フレームごとにノイズの形が違うためちらつきが残る。
先に前後のフレームを動きに合わせて重ねて平均し（steady）、その後で塗りのノイズを取る。
動画の読み書きには、PC に入っている ffmpeg を使う。

使い方:
  python -m cleaner.video 入力.mp4 出力.mp4               # 標準（揺らぎだけ除去）
  python -m cleaner.video 入力.mp4 出力.mp4 --mode l0     # 面を平坦化（動画ではちらつきやすい）
  python -m cleaner.video 入力.mp4 出力.mp4 --strip-meta  # メタデータを引き継がない
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

from . import mp4meta
from .denoise import DEFAULT_DARK, DEFAULT_GRAD, DEFAULT_LAM, MIN_SIDE, clean
from .metadata import GROUPS, MAX_PIXELS

VIDEO_SUFFIXES = ('.mp4', '.mov', '.m4v')
DEFAULT_VIDEO_MODE = 'soft'   # 「面を平坦化」は面の境目がフレームごとに動き、ちらつきやすい

RADIUS = 2             # 重ねる前後のフレーム数（片側）
MATCH_SIGMA = 2        # 色が合うかを見る前のぼかし。ノイズの差を、絵の違いと間違えない
MATCH_TOLERANCE = 4.0  # 重ねる先との色の差（階調）がこれより大きい画素は、ほとんど混ぜない
STILL_MOTION = 0.3     # これ未満の動き（画素）は止まっているとみなし、位置の補間でぼかさない

CRF = 14               # x264 の画質（小さいほど高画質）。これより下げてもノイズの戻りはほとんど減らない
AUDIO_COPY = ('aac', 'mp3', 'ac3', 'eac3', 'alac')   # そのまま mp4 に入れられる音声
HDR_TRANSFERS = ('smpte2084', 'arib-std-b67')
# 既定の変換は丸めが粗く、全体が約1階調暗くなる
SWS_FLAGS = 'flags=bicubic+accurate_rnd+full_chroma_int+full_chroma_inp'
FPS_TOLERANCE = 0.01   # 平均と基準のフレームレートの差がこれ以下なら、一定の間隔とみなす
MAX_WORKERS = 8
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # 画面から使うとき、黒い窓を出さない


class VideoError(Exception):
    pass


class FfmpegMissing(VideoError):
    def __init__(self):
        super().__init__('動画の処理には ffmpeg が必要です。\n'
                         'PowerShell で「winget install Gyan.FFmpeg」を実行し、アプリを開き直してください。')


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class VideoInfo:
    path: str
    width: int
    height: int
    fps: Fraction
    frames: int
    start: float = 0.0        # 映像の始まりの、ファイルの始まりからの遅れ（秒）
    audio: str | None = None  # 音声の形式。無ければ None
    sar: str = '1/1'          # 画素の縦横比
    matrix: str | None = None       # 以下は色の情報。書かれていなければ None
    primaries: str | None = None
    transfer: str | None = None
    full_range: bool = False

    @property
    def duration(self):
        return float(self.frames / self.fps)


# ---------------------------------------------------------------- ffmpeg

def _tool(name):
    """ffmpeg / ffprobe の場所。PATH に無ければ、アプリと同じフォルダも見る"""
    found = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    if not found:
        raise FfmpegMissing()
    return found


def probe(path):
    path = str(Path(path).resolve())
    r = subprocess.run([_tool('ffprobe'), '-v', 'error', '-show_format', '-show_streams', '-of', 'json', path],
                       capture_output=True, creationflags=_NO_WINDOW)
    if r.returncode:
        raise VideoError('動画を読み取れませんでした。')
    data = json.loads(r.stdout)
    streams = data.get('streams', [])
    v = next((s for s in streams if s['codec_type'] == 'video' and not s['disposition'].get('attached_pic')), None)
    if v is None:
        raise VideoError('映像が入っていません。')
    if v.get('color_transfer') in HDR_TRANSFERS:
        raise VideoError('HDR の動画には対応していません。')
    w, h = v['width'], v['height']
    sar = v.get('sample_aspect_ratio', '1:1').replace(':', '/')
    if sar.startswith('0'):
        sar = '1/1'
    if any(abs(int(d.get('rotation', 0))) % 180 == 90 for d in v.get('side_data_list', [])):
        w, h = h, w   # ffmpeg は向きの指定どおりに回して渡してくる
        sar = '/'.join(reversed(sar.split('/')))
    w, h = w // 2 * 2, h // 2 * 2   # 書き出す形式は偶数の大きさに限る
    if w * h > MAX_PIXELS:
        raise VideoError(f'動画が大きすぎます（{w}×{h}）。')
    if min(w, h) < MIN_SIDE:
        raise VideoError(f'動画が小さすぎます（{w}×{h}）。')

    rate = lambda k: Fraction(v[k]) if v.get(k, '0/0').split('/')[-1] != '0' else Fraction(0)
    avg, base = rate('avg_frame_rate'), rate('r_frame_rate')
    steady_rate = bool(base) and (not avg or abs(avg / base - 1) <= FPS_TOLERANCE)
    fps = base if steady_rate else avg
    if not fps:
        raise VideoError('フレームレートを読み取れませんでした。')
    if steady_rate and v.get('nb_frames', '').isdigit():
        frames = int(v['nb_frames'])
    else:
        frames = round(float(v.get('duration') or data['format'].get('duration') or 0) * fps)
    if frames < 1:
        raise VideoError('フレームがありません。')

    known = lambda k: None if v.get(k) in (None, 'unknown', 'reserved') else v[k]
    audio = next((s.get('codec_name', '') for s in streams if s['codec_type'] == 'audio'), None)
    start = float(v.get('start_time') or 0) - float(data['format'].get('start_time') or 0)
    return VideoInfo(path, w, h, fps, frames, max(0.0, start), audio, sar, known('color_space'),
                     known('color_primaries'), known('color_transfer'), v.get('color_range') == 'pc')


class _Process:
    """ffmpeg の実行。エラーの文はファイルに受ける（パイプが詰まって止まらないように）"""

    def __init__(self, args, **pipes):
        self._log = tempfile.TemporaryFile()
        self.p = subprocess.Popen([_tool('ffmpeg'), '-v', 'error', '-nostdin', *args], stderr=self._log,
                                  creationflags=_NO_WINDOW, **pipes)

    def check(self):
        if self.p.wait():
            self._log.seek(0)
            raise VideoError(self._log.read().decode('utf-8', 'replace').strip() or 'ffmpeg が失敗しました。')

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
        for pipe in (self.p.stdin, self.p.stdout):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    pass
        self.p.wait()
        self._log.close()


def read_frames(info, start=0, count=None):
    """start 番目から count 枚のフレームを、RGB の配列で順に返す"""
    vf = f'fps={info.fps},crop={info.width}:{info.height}:0:0,scale={SWS_FLAGS},format=rgb24'
    args = []
    if start:   # 1枚前との中間の時刻から読むと、誤差があっても狙ったフレームから始まる
        args = ['-ss', f'{info.start + (start - 0.5) / float(info.fps):.6f}']
        vf = 'setpts=PTS-STARTPTS,' + vf
    args += ['-i', info.path, '-map', '0:V:0', '-vf', vf]
    if count is not None:
        args += ['-frames:v', str(count)]
    proc = _Process([*args, '-fps_mode', 'passthrough', '-f', 'rawvideo', '-'], stdout=subprocess.PIPE)
    size = info.width * info.height * 3
    try:
        while len(buf := proc.p.stdout.read(size)) == size:
            yield np.frombuffer(buf, np.uint8).reshape(info.height, info.width, 3)
        proc.check()
    finally:
        proc.close()


def _encode_args(info, dst):
    """標準入力から受け取った RGB を映像に、元の動画を音声に使う"""
    matrix = (info.matrix or '').replace('bt2020nc', 'bt2020')
    scale = f'scale=out_range={"pc" if info.full_range else "tv"}:{SWS_FLAGS}'
    if matrix:
        scale += f':out_color_matrix={matrix}'
    tags = ['-color_range', 'pc' if info.full_range else 'tv']
    for opt, value in (('-colorspace', info.matrix), ('-color_primaries', info.primaries),
                       ('-color_trc', info.transfer)):
        if value:
            tags += [opt, value]
    return ['-y', '-itsoffset', f'{info.start:.6f}',
            '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{info.width}x{info.height}', '-r', str(info.fps), '-i', '-',
            '-i', info.path, '-map', '0:v', '-map', '1:a?',
            '-map_metadata', '1',
            '-vf', f'{scale},format=yuv420p,setsar={info.sar}',
            '-c:v', 'libx264', '-preset', 'slow', '-tune', 'animation', '-crf', str(CRF), *tags,
            *(['-c:a', 'copy'] if info.audio in AUDIO_COPY else ['-c:a', 'aac', '-b:a', '192k']),
            '-movflags', '+faststart+use_metadata_tags', '-f', 'mp4', str(dst)]


# ---------------------------------------------------------------- 前後のフレームとの平均

class _Frame:
    """1フレームと、動きや色の比較に使う画像"""

    def __init__(self, rgb):
        self.rgb = rgb
        self.gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        self.soft = cv2.GaussianBlur(rgb.astype(np.float32), (0, 0), MATCH_SIGMA)


def _steady(target, others):
    """others を target の絵の位置に合わせて重ね、色が合う画素だけを平均する"""
    h, w = target.gray.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    flow_of = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    total = target.rgb.astype(np.float32)
    weights = np.ones((h, w, 1), np.float32)
    for o in others:
        flow = flow_of.calc(target.gray, o.gray, None)
        flow[np.abs(flow).max(2) < STILL_MOTION] = 0
        mx, my = xx + flow[..., 0], yy + flow[..., 1]
        soft = cv2.remap(o.soft, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        gap = np.abs(soft - target.soft).max(2)
        weight = np.exp(-(gap / MATCH_TOLERANCE) ** 2)
        weight[(mx < 0) | (my < 0) | (mx > w - 1) | (my > h - 1)] = 0   # 画面の外から来た部分
        weight = weight[..., None]
        total += weight * cv2.remap(o.rgb, mx, my, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        weights += weight
    return np.clip(np.rint(total / weights), 0, 255).astype(np.uint8)


def read_frame(info, index):
    """(元のフレーム, 前後のフレームと平均したもの)。後者は動画全体の処理で使うものと同じになる"""
    index = min(max(index, 0), info.frames - 1)
    first = max(0, index - RADIUS)
    frames = [_Frame(f) for f in read_frames(info, first, index + RADIUS + 1 - first)]
    if not frames:
        raise VideoError('フレームを読み取れませんでした。')
    at = min(index - first, len(frames) - 1)
    target = frames.pop(at)
    return target.rgb, _steady(target, frames)


# ---------------------------------------------------------------- 全体の処理

def _windows(frames):
    """(そのフレーム, 前後のフレーム) を順に返す。動画全体をメモリに載せない"""
    frames = iter(frames)
    buf, at = deque(), 0   # at は buf の中での、いま返すフレームの位置
    for f in frames:
        buf.append(_Frame(f))
        if len(buf) - at > RADIUS:
            yield buf[at], [o for i, o in enumerate(buf) if i != at]
            if at < RADIUS:
                at += 1
            else:
                buf.popleft()
    while at < len(buf):
        yield buf[at], [o for i, o in enumerate(buf) if i != at]
        if at < RADIUS:
            at += 1
        else:
            buf.popleft()


def _worker_count(info):
    """大きい動画では、同時に処理する枚数を減らしてメモリを抑える"""
    return max(1, min(MAX_WORKERS, os.cpu_count() or 1, MAX_PIXELS // (info.width * info.height)))


def clean_frames(info, process, start=0, count=None):
    """前後との平均と process（RGB → RGB）を、複数のフレームで同時に進めて順に返す"""
    workers = _worker_count(info)
    source = read_frames(info, start, count)
    try:
        with ThreadPoolExecutor(workers) as pool:
            waiting = deque()
            try:
                for target, others in _windows(source):
                    waiting.append(pool.submit(lambda t, o: process(_steady(t, o)), target, others))
                    if len(waiting) > workers:
                        yield waiting.popleft().result()
                while waiting:
                    yield waiting.popleft().result()
            finally:
                for job in waiting:
                    job.cancel()
    finally:
        source.close()


def process_video(src, dst, mode=DEFAULT_VIDEO_MODE, lam=DEFAULT_LAM, dark=DEFAULT_DARK, grad_th=DEFAULT_GRAD,
                  remove=(), progress=None):
    """動画全体を処理して mp4 で保存する

    progress(済んだ枚数, 全体の枚数) は1フレームごとに呼ぶ。False を返すと Cancelled で中止する。
    remove（metadata.GROUPS のキー）の種類のメタデータは引き継がない。C2PA は署名が合わなくなるので、常に引き継がない。
    途中で止まっても、保存先には何も残さない
    """
    info = probe(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f'.{dst.stem}.', suffix='.tmp')
    os.close(fd)
    out = None
    frames = clean_frames(info, lambda rgb: clean(rgb, mode, lam, dark, grad_th))
    try:
        out = _Process(_encode_args(info, tmp), stdin=subprocess.PIPE)
        try:
            for done, rgb in enumerate(frames, 1):
                out.p.stdin.write(rgb.data)
                if progress and progress(done, max(done, info.frames)) is False:
                    raise Cancelled
            out.p.stdin.close()
        except OSError:   # 書き出し側が先に止まった。理由は check が伝える
            out.check()
            raise
        out.check()
        if 'xmp' not in remove:
            mp4meta.carry_xmp(info.path, tmp)
        mp4meta.strip_in_place(tmp, set(remove))
        os.replace(tmp, dst)
    finally:
        frames.close()
        if out:
            out.close()
        Path(tmp).unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description='動画の塗り面ノイズ除去')
    ap.add_argument('src', help='入力の動画（mp4・mov・m4v）')
    ap.add_argument('dst', help='出力の動画（mp4）')
    ap.add_argument('--mode', choices=['soft', 'l0'], default=DEFAULT_VIDEO_MODE)
    ap.add_argument('--lam', type=float, default=DEFAULT_LAM, help='L0の強さ（--mode l0 のときだけ効く）')
    ap.add_argument('--strip-meta', action='store_true', help='メタデータを引き継がない')
    a = ap.parse_args()
    if Path(a.dst).suffix.lower() != '.mp4':
        ap.error('出力の拡張子は .mp4 にしてください')

    def show(done, total):
        print(f'\r{done} / {total}', end='', flush=True)

    try:
        process_video(a.src, a.dst, a.mode, a.lam, remove=GROUPS if a.strip_meta else (), progress=show)
    except VideoError as e:
        sys.exit(f'\n{e}')
    print(f'\n{a.src} -> {a.dst}')


if __name__ == '__main__':
    main()
