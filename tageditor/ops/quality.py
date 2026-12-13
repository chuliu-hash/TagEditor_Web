"""数据集质量报告、可逆修复和缩略图。"""
from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from flask import Blueprint, jsonify, request, send_file
from PIL import Image, ImageOps
from tageditor.core.annotations import (annotation_bases, read_annotation, update_annotation,
                                        revision, SUFFIX, SIDECARS)
from tageditor.core.config import get_image_files, write_bytes_atomic, allowed_file
from tageditor.ops.history import change, _digest
from tageditor.ops.library import workspace, selected

quality = Blueprint('quality', __name__)


@quality.get('/thumbnail/<name>')
def thumbnail(name):
    root = Path(workspace())
    path = root / name
    if Path(name).name != name or not allowed_file(name, 'image') or not path.is_file():
        return jsonify(error='图片不存在'), 404
    stat = path.stat()
    key = sha256(f'{name}/{stat.st_mtime_ns}/{stat.st_size}/{stat.st_ino}'.encode()).hexdigest()
    cache = root / '.thumbs' / (key + '.webp')
    if not cache.is_file():
        try:
            with Image.open(path) as image:
                image.thumbnail((256, 256))
                buffer = BytesIO()
                ImageOps.exif_transpose(image).save(buffer, 'WEBP', quality=82)
                cache.parent.mkdir(exist_ok=True)
                write_bytes_atomic(str(cache), buffer.getvalue())
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)), 422
    return send_file(cache, mimetype='image/webp', conditional=True)


def _similar(groups):
    # 64 位 dHash 分成五段，距离不超过 4 时至少有一段完全相同。
    buckets, parents = defaultdict(set), {}
    def leader(key):
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key
    for key in groups:
        parents[key] = key
        bits, color = key
        for offset in range(0, 64, 13):
            bucket = buckets[offset, (bits >> offset) & 8191]
            for other in bucket:
                if ((bits ^ other[0]).bit_count() <= 4 and
                        max(abs(x - y) for x, y in zip(color, other[1])) <= 24):
                    parents[leader(other)] = leader(key)
            bucket.add(key)
    merged = defaultdict(list)
    for key, names in groups.items():
        merged[leader(key)].extend(names)
    return [names for names in merged.values() if len(names) > 1]


@quality.get('/quality')
def report():
    root = Path(workspace())
    images = get_image_files(root)
    issues, exact, similar = defaultdict(list), defaultdict(list), defaultdict(list)
    counts, distribution = Counter(), defaultdict(Counter)
    complete = reviewed = 0
    bases = Counter(Path(n).stem.casefold() for n in images)
    for name in images:
        path = root / name
        if bases[path.stem.casefold()] > 1:
            issues['图片同名'].append(name)
        try:
            with Image.open(path) as image:
                image.load()
                w, h = image.size
                if min(w, h) < 512:
                    issues['短边不足 512 像素'].append(name)
                distribution['分辨率'][f'{w}×{h}'] += 1
                distribution['宽高比'][f'{w / h:.2f}'] += 1
                tiny = image.convert('RGB').resize((9, 8), Image.Resampling.LANCZOS)
                color = tiny.resize((1, 1)).getpixel((0, 0))
                pixels = tiny.convert('L').tobytes()
                bits = sum((pixels[i] > pixels[i + 1]) << (i - i // 9)
                           for i in range(72) if i % 9 < 8)
            digest = _digest(path)
            if not exact[digest]:
                similar[bits, color].append(name)
            exact[digest].append(name)
        except (ValueError, OSError, Image.DecompressionBombError):
            issues['图片损坏或过大'].append(name)
        try:
            record = read_annotation(root, path.stem)
        except (ValueError, OSError):
            issues['标注损坏'].append(name)
            continue
        tags, desc, meta = record['tags'], record['description'], record.get('metadata', {})
        normalized = [t.strip().casefold() for t in tags]
        if not tags:
            issues['缺少标签'].append(name)
        if not desc.strip():
            issues['缺少描述'].append(name)
        if len(set(normalized)) < len(tags):
            issues['重复标签'].append(name)
        if any(re.search(r'[。！？]|[.!?]$', tag) or len(tag.split()) >= 9 for tag in tags):
            issues['标签中疑似混入描述'].append(name)
        if tags and (len(tags) < 3 or len(tags) > 100):
            issues['标签数小于 3 或超过 100'].append(name)
        counts.update(set(normalized))
        distribution['标签数'][str(len(tags))] += 1
        distribution['描述长度'][str(len(desc))] += 1
        for score in meta.get('scores', {}).values():
            if isinstance(score, (int, float)) and 0 <= score <= 1:
                distribution['置信度（下限）'][f'{min(9, int(score * 10)) * 10}%'] += 1
        complete += bool(tags and desc.strip())
        reviewed += bool(meta.get('reviewed'))
    orphans = sorted(b for b in annotation_bases(root) if b.casefold() not in bases)
    return jsonify(total=len(images), complete=complete, reviewed=reviewed, issues=issues,
                   orphans=orphans, exact=[g for g in exact.values() if len(g) > 1],
                   similar=_similar(similar), distribution=distribution,
                   common=counts.most_common(30), rare=counts.most_common()[:-31:-1])


@quality.post('/repair')
def repair():
    root = Path(workspace())
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or 'images' not in data or data.get('action') not in ('dedup', 'reset'):
        return jsonify(error='请指定修复方式及图片'), 400
    names = selected(root, data)
    bases = [Path(n).stem for n in names]
    updated = 0
    with change(root, '修复标注', [b + SUFFIX for b in bases]):
        for base in bases:
            try:
                record = read_annotation(root, base)
            except ValueError:
                if data['action'] == 'reset':
                    write_bytes_atomic(str(root / (base + SUFFIX)), b'{"tags": [], "description": ""}\n')
                    updated += 1
                continue
            if data['action'] == 'dedup':
                tags = {}
                for tag in record['tags']:
                    tags.setdefault(tag.strip().casefold(), tag.strip())
                if list(tags.values()) != record['tags']:
                    update_annotation(root, base, tags=list(tags.values()), expected=revision(record),
                                      metadata={'reviewed': False, 'tag_source': 'manual'})
                    updated += 1
    return jsonify(updated=updated)
