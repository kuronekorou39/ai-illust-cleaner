"""動画（mp4・mov）のメタデータの読み取りと消去

消去は、該当部分を同じ長さの空き領域（free）に置き換えて行う。ファイルの長さも映像の位置も変わらないので、
映像と音声には触れない。大きなファイルでも、読むのはメタデータの部分だけ
"""
import json
import os
import re
import shutil
import struct
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .metadata import (AI_SOURCE_TYPES, GEN_KEYS, MAX_TEXT_BYTES, Entry, GenInfo, Metadata, _as_text, _load_json,
                       _read_xmp, c2pa_summary, parse_generation)

C2PA_UUID = bytes.fromhex('d8fec3d61b0e483c92975828877ec481')
XMP_UUID = bytes.fromhex('be7acfcb97a942e89c71999491e3afac')
VIDEO_GEN_KEYS = (*GEN_KEYS, 'AIGC')   # AIGC は、中国の規格で付ける「AI生成」の印
COMMENT_KEYS = ('comment', '©cmt')     # 生成情報を JSON や A1111 の形でコメントに書くツールがある
LOCATION_KEYS = ('©xyz', 'loci', 'location', 'com.apple.quicktime.location.ISO6709')
KEY_NAMES = {'©too': 'エンコーダー', 'encoder': 'エンコーダー', '©cmt': 'コメント', '©nam': 'タイトル', '©ART': '作者',
             '©day': '日付', '©swr': '作成ソフト', '©mak': 'メーカー', '©mod': '機種', '©xyz': '位置情報',
             'loci': '位置情報'}
EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)   # mp4 の日時の起点


@dataclass
class Box:
    type: bytes
    start: int
    body: int
    end: int


@dataclass
class Item:
    group: str
    key: str          # ファイルの中での名前
    value: str
    boxes: list = field(default_factory=list)    # 空き領域に置き換える Box
    ranges: list = field(default_factory=list)   # 0 で埋める範囲 (始まり, 終わり)
    raw: bytes = b''


def _boxes(f, start, end):
    """start から end までに並ぶ箱を順に返す。壊れていたらそこで止める"""
    while start + 8 <= end:
        f.seek(start)
        head = f.read(16)
        if len(head) < 8:
            return
        size, kind = struct.unpack('>I4s', head[:8])
        body = start + 8
        if size == 1 and len(head) == 16:
            size, body = struct.unpack('>Q', head[8:])[0], start + 16
        elif size == 0:
            size = end - start
        if size < body - start or start + size > end:
            return
        yield Box(kind, start, body, start + size)
        start += size


def _read(f, start, end):
    f.seek(start)
    return f.read(min(end - start, MAX_TEXT_BYTES))


def _name(kind):
    return kind.decode('latin-1')   # '©' は 0xA9


def _value(raw, numeric=False):
    if not numeric:
        text = _as_text(raw.rstrip(b'\0'))
        if text and all(c.isprintable() or c.isspace() for c in text):
            return text
    return str(int.from_bytes(raw, 'big')) if len(raw) <= 8 else f'{len(raw):,} バイト'


# ---------------------------------------------------------------- 読み取り

def _scan(f, size):
    """ファイルの中のメタデータを Item の並びで返す"""
    items, dates = [], []
    for box in _boxes(f, 0, size):
        if box.type == b'uuid':
            items.append(_uuid(f, box))
        elif box.type == b'meta':
            items += _meta(f, box)
        elif box.type == b'moov':
            _movie(f, box, items, dates)
    if dates:
        items.append(Item('other', '作成日時', dates[0][0], ranges=[r for _, r in dates]))
    return items


def _movie(f, parent, items, dates):
    """moov と、その中の trak・mdia"""
    for box in _boxes(f, parent.body, parent.end):
        if box.type in (b'trak', b'mdia'):
            _movie(f, box, items, dates)
        elif box.type in (b'mvhd', b'tkhd', b'mdhd'):
            head = _read(f, box.body, min(box.end, box.body + 20))
            width = 8 if head[:1] == b'\1' else 4   # 版によって日時の桁数が違う
            created, modified = (int.from_bytes(head[4 + i * width:4 + (i + 1) * width], 'big') for i in (0, 1))
            if created or modified:
                dates.append((_date(created or modified), (box.body + 4, box.body + 4 + 2 * width)))
        elif box.type == b'udta':
            items += _user_data(f, box)
        elif box.type == b'meta':
            items += _meta(f, box)
        elif box.type == b'uuid':
            items.append(_uuid(f, box))


def _date(seconds):
    try:
        return (EPOCH + timedelta(seconds=seconds)).strftime('%Y-%m-%d %H:%M:%S UTC')
    except OverflowError:
        return str(seconds)


def _uuid(f, box):
    raw = _read(f, box.body, box.end)
    kind, raw = raw[:16], raw[16:]
    if kind == C2PA_UUID:
        return Item('c2pa', 'マニフェスト', c2pa_summary(raw), [box], raw=raw)
    if kind == XMP_UUID:
        return Item('xmp', 'XMP', _as_text(raw.rstrip(b'\0')), [box], raw=raw)
    return Item('other', 'そのほかのデータ', f'{len(raw):,} バイト', [box])


