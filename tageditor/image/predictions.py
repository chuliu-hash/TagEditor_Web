"""按内容寻址保存 WD14 原始分数，模型词表由同一数据集内的图片共享。"""
from pathlib import Path
from hashlib import sha256
import json
import re
import zlib
import numpy as np
from flask import Blueprint, jsonify, request
from tageditor.core.config import write_bytes_atomic, get_wd14_config
from tageditor.core.annotations import read_annotation, revision, update_annotation
from tageditor.ops.library import workspace, selected
from tageditor.ops.history import annotation_change

predictions = Blueprint('predictions', __name__)


def _put(folder, raw):
    key = sha256(raw).hexdigest()
    path = Path(folder, '.predictions', key)
    if not path.exists():
        path.parent.mkdir(exist_ok=True)
        write_bytes_atomic(str(path), zlib.compress(raw))
    return key


def _get(folder, key):
    if not isinstance(key, str) or not re.fullmatch('[a-f0-9]{64}', key):
        raise ValueError('无效的预测记录')
    raw = zlib.decompress(Path(folder, '.predictions', key).read_bytes())
    if sha256(raw).hexdigest() != key:
        raise ValueError('预测记录损坏')
    return raw


def vocabulary(folder, rows):
    return rows, _put(folder, json.dumps(rows, ensure_ascii=False).encode())


def thresholds(options):
    cfg = get_wd14_config()
    result = {}
    for key in ('general_threshold', 'character_threshold'):
        value = options.get(key, cfg[key])
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError('置信度阈值必须在 0 到 1 之间')
        result[key] = value
    return result


def save_scores(folder, filename, expected, vocab, values, options):
    rows, key = vocab
    base = Path(filename).stem
    raw = np.asarray(values, dtype='<f4')
    if len(raw) != len(rows) or not np.isfinite(raw).all():
        raise ValueError('预测结果与标签词表不匹配')
    limits = thresholds(options)
    scores = {name: float(score) for (name, category), score in zip(rows, raw)
              if category != 9 and float(score) >= limits['character_threshold' if category == 4 else 'general_threshold']}
    with annotation_change(folder, 'WD14 打标或阈值调整', [base]):
        if not Path(folder, filename).is_file():
            raise ValueError('图片已移动')
        old = read_annotation(folder, base)
        merge = options.get('strategy') == 'merge'
        tags = list(dict.fromkeys((old['tags'] if merge else []) + list(scores)))
        meta = {'vocabulary': key, 'predictions': _put(folder, raw.tobytes()), **limits,
                'scores': scores, 'reviewed': False, 'tag_source': 'wd14'}
        if merge and old['tags'] and old.get('metadata', {}).get('tag_source') != 'wd14':
            meta['tag_source'] = 'manual'
        if not scores and not options.get('refilter'):
            tags = old['tags']
            meta['tag_source'] = old.get('metadata', {}).get('tag_source', 'manual') if tags else 'wd14'
        update_annotation(folder, base, tags=tags, metadata=meta, expected=expected)
    return len(scores)


@predictions.get('/thresholds')
def default_thresholds():
    return jsonify(thresholds({}))


@predictions.post('/refilter')
def refilter():
    options = request.get_json(silent=True)
    if not isinstance(options, dict) or 'images' not in options:
        return jsonify(error='请指定图片'), 400
    try:
        thresholds(options)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    folder = workspace()
    failures, vocabularies = [], {}
    updated = skipped = 0
    for name in selected(folder, options):
        try:
            record = read_annotation(folder, Path(name).stem)
            meta = record.get('metadata', {})
            if not meta.get('predictions') or (options.get('protect', True) and meta.get('tag_source') == 'manual'):
                skipped += 1
                continue
            key = meta['vocabulary']
            if key not in vocabularies:
                vocabularies[key] = json.loads(_get(folder, key))
            values = np.frombuffer(_get(folder, meta['predictions']), dtype='<f4')
            save_scores(folder, name, revision(record), (vocabularies[key], key), values, dict(options, refilter=True))
            updated += 1
        except Exception as exc:
            failures.append(dict(item=name, error=str(exc)))
    return jsonify(updated=updated, skipped=skipped, failures=failures)
