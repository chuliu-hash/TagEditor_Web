"""每个数据集一个后台任务。批次边界写检查点，服务重启后可继续。"""
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock, Thread
from flask import Blueprint, current_app, jsonify, request
from tageditor.core.config import write_text_atomic
from tageditor.ops.library import selected, workspace
from tageditor.image.predictions import thresholds
from tageditor.image.tagger import WD14_BATCH_SIZE

jobs = Blueprint('jobs', __name__)
_lock = RLock()
_active = {}
_vision = ThreadPoolExecutor(max_workers=2, thread_name_prefix='caption')


def _store(folder, job):
    write_text_atomic(str(Path(folder, '.job.json')), json.dumps(job, ensure_ascii=False))


def _load(folder):
    if folder in _active:
        return _active[folder]
    path = Path(folder, '.job.json')
    if not path.is_file():
        return None
    job = json.loads(path.read_text(encoding='utf8'))
    if job['state'] in ('running', 'pausing', 'cancelling'):
        job['state'] = 'cancelled' if job['state'] == 'cancelling' else 'paused'
    return job


def _public(job):
    if job is None:
        return jsonify(job=None)
    info = {k:v for k,v in job.items() if k not in ('pending', 'options')}
    done = info['total'] - len(job['pending'])
    speed = done / max(0.01, info['elapsed'])
    return jsonify(job=dict(info, done=done, speed=round(speed, 2),
                            eta=round(len(job['pending']) / speed) if speed else None))


def _execute(app, dataset, options, kind, names):
    endpoint = '/auto_tag_wd14' if kind == 'wd14' else '/auto_caption_vlm'
    failures, skipped = [], 0
    try:
        with app.test_request_context(endpoint, method='POST', query_string={'dataset': dataset},
                                      json=dict(options, images=names)):
            response = app.full_dispatch_request()
            try:
                if response.is_json:
                    data = response.get_json()
                    if data.get('error'):
                        raise ValueError(data['error'])
                    return [], data['skipped']
                if response.mimetype != 'text/event-stream':
                    raise ValueError('任务响应异常')
                for event in response.response:
                    name, raw = event.strip().split('\n', 1)
                    data = json.loads(raw[6:])
                    if name == 'event: error':
                        failures.append(data)
                    elif name == 'event: fatal':
                        raise ValueError(data['error'])
                    elif name == 'event: complete':
                        return failures, data['skipped']
                raise ValueError('任务意外中断')
            finally:
                response.close()
    except Exception as exc:
        return [dict(item=n, error=str(exc)) for n in names], 0


def _worker(app, dataset, folder, job):
    try:
        while True:
            with _lock:
                if not job['pending'] or job['state'] != 'running':
                    break
                vision = job['kind'] == 'caption'
                names = job['pending'][:2 if vision else WD14_BATCH_SIZE]
                job['item'] = '、'.join(names)
            start = time.monotonic()
            args = app, dataset, job['options'], job['kind']
            if vision:
                futures = [_vision.submit(_execute, *args, [name]) for name in names]
                results = [f.result() for f in futures]
            else:
                results = [_execute(*args, names)]
            with _lock:
                for failures, skipped in results:
                    job['failures'].extend(failures)
                    job['skipped'] += skipped
                del job['pending'][:len(names)]
                job['elapsed'] += time.monotonic() - start
                _store(folder, job)
    except Exception as exc:
        job.update(state='pausing', message=str(exc))
    finally:
        with _lock:
            job['state'] = ('cancelled' if job['state'] == 'cancelling' else
                            'paused' if job['pending'] else 'complete')
            job['item'] = ''
            _active.pop(folder, None)
            _store(folder, job)


@jobs.route('/jobs', methods=['POST','GET'])
def manage():
    folder = workspace()
    with _lock:
        job = _load(folder)
        if request.method == 'GET':
            return _public(job)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error='参数无效'), 400
        action = data.get('action')
        if action != 'start' and (not job or job['id'] != data.get('id')):
            return jsonify(error='任务已变化'), 409
        if folder in _active:
            if action not in ('pause','cancel'):
                return jsonify(error='已有任务，请先等待或暂停'), 409
            job['state'] = 'pausing' if action == 'pause' else 'cancelling'
            _store(folder, job)
            return _public(job)
        if action == 'start':
            if job and job['state'] == 'paused':
                return jsonify(error='请继续或取消暂停的任务'), 409
            if data.get('kind') not in ('wd14','caption') or 'images' not in data:
                return jsonify(error='请选择任务和图片'), 400
            strategy = data.get('strategy', 'missing')
            if strategy not in ('merge','overwrite','missing') or (strategy == 'merge' and data['kind'] == 'caption'):
                return jsonify(error='仅 WD14 支持合并'), 400
            try:
                options = dict(thresholds(data), strategy=strategy, protect=data.get('protect') is not False)
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            names = selected(folder, data)
            job = dict(kind=data['kind'], options=options, pending=names, failures=[], total=len(names),
                       elapsed=0, skipped=0, item='', id=uuid.uuid4().hex)
        elif action == 'retry' and job['failures'] and job['state'] != 'paused':
            names = list(dict.fromkeys(f['item'] for f in job['failures']))
            job.update(pending=names, failures=[], total=len(names), elapsed=0, skipped=0, id=uuid.uuid4().hex)
        elif action == 'cancel' and job['state'] == 'paused':
            job['state'] = 'cancelled'
            _store(folder, job)
            return _public(job)
        elif action != 'resume' or job['state'] != 'paused':
            return jsonify(error='当前任务不支持该操作'), 409
        job.update(state='running', message='')
        _store(folder, job)
        _active[folder] = job
        Thread(target=_worker, daemon=True, args=(current_app._get_current_object(),
               request.args.get('dataset',''), folder, job)).start()
        return _public(job)
