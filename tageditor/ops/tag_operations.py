# -*- coding: utf-8 -*-
"""批量编辑标注中的标签数组。"""
from tageditor.ops.library import workspace, selected
from flask import Blueprint, request, jsonify
from contextlib import nullcontext
from tageditor.ops.history import annotation_change
from tageditor.core.annotations import annotation_bases, read_annotation, split_tags, update_annotation
import logging
import os
from tageditor.core.annotations import revision


def _bases(folder, data):
    if "images" not in data:
        return annotation_bases(folder)
    return [os.path.splitext(name)[0] for name in selected(folder, data)]


log = logging.getLogger(__name__)

tag_ops_bp = Blueprint('tag_operations', __name__)




def _json_body():
    """取请求体并保证是 dict。非法时返回 (None, 错误响应)。

    `request.get_json()` 对**非 JSON** 的 body 会由 Flask 兜成 400，
    但对**合法 JSON 的非对象**（如 `[1,2]`、`"abc"`）会原样返回
    list/str，随后 `.get(...)` 直接抛 AttributeError → 500。
    本模块两个路由都是「一改全改」，绝不能带着未校验的参数往下走。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, (jsonify({'error': '请求体必须是 JSON 对象'}), 400)
    return data, None


@tag_ops_bp.route('/prepend_tags', methods=['POST'])
def prepend_tags():
    """为所有标签文件添加触发词（开头或末尾）。

    幂等：已经以该触发词开头（或结尾）的文件会跳过，重复点击不会累积。
    返回 {updated, skipped, errors}。
    """
    data, err = _json_body()
    if err:
        return err
    triggers = data.get('triggers')
    if not isinstance(triggers, str):
        return jsonify({'error': 'triggers 必须是字符串'}), 400
    triggers = triggers.strip().strip(',')
    if not triggers:
        return jsonify({'error': '触发词不能为空'}), 400

    position = data.get('position', 'start')
    if position not in ('start', 'end'):
        return jsonify({'error': "position 只能是 'start' 或 'end'"}), 400

    upload_dir = workspace()
    updated = skipped = errors = 0
    requested = split_tags(triggers)
    failures = []
    bases = _bases(upload_dir, data)
    with annotation_change(upload_dir, '添加触发词', bases):
        for base in bases:
            try:
                record = read_annotation(upload_dir, base)
                existing = record['tags']
                seen = {tag.lower() for tag in existing}
                additions = []
                for tag in requested:
                    if tag.lower() not in seen:
                        additions.append(tag)
                        seen.add(tag.lower())
                if not existing or not additions:
                    skipped += 1
                    continue
                tags = existing + additions if position == 'end' else additions + existing
                update_annotation(upload_dir, base, tags=tags, expected=revision(record),
                                  metadata={'tag_source': 'manual', 'reviewed': False})
                updated += 1
            except Exception as e:
                # 单个文件失败不影响其余：全目录批量操作里，一个坏文件不该让整批中断，
                # 但要计数并向用户汇报，不能像原先那样静默吞掉。
                errors += 1
                failures.append(dict(item=base, error=str(e)))
                log.error(f"[prepend_tags] 处理失败 {base}: {e}")

    return jsonify({'updated': updated, 'skipped': skipped, 'errors': errors, 'failures': failures})


@tag_ops_bp.route('/find_replace', methods=['POST'])
def find_replace():
    """在所有标注中查找并替换标签。

    匹配是**整项精确匹配**（`solo` 不会命中 `solo_focus`）。
    replace 为空 = 删除该标签（原有行为，前端会提示确认）。
    preview=True 时只统计不落盘。
    """
    data, err = _json_body()
    if err:
        return err
    find_text = data.get('find')
    if not isinstance(find_text, str) or not find_text.strip():
        return jsonify({'error': '查找内容不能为空'}), 400
    find_text = find_text.strip()

    replace_raw = data.get('replace', '')
    if not isinstance(replace_raw, str):
        return jsonify({'error': 'replace 必须是字符串'}), 400
    replace_text = replace_raw.strip()

    preview = bool(data.get('preview', False))

    # 替换文本里含逗号会把一个标签拆成多个（如 'a, b'）。这是用户可能真的想要的，
    # 但静默发生会让人以为只是改了个名，所以显式回报，由前端决定是否提示。
    replace_into_multiple = ',' in replace_text or '，' in replace_text

    upload_dir = workspace()
    updated_files = replaced_count = errors = 0
    failures = []
    bases = _bases(upload_dir, data)
    with nullcontext() if preview else annotation_change(upload_dir, '替换标签', bases):
        for base in bases:
            try:
                record = read_annotation(upload_dir, base)
                tags = record['tags']

                new_tags = []
                changed = False
                for tag in tags:
                    # 精确匹配（大小写敏感，与前端统计表的展示口径一致）
                    if tag == find_text:
                        replaced_count += 1
                        changed = True
                        if replace_text:
                            # 替换文本本身可能含逗号 → 展开成多个标签
                            new_tags.extend(t.strip() for t in
                                            replace_text.replace('，', ',').split(',') if t.strip())
                        # 空 replace：该项直接丢弃（= 删除标签）
                    else:
                        new_tags.append(tag)
                if not changed:
                    continue
                if not preview:
                    update_annotation(upload_dir, base, tags=new_tags, expected=revision(record),
                                      metadata={'tag_source': 'manual', 'reviewed': False})
                updated_files += 1
            except Exception as e:
                errors += 1
                failures.append(dict(item=base, error=str(e)))
                log.error(f"[find_replace] 处理失败 {base}: {e}")

    return jsonify({'updated_files': updated_files, 'replaced': replaced_count,
                    'errors': errors, 'failures': failures, 'preview': preview,
                    'replace_into_multiple': replace_into_multiple})
