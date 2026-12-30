"""取り込み（ドロップ・貼り付けされたものから、開くファイルや画像を取り出す）"""
from pathlib import Path

from PySide6.QtGui import QImage

from cleaner.denoise import IMAGE_SUFFIXES
from cleaner.metadata import write_atomic
from cleaner.video import VIDEO_SUFFIXES

OPEN_SUFFIXES = IMAGE_SUFFIXES + VIDEO_SUFFIXES
# コピー元のアプリが PNG のまま渡してきたデータ。画素だけの画像と違い、メタデータも残っていることがある
CLIPBOARD_PNG = 'application/x-qt-windows-mime;value="PNG"'


def _openable(path):
    return path.suffix.lower() in OPEN_SUFFIXES


def mime_paths(mime):
    """ドロップやコピーされたもののうち、開けるファイルとフォルダ"""
    paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
    return [p for p in paths if p.is_dir() or _openable(p)]


def expand(paths):
    """フォルダを、その直下にある開けるファイルに置き換える（重複は除く）"""
    files = []
    for p in paths:
        files += sorted(f for f in p.iterdir() if f.is_file() and _openable(f)) if p.is_dir() else [p]
    return list(dict.fromkeys(files))


def mime_image(mime):
    """コピーされた画像（PNG のバイト列か QImage）。無ければ None"""
    png = bytes(mime.data(CLIPBOARD_PNG))
    if png:
        return png
    image = mime.imageData() if mime.hasImage() else None
    return image if isinstance(image, QImage) and not image.isNull() else None


def store_image(job):
    """コピーされた画像をファイルに書き、その場所を返す。大きな画像では時間がかかるので、裏で実行する"""
    image, path = job
    if isinstance(image, bytes):
        write_atomic(path, image)
    elif not image.save(str(path), 'PNG'):
        raise OSError('一時ファイルに書き込めませんでした。')
    return path
