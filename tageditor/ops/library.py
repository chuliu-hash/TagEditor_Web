"""数据集、标注目录与批量操作范围。"""
import os
import re
from pathlib import Path
from collections import Counter
from threading import RLock
from flask import Blueprint, current_app, request, jsonify, abort
from tageditor.core.annotations import read_annotation, update_annotation, SIDECARS, AnnotationConflict
from tageditor.core.config import get_image_files

library = Blueprint('library', __name__)
_cache = {}
_lock = RLock()


def workspace():
    root = Path(current_app.config['UPLOAD_FOLDER']).absolute()
    key = request.args.get('dataset', '')
    if not key:
        return str(root)
    if not re.fullmatch(r'[\w-]{1,64}', key):
        abort(400, '数据集名称无效')
    folder = root / '.datasets' / key
    if not folder.is_dir() or not folder.resolve().is_relative_to(root.resolve()):
        abort(404, '找不到数据集')
    return str(folder)


@library.route('/datasets', methods=['GET', 'POST'])
def datasets():
    root = Path(current_app.config['UPLOAD_FOLDER']) / '.datasets'
    if request.method == 'POST':
        data = request.get_json(silent=True)
        name = data.get('name') if isinstance(data, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[\w-]{1,64}', name):
            return jsonify(error='请使用 1 至 64 个汉字、字母、数字、下划线或短横线'), 400
        try:
            (root / name).mkdir(parents=True)
        except OSError as exc:
            return jsonify(error=str(exc)), 409
    return jsonify(names=sorted(path.name for path in root.iterdir() if path.is_dir()) if root.exists() else [])


def selected(folder, data):
    images = get_image_files(folder)
    if not isinstance(data, dict):
        abort(400, '请求体必须为对象')
    if 'images' not in data and not images:
        return []
    names = data.get('images', images)
    if not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names):
        abort(400, '请选择图片')
    wanted = set(names)
    if not wanted.issubset(images):
        abort(409, '图片列表已变化，请刷新')
    stems = [os.path.splitext(name)[0].casefold() for name in images]
    duplicates = {stem for stem, count in Counter(stems).items() if count > 1}
    if any(os.path.splitext(name)[0].casefold() in duplicates for name in wanted):
        abort(409, '图片同名导致标注冲突，请先在文件夹中改名')
    return [name for name in images if name in wanted]


def summary(record):
    tags, description = record['tags'], record['description']
    meta = record.get('metadata', {})
    return dict(count=len(tags), described=bool(description), reviewed=bool(meta.get('reviewed')),
                tags=tags, length=len(description))


@library.get('/catalog')
def catalog():
    folder = workspace()
    images = get_image_files(folder)
    stats = {}
    for entry in os.scandir(folder):
        if entry.name.endswith(SIDECARS):
            try:
                stats[entry.name] = entry.stat()
            except FileNotFoundError:
                pass
    result = {}
    with _lock:
        cache = _cache.setdefault(folder, {})
        for name in images:
            base = os.path.splitext(name)[0]
            key = tuple((suffix, stat.st_mtime_ns, stat.st_size, stat.st_ino) for suffix in SIDECARS
                        if (stat := stats.get(base + suffix)))
            if base not in cache or cache[base][0] != key:
                try:
                    value = summary(read_annotation(folder, base)) if key else summary({'tags': [], 'description': ''})
                except (ValueError, OSError) as exc:
                    value = {'error': str(exc)}
                cache[base] = key, value
            result[name] = cache[base][1]
        for base in cache.keys() - {os.path.splitext(name)[0] for name in images}:
            del cache[base]
    return jsonify(items=result)


@library.post('/annotation/<name>')
def save_record(name):
    folder = workspace()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('revision'), str):
        return jsonify(error='标注版本缺失'), 400
    selected(folder, {'images': [name]})
    base = os.path.splitext(name)[0]
    tags = data.get('tags')
    description = data.get('description')
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags) or not isinstance(description, str):
        return jsonify(error='标注格式无效'), 400
    if not isinstance(data.get('reviewed'), bool):
        return jsonify(error='审核状态无效'), 400
    try:
        from tageditor.ops.history import annotation_change
        with annotation_change(folder, '编辑标注', [base]):
            if not os.path.isfile(os.path.join(folder, name)):
                return jsonify(error='图片已移动'), 409
            old = read_annotation(folder, base)
            meta = {'reviewed': data['reviewed']}
            if tags != old['tags']:
                meta['tag_source'] = 'manual'
                tags = list(dict.fromkeys(item.strip().lower() for tag in tags for item in re.split(r'[,，\r\n]', tag) if item.strip()))
            if description != old['description']:
                meta['description_source'] = 'manual'
            version = update_annotation(folder, base, tags=tags, description=description, metadata=meta, expected=data['revision'])
        return jsonify(success=True, revision=version, tags=tags)
    except AnnotationConflict as exc:
        return jsonify(error=str(exc)), 409
    except (OSError, ValueError) as exc:
        return jsonify(error=str(exc)), 422
