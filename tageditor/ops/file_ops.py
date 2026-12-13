# -*- coding: utf-8 -*-
import os
import tempfile
import uuid
from pathlib import Path
from tageditor.ops.history import change
from tageditor.core.annotations import edit_lock
from functools import wraps
from tageditor.ops.library import workspace, selected
from flask import Blueprint, request, redirect, url_for, jsonify, send_from_directory
from tageditor.core.config import allowed_file, safe_filename, is_within_directory, get_image_files
from tageditor.core.annotations import (revision, SIDECARS, SUFFIX, annotation_bases, parse_txt,
                                        read_annotation, split_tags, training_text, update_annotation)
import logging


log = logging.getLogger(__name__)

file_ops_bp = Blueprint('file_ops', __name__)


def _serialized(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        with edit_lock:
            return fn(*args, **kwargs)
    return run


def _get_image_size(file_path):
    """读取图片尺寸 (width, height)。识别不了返回 (0, 0)。

    实现已统一到 core/image_io.image_size（PIL 只读文件头 → 纯头部解析 → cv2 兜底）。

    **顺序是改过的，别退回「cv2 优先」**：`cv2.imread` 会解码整张图，而这里只需要宽高。
    批量重命名会对每张图调一次，1000 张 4K 图就是几十秒到几分钟、每张峰值 `h*w*4` 字节，
    而文件下半部分早就写好了零解码的头部解析，却因为 cv2 排在前面而**永远轮不到**。
    另外 cv2 在 Windows 上还读不了中文路径，而本项目的文件名刻意保留中文。

    cv2 仍保留为**最后**的兜底（对畸形/非常规文件最宽容）：它返回 (0, 0) 时调用方会把
    `0x0` 写进新文件名，那是「静默的错误数据」，比慢严重得多。
    """
    from tageditor.core.image_io import image_size
    return image_size(file_path)


def _sanitize_rename_name(name):
    """清洗用户输入的 name 部分（用于 {name}-{w}x{h}-编号 模板）。

    移除路径分隔符、控制字符，把 Windows/Linux 文件名非法字符替换为下划线。
    保留中文等任意 Unicode 文本，与 safe_filename 风格一致。
    限制最长 128 字符，避免超出文件系统限制。
    """
    if name is None:
        return ''
    name = str(name).replace('\x00', '')
    # 替换文件系统非法字符（Windows: \ / : * ? " < > |，Linux/macOS: /）
    for ch in '\\/:*?"<>|':
        name = name.replace(ch, '_')
    return name.strip()[:128]


# 上传后允许跳回的页面（表单里的 next 字段）。
# 白名单而非直接 redirect(next)：next 来自表单，不校验就是开放重定向漏洞。
_UPLOAD_NEXT_PAGES = {'tag_editor': 'tag_editor', 'image_editor': 'editor',
                      'prompt_tool': 'prompt_tool_page'}   # 值必须是 endpoint 名：新页面的函数是 prompt_tool_page


@file_ops_bp.route('/upload', methods=['POST'])
@_serialized
def upload_files():
    """上传文件。可选表单字段 next 指定上传后回哪个页面（默认标签编辑页）。"""
    if 'files' not in request.files:
        return redirect(request.url)

    files = request.files.getlist('files')
    upload_dir = workspace()

    imports, descriptions, images = {}, {}, []
    text_names = set()
    for file in files:
        if not file.filename:
            continue
        filename = safe_filename(file.filename)
        if allowed_file(filename, 'image'):
            images.append((filename, file))
        elif allowed_file(filename, 'text'):
            if filename.casefold() in text_names:
                return jsonify(error=f'{filename} 在本次导入中重名，请先改名'), 409
            text_names.add(filename.casefold())
            try:
                text = file.read().decode('utf-8-sig')
            except UnicodeDecodeError:
                return jsonify(error=f'{filename} 请使用 UTF-8 编码'), 400
            if filename.lower().endswith('.nl.txt'):
                descriptions[filename[:-7]] = text.strip()
            else:
                imports[filename[:-4]] = parse_txt(text)
    occupied = {os.path.splitext(name)[0].casefold(): name for name in get_image_files(upload_dir)}
    incoming = set()
    for filename, _ in images:
        key = os.path.splitext(filename)[0].casefold()
        if key in incoming or key in occupied:
            return jsonify(error=f'{filename} 已存在同名图片，请改名后再上传'), 409
        incoming.add(key)
    for base, description in descriptions.items():
        imports.setdefault(base, {})['description'] = description
    targets = [name for name, _ in images] + [base + SUFFIX for base in imports]
    try:
        with change(upload_dir, '导入图片与标注', targets):
            for base, fields in imports.items():
                meta = None
                if base.casefold() in occupied:
                    meta = {'reviewed': False}
                    if 'tags' in fields:
                        meta['tag_source'] = 'manual'
                    if 'description' in fields:
                        meta['description_source'] = 'manual'
                update_annotation(upload_dir, base, metadata=meta, **fields)
            for filename, file in images:
                file.save(os.path.join(upload_dir, filename))
    except (ValueError, OSError) as exc:
        return jsonify(error=f'导入失败：{exc}'), 422

    endpoint = _UPLOAD_NEXT_PAGES.get((request.form.get('next') or '').strip())
    return redirect(url_for(endpoint or 'tag_editor', dataset=request.args.get('dataset') or None))


@file_ops_bp.route('/get_caption/<image_name>')
def get_caption(image_name):
    """获取图片对应的标签，同时从 SQLite 查翻译返回"""
    from tageditor.translate.translation import _lookup_cn_from_db
    filename = safe_filename(image_name)
    upload_dir = os.path.abspath(workspace())
    file_path = os.path.abspath(os.path.join(upload_dir, filename))
    if not is_within_directory(file_path, upload_dir):
        return jsonify({'caption': '', 'translations': []})
    base_name = os.path.splitext(filename)[0]
    try:
        record = read_annotation(upload_dir, base_name)
    except (ValueError, OSError) as exc:
        return jsonify(error=f'{filename} 标注读取失败：{exc}'), 422
    tags = record['tags']
    known = set()
    hits = _lookup_cn_from_db(tags, known=known)
    translations = [hits.get(tag, '') for tag in tags]

    return jsonify(tags=tags, known=sorted(known), description=record['description'], metadata=record.get('metadata', {}),
                   revision=revision(record), translations=translations, caption=', '.join(tags),
                   nl_caption=record['description'])


@file_ops_bp.route('/save_caption/<image_name>', methods=['POST'])
def save_caption(image_name):
    """保存标签数组。"""
    filename = safe_filename(image_name)
    upload_dir = os.path.abspath(workspace())
    file_path = os.path.abspath(os.path.join(upload_dir, filename))
    if not is_within_directory(file_path, upload_dir):
        return jsonify({'success': False, 'error': '非法路径'}), 400

    # silent=True + 类型校验：body 是合法 JSON 数组/字符串时 get_json() 会原样返回，
    # 后面 .get() 抛 AttributeError → 500；这里直接判成 400。
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    tags = data.get('tags')
    if 'tags' not in data and isinstance(data.get('content'), str):
        tags = split_tags(data['content'])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return jsonify(success=False, error='tags 必须是字符串数组'), 400
    normalized = list(dict.fromkeys(tag.lower() for item in tags for tag in split_tags(item)))
    try:
        base = os.path.splitext(filename)[0]
        with change(upload_dir, '编辑标签', [base + SUFFIX]):
            update_annotation(upload_dir, base, tags=normalized, metadata={'tag_source': 'manual', 'reviewed': False})
    except Exception as e:
        log.error(f"保存标签文件失败: {str(e)}")
        return jsonify({'success': False, 'error': str(e)})

    return jsonify({'success': True})



@file_ops_bp.route('/save_nl_caption/<image_name>', methods=['POST'])
def save_nl_caption(image_name):
    """仅保存描述。"""
    filename = safe_filename(image_name)
    upload_dir = os.path.abspath(workspace())
    file_path = os.path.abspath(os.path.join(upload_dir, filename))
    if not is_within_directory(file_path, upload_dir):
        return jsonify({'success': False, 'error': '非法路径'}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400
    content = data.get('description', data.get('content'))
    if not isinstance(content, str):
        return jsonify({'success': False, 'error': 'content 必须是字符串'}), 400
    content = content.strip()

    base_name = os.path.splitext(filename)[0]
    try:
        with change(upload_dir, '编辑描述', [base_name + SUFFIX]):
            update_annotation(upload_dir, base_name, description=content,
                              metadata={'description_source': 'manual', 'reviewed': False})
    except Exception as e:
        log.error(f"保存自然语言描述失败: {str(e)}")
        return jsonify({'success': False, 'error': str(e)})

    return jsonify({'success': True})


_filter_cache = {}


def _read_tag_text_cached(folder, base):
    path = os.path.abspath(os.path.join(folder, base + SUFFIX))
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        _filter_cache.pop(path, None)
        return ', '.join(read_annotation(folder, base)['tags']).lower()
    key = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    hit = _filter_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    content = ', '.join(read_annotation(folder, base)['tags']).lower()
    _filter_cache[path] = (key, content)
    return content

@file_ops_bp.route('/filter_images', methods=['POST'])
def filter_images():
    """按标签内容子串过滤图片（大小写不敏感）。

    仅匹配标签。
    无关键词时返回全部图片。结果保持 get_image_files 自然排序，与列表一致。
    """
    data = request.get_json(silent=True)
    # 只读过滤接口：非 dict 一律按「无关键词」处理（返回全部），不 500
    keyword = (data.get('keyword', '') if isinstance(data, dict) else '').strip().lower()
    upload_dir = workspace()
    if not keyword:
        return jsonify({'images': get_image_files(upload_dir)})
    matches = []
    for name in get_image_files(upload_dir):
        base = os.path.splitext(name)[0]
        try:
            content = _read_tag_text_cached(upload_dir, base)
        except (OSError, ValueError) as exc:
            log.warning('无法读取 %s: %s', base, exc)
            continue
        if content is not None and keyword in content:
            matches.append(name)
    return jsonify({'images': matches})


@file_ops_bp.route('/tag_stats')
def tag_stats():
    """统计标签出现次数，附翻译。"""
    from collections import Counter
    from tageditor.translate.translation import _lookup_cn_from_db
    upload_dir = workspace()
    counter = Counter()
    total_files = 0
    for name in get_image_files(upload_dir):
        base = os.path.splitext(name)[0]
        try:
            tags = read_annotation(upload_dir, base)['tags']
        except (OSError, ValueError) as exc:
            log.warning('无法读取 %s: %s', base, exc)
            continue
        if tags:
            counter.update(tags)
            total_files += 1

    # 批量从 SQLite 查翻译
    all_tags = list(counter.keys())
    hits = _lookup_cn_from_db(all_tags)
    stats = []
    for tag, count in counter.most_common():
        entry = {'tag': tag, 'count': count}
        tr = hits.get(tag, '')
        if tr:
            entry['translation'] = tr
        stats.append(entry)

    return jsonify(stats=stats, total_files=total_files)


@file_ops_bp.route('/clear_all', methods=['POST'])
@_serialized
def clear_all():
    """按模式清空上传目录中的文件。

    请求体 JSON：
        all 删除全部，nl 仅清空描述，tags 删除全部标注并保留图片。
    返回 JSON: {removed: N}
    """
    data = request.get_json(silent=True)
    # 非 dict 的请求体（如 `[1]`、`"all"`）一律 400，**不要**回落到默认 mode。
    # 这是本应用唯一的批量删除接口，默认 mode='all' 会清空整个 uploads 目录；
    # 「参数没看懂就执行最危险的默认值」是绝不能被接受的降级路径。
    # 前端调用点只有一个（executeClear），永远发 dict，所以 400 不会误伤正常使用。
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    mode = data.get('mode')
    if not isinstance(mode, str):
        return jsonify({'error': f'mode 必须是字符串，收到 {type(mode).__name__}'}), 400
    # 不做 strip/lower 之类的宽松归一化：本接口的失败模式是「删光 uploads」，
    # 归一化会扩大命中 'all' 的输入集合（' ALL ' 会被折叠成破坏性的 'all'）。
    # 只接受精确的三个字面量，其余一律 400 由调用方自己修正。
    if mode not in ('all', 'nl', 'tags'):
        return jsonify({'error': f'未知模式: {mode!r}（只接受 all / nl / tags）'}), 400
    upload_dir = workspace()
    images = selected(upload_dir, data)
    bases = {os.path.splitext(name)[0] for name in images}
    if 'images' not in data:
        bases |= annotation_bases(upload_dir)
    targets = [base + suffix for base in bases for suffix in SIDECARS]
    if mode == 'all':
        targets += images
    if mode == 'nl':
        targets = [base + SUFFIX for base in bases]
    removed, failures = 0, []
    with change(upload_dir, '清除描述' if mode == 'nl' else '批量删除', targets):
        if mode == 'nl':
            for base in bases:
                try:
                    record = read_annotation(upload_dir, base)
                    if record['description']:
                        meta = {'reviewed': False, 'description_source': 'manual'} if 'metadata' in record else None
                        update_annotation(upload_dir, base, description='', expected=revision(record), metadata=meta)
                        removed += 1
                except (ValueError, OSError) as exc:
                    failures.append({'item': base, 'error': str(exc)})
        else:
            for name in targets:
                path = Path(upload_dir, name)
                if path.is_file():
                    path.unlink()
                    removed += 1
    return jsonify(removed=removed, failures=failures)


@file_ops_bp.route('/delete/<image_name>', methods=['POST'])
@_serialized
def delete_image(image_name):
    """删除图片以及关联标注。"""
    filename = safe_filename(image_name)
    upload_dir = os.path.abspath(workspace())
    file_path = os.path.abspath(os.path.join(upload_dir, filename))
    if not is_within_directory(file_path, upload_dir):
        return jsonify({'success': False, 'error': '非法路径'}), 400
    selected(upload_dir, {'images': [filename]})
    names = [filename] + [os.path.splitext(filename)[0] + suffix for suffix in SIDECARS]
    try:
        with change(upload_dir, '删除图片', names):
            for name in names:
                Path(upload_dir, name).unlink(missing_ok=True)
    except OSError as exc:
        return jsonify(success=False, error=str(exc)), 409
    return jsonify({'success': True})


@file_ops_bp.route('/uploads/<filename>')
def uploaded_file(filename):
    """提供上传文件的访问（带浏览器缓存，减少切换图片时的重复请求）"""
    resp = send_from_directory(workspace(), filename)
    # no-cache + ETag：浏览器每次向服务器校验，文件未变时返回 304（无内容），
    # 文件变化后（如缩放保存）自动返回新内容，无需 ?t= 参数或手动刷新。
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@file_ops_bp.route('/rename_files', methods=['POST'])
@_serialized
def rename_files():
    """批量重命名图片及其对应标签文件，格式：{name}-{width}x{height}-编号（编号从 1 开始，按文件名自然排序）。

    请求体 JSON：
        name: str   模板中的自定义名称部分（必填，清洗非法字符）
        preview: bool  预览模式：不落盘，只返回每张图的新旧文件名对照（默认 False）

    返回 JSON：
        preview=True → { preview: [{old, new, width, height}], total: N }
        preview=False→ { renamed: N, total: N, errors: 0 }
        错误 → { error: str } (HTTP 400)

    重命名采用两阶段（old → __tmp__{i} → new）避免源/目标名碰撞时互相覆盖，
    图片扩展名保留原图后缀（jpg/jpeg/gif/webp/png 均原样保留，仅改主干名），
    同名标注随之联动。
    """
    # silent=True + 类型校验：漏 Content-Type 时 Flask 兜成 HTML 错误页（415），
    # 前端按 Content-Type 分流拿不到真实提示；合法 JSON 的非对象会让 .get() 抛 500。
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    name = _sanitize_rename_name(data.get('name', ''))
    if not name:
        return jsonify({'error': '名称不能为空'}), 400

    preview = bool(data.get('preview', False))

    upload_dir = os.path.abspath(workspace())
    images = selected(upload_dir, data)  # 已按自然排序

    # 计算每张图的新文件名
    # plan: [(old_base, new_base, ext, width, height)]  ext 含点号（如 '.jpg'），保留原图格式
    plan = []
    used = set()  # 已生成的新文件名（防冲突）
    for i, filename in enumerate(images):
        old_base, ext = os.path.splitext(filename)
        w, h = _get_image_size(os.path.join(upload_dir, filename))
        # 编号从 1 开始
        num = i + 1
        new_base = f"{name}-{w}x{h}-{num}"

        # 新文件名去重：若已存在（理论上编号唯一不会冲突，但 name+尺寸相同时理论可能），
        # 追加序号后缀保证唯一
        candidate = new_base
        suffix = 1
        while candidate in used:
            suffix += 1
            candidate = f"{new_base}_{suffix}"
        new_base = candidate
        used.add(new_base)
        plan.append((old_base, new_base, ext, w, h))

    sources = {old.casefold() for old, *_ in plan}
    if len(sources) != len(plan):
        return jsonify(error='存在同名图片，共用标注，无法安全重命名'), 409
    occupied = {entry.casefold() for entry in os.listdir(upload_dir)}
    outside = {os.path.splitext(n)[0].casefold() for n in set(get_image_files(upload_dir)) - set(images)}
    if outside & (sources | {new.casefold() for _, new, *_ in plan}):
        return jsonify(error='与范围外的图片共用标注名，请更换名称'), 409
    moves = []
    prefix = '__rename_' + uuid.uuid4().hex
    for index, (old, new, ext, _, _) in enumerate(plan):
        for suffix in (ext, *SIDECARS):
            source = old + suffix
            target = new + suffix
            if target.casefold() in occupied and new.casefold() not in sources:
                return jsonify(error=f'目标已存在：{target}，请更换名称'), 409
            if source != target and os.path.isfile(os.path.join(upload_dir, source)):
                moves.append((source, f'{prefix}_{index}{suffix}', target))
    if preview:
        return jsonify({
            'preview': [
                {'old': old_base + ext, 'new': new_base + ext,
                 'width': w, 'height': h}
                for old_base, new_base, ext, w, h in plan
            ],
            'total': len(plan)
        })
    try:
        with change(upload_dir, '批量重命名', [name for move in moves for name in move]):
            for phase in (0, 1):
                for move in moves:
                    source = os.path.join(upload_dir, move[phase])
                    target = os.path.join(upload_dir, move[phase + 1])
                    if os.path.exists(target):
                        raise FileExistsError(target)
                    os.rename(source, target)
    except OSError as exc:
        return jsonify(error=f'重命名失败：{exc}', renamed=0), 409
    return jsonify(renamed=len(plan), total=len(plan), errors=0)


@file_ops_bp.route('/export_zip', methods=['POST'])
@_serialized
def export_zip():
    """将所有图片及对应的标签文件导出为 ZIP。
    请求体 JSON：
        format: tags / combined
    返回 ZIP 文件下载，标签文件名重置为与图片同名。所有文件放入 zip 内 train/ 文件夹。

    **落盘到临时文件再 send_file，不再在内存里拼整个 ZIP**：旧实现用
    `io.BytesIO` + `buf.getvalue()`，而 getvalue() 返回内部缓冲的**副本** ——
    导出 2GB 的 uploads 峰值内存约 2×ZIP，直接 MemoryError 或整机换页。
    另外图片条目改用 ZIP_STORED：JPEG/PNG 本身已压缩，DEFLATE 几乎不减小体积，
    只是白烧 CPU 和时间。
    """
    import time
    import zipfile

    from tageditor.core.config import get_image_files

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    mode = data.get('format', data.get('txt_ext', 'tags'))
    if mode == 'txt':
        mode = 'tags'
    if mode not in ('tags', 'combined'):
        return jsonify(error='未知训练格式'), 400

    upload_dir = os.path.abspath(workspace())
    images = selected(upload_dir, data)
    if not images:
        return jsonify({'error': '没有可导出的文件'}), 400
    if len({os.path.splitext(name)[0].casefold() for name in images}) != len(images):
        return jsonify(error='同名图片共用训练文本，请先更名'), 409
    texts = {}
    for name in images:
        try:
            texts[name] = training_text(read_annotation(upload_dir, os.path.splitext(name)[0]), mode)
        except (OSError, ValueError) as exc:
            return jsonify(error=f'{name} 标注损坏：{exc}'), 422

    _t0 = time.perf_counter()
    os.makedirs(_EXPORT_TMP_DIR, exist_ok=True)
    _sweep_export_tmp()  # 顺手清上次残留（见 _EXPORT_TMP_DIR 的说明）
    fd, tmp_zip = tempfile.mkstemp(prefix='tageditor_export_', suffix='.zip',
                                   dir=_EXPORT_TMP_DIR)
    os.close(fd)
    text_count = 0
    try:
        with zipfile.ZipFile(tmp_zip, 'w') as zf:
            for filename in images:
                img_path = os.path.join(upload_dir, filename)
                if not os.path.exists(img_path):
                    raise FileNotFoundError(filename)
                # 图片已压缩，STORED 即可（体积几乎相同，CPU 省一个数量级）
                zf.write(img_path, f"train/{filename}", compress_type=zipfile.ZIP_STORED)

                base = os.path.splitext(filename)[0]

                content = texts[filename]
                if content:
                    zf.writestr(f'train/{base}.txt', content.encode('utf-8'),
                                compress_type=zipfile.ZIP_DEFLATED)
                    text_count += 1
    except Exception:
        # 失败时别把半截 ZIP 留在临时目录
        try:
            os.unlink(tmp_zip)
        except OSError:
            pass
        raise

    size_mb = os.path.getsize(tmp_zip) / 1048576
    log.info(f"[导出] ZIP 完成: {len(images)} 张图 + {text_count} 个标签文件, "
             f"{size_mb:.1f}MB, 耗时 {time.perf_counter() - _t0:.1f}s")

    if data.get('prepare') is True:
        token = str(uuid.uuid4())
        os.replace(tmp_zip, os.path.join(_EXPORT_TMP_DIR, token + '_' + mode + '.zip'))
        return jsonify(download=f'/download_zip/{token}/{mode}')
    return _download(tmp_zip, mode)


@file_ops_bp.get('/download_zip/<uuid:token>/<mode>')
def download_zip(token, mode):
    if mode not in ('tags', 'combined'):
        return jsonify(error='未知训练格式'), 400
    path = os.path.join(_EXPORT_TMP_DIR, str(token) + '_' + mode + '.zip')
    if not os.path.isfile(path):
        return jsonify(error='下载已过期，请重新导出'), 404
    return _download(path, mode)


def _download(path, mode):
    from flask import send_file
    response = send_file(path, mimetype='application/zip', as_attachment=True,
                         download_name=f'tags_export_{mode}.zip')
    response.direct_passthrough = False
    response.call_on_close(lambda: _safe_unlink(path))
    return response


def _safe_unlink(path):
    try:
        os.unlink(path)
    except OSError:
        # 删不掉就留着（下面的清扫会兜住）；绝不因此让响应报错
        pass


# 导出 ZIP 的临时目录。**不能只靠 call_on_close 清理**：那依赖 WSGI 服务器
# 主动调用响应体的 close()，而实测 Flask 测试客户端就不会调（两个导出请求留下
# 两个 ZIP）；真实部署换服务器也可能变。故加一道不依赖服务器行为的兜底：
# 每次导出前顺手清掉目录里过期的残留，进程被杀/客户端断开留下的文件最多活一小时。
_EXPORT_TMP_DIR = os.path.join(tempfile.gettempdir(), 'tageditor_exports')
_EXPORT_TMP_MAX_AGE = 3600  # 秒


def _sweep_export_tmp(max_age=None):
    """删除导出临时目录里过期的 ZIP，返回删掉的数量（尽力而为，不抛异常）。"""
    import time as _time
    max_age = _EXPORT_TMP_MAX_AGE if max_age is None else max_age
    removed = 0
    try:
        now = _time.time()
        for name in os.listdir(_EXPORT_TMP_DIR):
            if not name.endswith('.zip'):
                continue
            p = os.path.join(_EXPORT_TMP_DIR, name)
            try:
                if now - os.path.getmtime(p) > max_age:
                    os.unlink(p)
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed
