# -*- coding: utf-8 -*-
import os
import time
from threading import RLock
from concurrent.futures import ThreadPoolExecutor
from tageditor.image.predictions import vocabulary, save_scores, thresholds
from tageditor.ops.history import annotation_change

model_lock = RLock()
# ONNX Runtime 的 CUDA 会话始终在同一线程上创建、运行和销毁。
_wd_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='wd14')
import numpy as np
from tageditor.ops.library import workspace, selected
from flask import request, Blueprint, jsonify, current_app, Response
from tageditor.core.config import get_vision_config, get_wd14_config, get_image_files, get_prompt
from tageditor.core.annotations import read_annotation, update_annotation, revision
from tageditor.core.llm_metrics import log_llm_usage
from tageditor.core.sse_utils import sse_event
import logging


log = logging.getLogger(__name__)

tagger_bp = Blueprint('tagger', __name__)

# WD14 模型缓存（首次加载后常驻内存）。只读缓存，无并发一致性问题；
# 但多进程部署时每个 worker 会各自加载一份模型到显存，建议单 worker 运行。
_wd14_model_cache = {'session': None, 'label_df': None, 'model_name': None}

# WD14 批量推理的 batch 大小：攒多张一次 session.run，显著减少单张推理的固定开销
WD14_BATCH_SIZE = 8


def wd14_preprocess_image(image_path):
    """WD14 图像预处理：读取 → RGBA转白底BGR → 填充正方形 → 缩放448x448 → float32

    读取必须走 `imread_any`：`cv2.imread` 在 Windows 上对含中文的路径直接返回 None，
    而本项目的 safe_filename() 是刻意保留中文的 → 中文名图片会整批打标失败
    （症状是 `ValueError: 无法读取图像`）。详见 core/image_io.py 的模块说明。
    """
    import cv2
    from tageditor.core.image_io import imread_any
    img = imread_any(image_path, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError(f"无法读取图像: {image_path}")

    if img.ndim == 3 and img.shape[2] == 4:
        alpha = img[:, :, 3:4] / 255.0
        img = img[:, :, :3] * alpha + 255.0 * (1.0 - alpha)
        img = img.astype(np.uint8)
    elif img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)

    h, w = img.shape[:2]
    size = max(h, w, 448)
    pad_h = (size - h) // 2
    pad_w = (size - w) // 2
    canvas = np.ones((size, size, 3), dtype=np.uint8) * 255
    canvas[pad_h:pad_h+h, pad_w:pad_w+w] = img

    interp = cv2.INTER_AREA if size > 448 else cv2.INTER_CUBIC
    canvas = cv2.resize(canvas, (448, 448), interpolation=interp)
    return canvas.astype(np.float32)[np.newaxis, ...]


def wd14_load_model(model_path):
    with model_lock:
        return _wd_worker.submit(_load_wd14, model_path).result()


def release_wd14():
    def release():
        global _wd14_model_cache
        _wd14_model_cache = {'session': None, 'label_df': None, 'model_name': None}
    with model_lock:
        _wd_worker.submit(release).result()


def _run_batch(session, input_name, batch):
    try:
        with model_lock:
            return _wd_worker.submit(session.run, None, {input_name: batch}).result()[0]
    except Exception as exc:
        if len(batch) == 1 or not any(x in str(exc).lower() for x in ('memory', 'alloc', 'oom', 'cuda')):
            raise
        mid = len(batch) // 2
        return np.concatenate([_run_batch(session, input_name, part) for part in (batch[:mid], batch[mid:])])


def _load_wd14(model_path):
    """加载本地 WD14 ONNX 模型和标签文件，结果缓存到全局变量"""
    global _wd14_model_cache
    if _wd14_model_cache['session'] is not None and _wd14_model_cache['model_name'] == model_path:
        return _wd14_model_cache

    import onnxruntime
    if os.name == 'nt' and hasattr(onnxruntime, 'preload_dlls'):
        # 直接加载 PyTorch 附带的 CUDA 动态库，避免在推理线程初始化整个 torch。
        from importlib.util import find_spec
        spec = find_spec('torch')
        if spec and spec.origin:
            try:
                onnxruntime.preload_dlls(directory=os.path.join(os.path.dirname(spec.origin), 'lib'))
            except (OSError, RuntimeError) as exc:
                log.warning('无法预加载 CUDA 库：%s', exc)
    import pandas as pd

    onnx_path = os.path.join(model_path, 'model.onnx')
    csv_path = os.path.join(model_path, 'selected_tags.csv')
    if not os.path.exists(onnx_path):
        raise FileNotFoundError(f"模型文件不存在: {onnx_path}")
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"标签文件不存在: {csv_path}")

    providers = ['CUDAExecutionProvider', 'CPUExecutionProvider']
    session = onnxruntime.InferenceSession(onnx_path, providers=providers)
    label_df = pd.read_csv(csv_path)

    _wd14_model_cache = {'session': session, 'label_df': label_df, 'model_name': model_path}
    log.info(f"[WD14] 模型加载完成: {model_path}, providers: {session.get_providers()}")
    return _wd14_model_cache


