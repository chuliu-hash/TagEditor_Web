"""按数据集记录文件变更。恢复之前核对当前内容，防止覆盖后续编辑。"""
import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from flask import Blueprint, jsonify, request
from tageditor.core.annotations import edit_lock, SUFFIX
from tageditor.core.config import write_text_atomic
from tageditor.ops.library import workspace

history = Blueprint('history', __name__)


def _digest(path):
    if not path.is_file():
        return None
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def _check(root, name):
    if not name or Path(name).name != name or name in ('.', '..') or (root / name).is_symlink():
        raise ValueError('无效的历史文件名')
    return root / name


def _copy(path, dst):
    tmp = dst.parent / ('.' + uuid.uuid4().hex + '.tmp')
    try:
        shutil.copy2(path, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _snapshot(root, names, directory):
    directory.mkdir(parents=True)
    result = {}
    for name in names:
        path = _check(root, name)
        if path.is_file():
            shutil.copy2(path, directory / name)
        result[name] = _digest(directory / name)
    return result


def _restore(root, directory, state):
    for name, digest in state.items():
        path = _check(root, name)
        if digest is None:
            path.unlink(missing_ok=True)
        elif _digest(path) != digest:
            _copy(directory / name, path)


def _entries(root):
    return sorted((root / '.history').glob('*/change.json'), reverse=True)


def _write(path, data):
    write_text_atomic(str(path), json.dumps(data, ensure_ascii=False))


@contextmanager
def change(folder, label, names):
    """只备份本次会修改的文件。异常或历史落盘失败时还原。"""
    root = Path(folder)
    with edit_lock:
        directory = root / '.history' / f'{time.time_ns()}-{uuid.uuid4().hex}'
        keep = False
        try:
            before = _snapshot(root, dict.fromkeys(names), directory / 'before')
            try:
                yield
                after = {name: _digest(root / name) for name in before}
                changed = [name for name in before if before[name] != after[name]]
                if not changed:
                    return
                for name in before.keys() - set(changed):
                    (directory / 'before' / name).unlink(missing_ok=True)
                data = dict(label=label, time=time.time(), undone=False,
                            before={n: before[n] for n in changed}, after={n: after[n] for n in changed})
                _write(directory / 'change.json', data)
                keep = True
            except BaseException:
                keep = True
                _restore(root, directory / 'before', before)
                keep = False
                raise
        finally:
            if not keep:
                shutil.rmtree(directory, ignore_errors=True)
                try:
                    directory.parent.rmdir()
                except OSError:
                    pass


def annotation_change(folder, label, bases):
    return change(folder, label, (base + SUFFIX for base in bases))


@history.route('/history', methods=['GET', 'POST'])
def manage_history():
    root = Path(workspace())
    with edit_lock:
        paths = _entries(root)
        if request.method == 'GET':
            items = []
            for path in paths:
                record = json.loads(path.read_text(encoding='utf8'))
                items.append(dict(id=path.parent.name, label=record['label'], time=record['time'],
                                  count=len(record['before']), undone=record['undone']))
            return jsonify(items=items)
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get('action') not in ('undo', 'redo'):
            return jsonify(error='请选择撤销或重做'), 400
        path = next((p for p in paths if p.parent.name == data.get('id')), None)
        if not path:
            return jsonify(error='找不到历史记录'), 404
        record = json.loads(path.read_text(encoding='utf8'))
        undo = data['action'] == 'undo'
        if record['undone'] == undo:
            return jsonify(error='历史状态已改变'), 409
        src, dst = ('after', 'before') if undo else ('before', 'after')
        for name, digest in record[src].items():
            if _digest(_check(root, name)) != digest:
                return jsonify(error=f'{name} 已发生变化，请先撤销后续编辑'), 409
            if _digest(path.parent / dst / name) != record[dst][name]:
                return jsonify(error=f'{name} 的备份不完整'), 409
        backup = path.parent / src
        if not backup.exists():
            try:
                _snapshot(root, record[src], backup)
            except OSError:
                shutil.rmtree(backup, ignore_errors=True)
                raise
        try:
            _restore(root, path.parent / dst, record[dst])
            record['undone'] = undo
            _write(path, record)
        except OSError:
            _restore(root, backup, record[src])
            raise
    return jsonify(success=True)
