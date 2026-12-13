"""图片标注。旧 TXT 只读兼容，所有编辑都写入 JSON。"""
import hashlib
import json
import os
from threading import RLock

from tageditor.core.config import write_text_atomic

SUFFIX = '.annotation.json'
SIDECARS = (SUFFIX, '.nl.txt', '.txt')
edit_lock = RLock()


def split_tags(text):
    return [item.strip() for item in text.replace('，', ',').split(',') if item.strip()]


def parse_txt(text):
    first, _, rest = text.replace('\r\n', '\n').replace('\r', '\n').partition('\n')
    fields = {'tags': split_tags(first)}
    if rest.strip():
        fields['description'] = rest.strip()
    return fields


def training_text(record, mode):
    tags = ', '.join(record['tags'])
    if mode == 'tags':
        return tags
    if mode != 'combined':
        raise ValueError('未知训练格式')
    description = ' '.join(line.strip() for line in record['description'].splitlines() if line.strip())
    return tags + '\n' + description if description else tags


def annotation_bases(folder):
    bases = set()
    for entry in os.scandir(folder):
        if entry.is_file():
            for suffix in SIDECARS:
                if entry.name.endswith(suffix):
                    bases.add(entry.name[:-len(suffix)])
                    break
    return bases


def _validate(record, base):
    if (not isinstance(record, dict) or not isinstance(record.get('description'), str)
            or not isinstance(record.get('metadata', {}), dict)
            or not isinstance(record.get('metadata', {}).get('scores', {}), dict)
            or not isinstance(record.get('tags'), list)
            or any(not isinstance(tag, str) or '\n' in tag or '\r' in tag for tag in record['tags'])):
        raise ValueError(f'{base}{SUFFIX} 标注格式有误')


def read_annotation(folder, base):
    path = os.path.join(folder, base)
    try:
        with open(path + SUFFIX, encoding='utf-8') as stream:
            record = json.load(stream)
        _validate(record, base)
        return record
    except FileNotFoundError:
        pass
    record = {'tags': [], 'description': ''}
    try:
        with open(path + '.txt', encoding='utf-8-sig') as stream:
            record.update(parse_txt(stream.read()))
    except FileNotFoundError:
        pass
    try:
        with open(path + '.nl.txt', encoding='utf-8-sig') as stream:
            record['description'] = stream.read().strip()
    except FileNotFoundError:
        pass
    return record


class AnnotationConflict(Exception):
    pass


def revision(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def update_annotation(folder, base, *, tags=None, description=None, expected=None, metadata=None):
    """锁住整个读改写过程，避免同时保存标签和描述时互相覆盖。"""
    with edit_lock:
        record = read_annotation(folder, base)
        if expected is not None and revision(record) != expected:
            raise AnnotationConflict(f'{base} 标注已变化，请重新加载后再操作')
        if tags is not None:
            record['tags'] = tags
        if description is not None:
            record['description'] = description
        if metadata is not None:
            record.setdefault('metadata', {}).update(metadata)
        _validate(record, base)
        write_text_atomic(os.path.join(folder, base + SUFFIX),
                          json.dumps(record, ensure_ascii=False, indent=2) + '\n')
        return revision(record)