def _user_data(f, parent):
    items = []
    for box in _boxes(f, parent.body, parent.end):
        if box.type == b'meta':
            items += _meta(f, box)
        elif box.type == b'XMP_':
            raw = _read(f, box.body, box.end)
            items.append(Item('xmp', 'XMP', _as_text(raw.rstrip(b'\0')), [box], raw=raw))
        elif box.type not in (b'free', b'skip'):
            raw = _read(f, box.body, box.end)
            if box.type[:1] == b'\xa9':   # QuickTime の文字列は、長さと言語の4バイトから始まる
                raw = raw[4:4 + int.from_bytes(raw[:2], 'big')]
            items.append(_text_item(_name(box.type), _value(raw), [box]))
    return items


def _meta(f, parent):
    """iTunes 形式（名前は4文字）と mdta 形式（名前は keys の一覧にある）の項目"""
    head = _read(f, parent.body, min(parent.end, parent.body + 8))
    body = parent.body + (0 if head[4:8] == b'hdlr' else 4)   # mov では版の4バイトがない
    boxes = list(_boxes(f, body, parent.end))
    keys = []
    for box in boxes:
        if box.type == b'keys':
            keys = [k for k in _boxes(f, box.body + 8, box.end)]
    items = []
    for box in boxes:
        if box.type == b'ilst':
            items += [_list_item(f, b, keys) for b in _boxes(f, box.body, box.end) if b.type not in (b'free', b'skip')]
        elif box.type in (b'xml ', b'ID32', b'uuid'):
            items.append(_uuid(f, box) if box.type == b'uuid' else
                         Item('other', _name(box.type).strip(), _value(_read(f, box.body, box.end)), [box]))
    return items


def _list_item(f, box, keys):
    name, values, ranges = _name(box.type), [], []
    index = int.from_bytes(box.type, 'big')
    if 0 < index <= len(keys):
        key = keys[index - 1]
        name = _as_text(_read(f, key.body, key.end))
        ranges = [(key.body, key.end)]   # 値だけでなく、名前も消す
    for part in _boxes(f, box.body, box.end):
        raw = _read(f, part.body, part.end)
        if part.type == b'data':
            values.append(_value(raw[8:], numeric=int.from_bytes(raw[:4], 'big') in (21, 22)))
        elif part.type == b'name':       # '----' の項目の名前
            name = _as_text(raw[4:])
    return _text_item(name, '\n'.join(values), [box], ranges)


def _comment_texts(value):
    """コメントに書かれた生成情報を、PNG テキストと同じ形にする（無ければ空）"""
    obj = _load_json(value)
    if isinstance(obj, dict) and any(k in obj for k in GEN_KEYS):
        return {k: v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for k, v in obj.items()}
    return {'parameters': value} if re.search(r'\bSteps: \d+, ', value) else {}


def _text_item(key, value, boxes, ranges=()):
    is_gen = key in VIDEO_GEN_KEYS or (key.lower() in COMMENT_KEYS and _comment_texts(value))
    return Item('gen' if is_gen else 'other', key, value, boxes, list(ranges))


def _scan_file(path):
    with open(path, 'rb') as f:
        return _scan(f, os.path.getsize(path))


def read(path):
    with open(path, 'rb') as f:
        brand = f.read(12)[8:]
    items = _scan_file(path)
    meta = Metadata(format='MOV' if brand == b'qt  ' else 'MP4')
    texts = {}
    for it in items:
        meta.entries.append(Entry(it.group, KEY_NAMES.get(it.key, it.key), it.value))
        if it.group == 'gen':
            texts.update(_comment_texts(it.value) if it.key.lower() in COMMENT_KEYS else {it.key: it.value})
        elif it.group == 'xmp':
            _read_xmp(it.value, meta)
        elif it.group == 'c2pa':
            kind = next((k for k in AI_SOURCE_TYPES if re.search(rf'digitalsourcetype/{k}'.encode(), it.raw, re.I)), None)
            if kind:
                meta.notes.append(f'C2PA に AI 生成の印があります（{kind}）')
        elif it.key in LOCATION_KEYS:
            meta.notes.append('位置情報が含まれています')
    if texts:
        try:
            meta.gen = parse_generation(texts) or GenInfo('不明なツール')
        except Exception:   # 形が想定と違っても、生成情報があることは示す
            meta.gen = GenInfo('不明なツール')
    return meta


# ---------------------------------------------------------------- 消去

def _blank(f, start, end):
    f.seek(start)
    while start < end:
        n = min(end - start, 2 ** 20)
        f.write(bytes(n))
        start += n


def strip_in_place(path, remove):
    """remove（GROUPS のキー）の種類の項目を、path のファイルから直接消す"""
    items = [it for it in _scan_file(path) if it.group in remove]
    with open(path, 'r+b') as f:
        for it in items:
            for box in it.boxes:
                f.seek(box.start + 4)
                f.write(b'free')
                _blank(f, box.body, box.end)
            for start, end in it.ranges:
                _blank(f, start, end)


def strip_file(src, dst, remove):
    """写しを作ってから消す。途中で失敗しても、保存先に不完全なファイルを残さない"""
    dst = Path(dst)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f'.{dst.stem}.', suffix='.tmp')
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        strip_in_place(tmp, remove)
        os.replace(tmp, dst)
    finally:
        Path(tmp).unlink(missing_ok=True)


def carry_xmp(src, dst):
    """src の XMP を dst の末尾に付ける（ffmpeg は XMP を引き継がないため）"""
    for it in _scan_file(src):
        if it.group == 'xmp' and it.raw:
            with open(dst, 'ab') as f:
                f.write(struct.pack('>I4s', 24 + len(it.raw), b'uuid') + XMP_UUID + it.raw)
            return