def wd14_filter_tags(label_df, probabilities, general_threshold, character_threshold):
    """按阈值过滤标签，返回标签列表。"""
    tags = []
    for i, row in label_df.iterrows():
        category = row['category']
        if category == 9:
            continue
        prob = float(probabilities[i])
        threshold = character_threshold if category == 4 else general_threshold
        if prob >= threshold:
            tag_name = row['name'].replace('_', ' ')
            tags.append(tag_name)
    return tags


def _pending_images(upload_dir, field, options=None):
    options = options or {}
    images = selected(upload_dir, options)
    pending, failures = {}, []
    for filename in images:
        try:
            record = read_annotation(upload_dir, os.path.splitext(filename)[0])
            manual = record.get('metadata', {}).get('tag_source' if field == 'tags' else 'description_source') == 'manual'
            if manual and options.get('protect', True):
                continue
            if not record[field] or options.get('strategy') in ('overwrite', 'merge'):
                pending[filename] = revision(record)
        except (OSError, ValueError) as exc:
            failures.append({'item': filename, 'error': str(exc)})
    return images, pending, failures


def _collect_untagged(upload_dir):
    images, pending, _ = _pending_images(upload_dir, 'tags')
    return images, list(pending)


@tagger_bp.route('/auto_tag_wd14', methods=['POST'])
def auto_tag_wd14():
    """批量自动打标（WD14 本地模型，SSE 流式）：对无标签的图片使用 WD14 tagger 生成标签"""
    cfg = get_wd14_config()
    upload_dir = workspace()

    options = request.get_json(silent=True)
    if not isinstance(options, dict):
        return jsonify(error='打标参数无效'), 400
    try:
        thresholds(options)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    all_images, versions, failures = _pending_images(upload_dir, 'tags', options)
    to_tag = list(versions)
    skipped = len(all_images) - len(to_tag) - len(failures)

    if not to_tag:
        if failures:
            return jsonify(error='标注读取失败：' + '、'.join(item['item'] for item in failures), failures=failures), 422
        return jsonify({'tagged': 0, 'skipped': skipped, 'errors': [], 'message': '所有图片已有标签'})

    total = len(to_tag)
    log.info(f"[WD14] 开始自动打标: 共 {total} 张待处理, {skipped} 张已有标签跳过")

    def generate():
        tagged = 0
        error_count = len(failures)
        for failure in failures:
            yield sse_event('error', failure)
        done = 0  # 已处理张数（含失败），用于进度推送

        try:
            yield sse_event('progress', {'current': 0, 'total': total, 'item': '正在加载 WD14 模型...'})

            try:
                model_cache = wd14_load_model(cfg['model_path'])
            except Exception as e:
                yield sse_event('fatal', {'error': f'WD14 模型加载失败: {str(e)}'})
                return

            session = model_cache['session']
            label_df = model_cache['label_df']
            input_name = session.get_inputs()[0].name
            if 'vocabulary' not in model_cache:
                model_cache['vocabulary'] = [(str(row['name']).replace('_', ' '), int(row['category']))
                                             for _, row in label_df.iterrows()]
            vocab = vocabulary(upload_dir, model_cache['vocabulary'])

            for batch_start in range(0, total, WD14_BATCH_SIZE):
                batch_files = to_tag[batch_start:batch_start + WD14_BATCH_SIZE]
                batch_idx = batch_start // WD14_BATCH_SIZE + 1
                total_batches = (total + WD14_BATCH_SIZE - 1) // WD14_BATCH_SIZE
                log.info(f"[WD14] 批次 {batch_idx}/{total_batches} ({len(batch_files)} 张)")

                # 预处理阶段：逐张解码+缩放，失败的单独记错并跳过（不进 batch）
                imgs = []
                ok_files = []
                for filename in batch_files:
                    try:
                        imgs.append(wd14_preprocess_image(os.path.join(upload_dir, filename)))
                        ok_files.append(filename)
                    except Exception as e:
                        done += 1
                        error_count += 1
                        log.error(f"[WD14] ✗ {filename}: 预处理失败 — {e}")
                        yield sse_event('progress', {'current': done, 'total': total, 'item': filename})
                        yield sse_event('error', {'item': filename, 'error': str(e)})

                if not imgs:
                    log.error(f"[WD14] 批次 {batch_idx}: 全部预处理失败，跳过")
                    continue

                # 批量推理：(N,448,448,3) -> (N, num_tags)
                try:
                    batch_input = np.concatenate(imgs, axis=0)
                    probs_batch = _run_batch(session, input_name, batch_input)
                    log.info(f"[WD14] 批次 {batch_idx}: 推理完成 ({len(ok_files)} 张)")
                except Exception as e:
                    # 整批推理失败，逐张报错
                    log.error(f"[WD14] 批次 {batch_idx}: 批量推理失败 — {e}")
                    for filename in ok_files:
                        done += 1
                        error_count += 1
                        yield sse_event('progress', {'current': done, 'total': total, 'item': filename})
                        yield sse_event('error', {'item': filename, 'error': str(e)})
                    continue

                # 逐张过滤+写标签（进度仍逐张推送）
                for k, filename in enumerate(ok_files):
                    done += 1
                    yield sse_event('progress', {'current': done, 'total': total, 'item': filename})
                    try:
                        tag_count = save_scores(upload_dir, filename, versions[filename], vocab, probs_batch[k], options)
                        if tag_count:
                            log.info(f"[WD14] ✓ {filename} → {tag_count} 个标签")
                            tagged += 1
                        else:
                            error_count += 1
                            log.error(f"[WD14] ✗ {filename}: 未产生有效标签")
                            yield sse_event('error', {'item': filename, 'error': '未产生有效标签'})
                    except Exception as e:
                        error_count += 1
                        log.error(f"[WD14] ✗ {filename}: {e}")
                        yield sse_event('error', {'item': filename, 'error': str(e)})

            log.info(f"[WD14] 完成: {tagged} 张成功, {skipped} 张跳过, {error_count} 张失败")
            yield sse_event('complete', {'tagged': tagged, 'skipped': skipped, 'errors': error_count})
        except Exception as e:
            # 生成器级别的未预期异常：发 fatal，前端能正常收尾
            yield sse_event('fatal', {'error': f'WD14 自动打标异常终止: {e}'})

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@tagger_bp.route('/auto_caption_vlm', methods=['POST'])
def auto_caption_vlm():
    """批量生成自然语言描述（SSE 流式）：先读取已有 标签作为参考，
    送入 VLM 将结构化标签"翻译"为连贯的自然语言描述。

    核心思路：让 VLM 扮演"翻译官"而非"创作者"——把已有的结构化标签翻译成自然语言。
    无 标签的图片仅靠 VLM 看图直接描述。
    """
    vcfg = get_vision_config()
    if not vcfg['api_url'] or not vcfg['model']:
        return jsonify({'error': '未配置视觉模型（LLM_VISION_API_URL / LLM_VISION_MODEL）'}), 400

    # 描述提示词：统一从 prompts/ 目录读取（vlm_caption.txt），必填
    caption_prompt = get_prompt('vlm_caption')
    if not caption_prompt:
        return jsonify({'error': '未配置 VLM 描述提示词，请创建 prompts/vlm_caption.txt'}), 400

    upload_dir = workspace()
    options = request.get_json(silent=True)
    if not isinstance(options, dict):
        return jsonify(error='打标参数无效'), 400
    all_images, versions, failures = _pending_images(upload_dir, 'description', options)
    to_process = list(versions)
    skipped = len(all_images) - len(to_process) - len(failures)

    if not to_process:
        if failures:
            return jsonify(error='标注读取失败：' + '、'.join(item['item'] for item in failures), failures=failures), 422
        return jsonify({'tagged': 0, 'skipped': skipped, 'empty': 0, 'errors': [],
                        'message': '所有图片已有自然语言描述'})

    total = len(to_process)
    log.info(f"[VLM] 开始生成自然语言描述: 共 {total} 张待处理, {skipped} 张已有描述跳过")

    from openai import OpenAI
    client = OpenAI(base_url=vcfg['api_url'], api_key=vcfg['api_key'])

    def generate():
        tagged = 0
        error_count = len(failures)
        for failure in failures:
            yield sse_event('error', failure)
        empty_count = 0
        try:
            yield sse_event('progress', {'current': 0, 'total': total,
                            'item': '正在准备处理...'})

            for idx, filename in enumerate(to_process, start=1):
                yield sse_event('progress', {'current': idx, 'total': total, 'item': filename})
                file_path = os.path.join(upload_dir, filename)

                try:
                    base = os.path.splitext(filename)[0]
                    ref_tags = ', '.join(read_annotation(upload_dir, base)['tags'])

                    # Step 2: VLM 生成自然语言描述
                    # 统一走 encode_for_vlm：超 4MB / 超 1536px 就缩到 1536 并转 JPEG q90。
                    # 早先这里是 `base64.b64encode(f.read())` **原图直送**，同一台后端上
                    # prompt_tool 压、这里不压 —— 4096² 约 21k vision token，1536² 约 3.0k，
                    # 单图差一万多 token（本地是 prefill 时间，云端是钱），
                    # 还可能因超服务端 body 上限而整张失败。
                    from tageditor.core.image_io import encode_for_vlm
                    with open(file_path, 'rb') as f:
                        img_raw = f.read()
                    _img_warns = []
                    img_b64, img_mime = encode_for_vlm(
                        img_raw, os.path.splitext(filename)[1], warnings=_img_warns)
                    for _w in _img_warns:
                        log.info(f"[VLM] {filename}: {_w}")

                    user_content = [
                        {'type': 'image_url',
                         'image_url': {'url': f'data:{img_mime};base64,{img_b64}'}},
                    ]

                    if ref_tags:
                        user_content.append({
                            'type': 'text',
                            'text': 'Reference tags:\n' + ref_tags
                        })

                    # 思考模式与正式回答共享 max_tokens：推理模型（DeepSeek 等）默认开启思考，
                    # 额度被 reasoning_content 吃光后 content 为空、finish_reason=length。
                    # 本任务只要 2~3 个短句（约 40 token），思考纯属浪费，默认关闭。
                    extra = {}
                    if vcfg['thinking'] not in ('on', 'true', '1', 'enabled'):
                        extra['extra_body'] = {'thinking': {'type': 'disabled'}}

                    _t0 = time.perf_counter()
                    response = client.chat.completions.create(
                        model=vcfg['model'],
                        messages=[
                            {'role': 'system', 'content': caption_prompt},
                            {'role': 'user', 'content': user_content}
                        ],
                        temperature=0.7,
                        max_tokens=vcfg['max_tokens'],
                        # 必须显式传 timeout：openai SDK 默认是 600s（10 分钟），
                        # 一个卡死的端点会把这批任务整体挂住十分钟且没有任何日志。
                        # 与 prompt_tool.py 的 PROMPT_TOOL_TIMEOUT 同口径（config.py 的 LLM_VISION_TIMEOUT）。
                        timeout=vcfg.get('timeout') or 180,
                        **extra,
                    )
                    # 指标：单图 VLM 的耗时与 token（usage 由端点返回，不额外花钱）
                    log_llm_usage('VLM描述', vcfg['model'], time.perf_counter() - _t0, response,
                                  note=f'file={filename}')

                    description = (response.choices[0].message.content or '').strip()
                    if not description:
                        finish = response.choices[0].finish_reason
                        # 推理模型（如 Qwen3.5 Vision）可能把 token 全花在思考上，未输出正式回答
                        has_reasoning = hasattr(response.choices[0].message, 'reasoning_content') and response.choices[0].message.reasoning_content
                        if has_reasoning:
                            log.warning(f"[VLM] △ {filename}: 模型在思考中，未生成正式描述, finish={finish}, "
                                  f"max_tokens={vcfg['max_tokens']}（LLM_VISION_THINKING={vcfg['thinking']}，"
                                  f"调大 LLM_VISION_MAX_TOKENS 或关闭思考）")
                        else:
                            log.warning(f"[VLM] △ {filename}: 描述为空, finish={finish}")
                        empty_count += 1
                        yield sse_event('error', {
                            'item': filename,
                            'error': f'模型未生成描述（finish={finish}），该图仍没有描述，需重试或人工补写'
                        })
                        continue

                    with annotation_change(upload_dir, 'VLM 生成描述', [base]):
                        if not os.path.isfile(file_path):
                            raise ValueError('图片已移动')
                        update_annotation(upload_dir, base, description=description,
                                          metadata={'description_source': 'vlm', 'reviewed': False},
                                          expected=versions[filename])
                    log.info(f"[VLM] ✓ {filename} → {len(description)} 字符")
                    tagged += 1

                except Exception as e:
                    error_count += 1
                    log.error(f"[VLM] ✗ {filename}: {e}")
                    yield sse_event('error', {'item': filename, 'error': str(e)})

            log.info(f"[VLM] 完成: {tagged} 张成功, {skipped} 张已有描述跳过, "
                     f"{empty_count} 张模型未产出, {error_count} 张失败")
            # 新增 empty 明确区分「模型什么都没出」。
            yield sse_event('complete', {'tagged': tagged, 'skipped': skipped,
                                         'empty': empty_count, 'errors': error_count})
        except Exception as e:
            yield sse_event('fatal', {'error': f'描述生成异常终止: {e}'})

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

