# -*- coding: utf-8 -*-
import os
from tageditor.ops.library import library, workspace
from flask import Flask, render_template, jsonify
from tageditor.ops.jobs import jobs
from tageditor.image.predictions import predictions
from tageditor.ops.history import history
from tageditor.ops.quality import quality
from tageditor.core.config import load_env, get_image_files
from tageditor.translate.translation import translation_bp
from tageditor.image.tagger import tagger_bp
from tageditor.ops.file_ops import file_ops_bp
from tageditor.ops.tag_operations import tag_ops_bp
from tageditor.image.image_editor import image_editor_bp
from tageditor.translate.prompt_tool import prompt_tool_bp
from tageditor.translate.prompt_workspace import prompt_workspace_bp, configure as configure_workspace
import logging

# 日志必须在其它模块开始打日志之前配好。放在这里（import 之后、建 app 之前）：
# 各模块的 logger 是模块级 `logging.getLogger(__name__)`，本身不触发输出，
# 所以只要在第一次真正写日志（下面 load_env / 预热线程）之前配置即可。
from tageditor.core.logging_setup import setup_logging
setup_logging()

log = logging.getLogger(__name__)

app = Flask(__name__)

UPLOAD_FOLDER = 'uploads'
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 256 * 1024 * 1024  # 256MB

# 提示词优化器的会话存储：与 uploads/ **完全独立** —— 那边是标签编辑的素材
# （图片 + .txt + .nl.txt），这边是「图 + 输入 + 产出」整体成会话，互不影响。
#
# 用模块级 configure() 而不是 app.config：会话落盘发生在 SSE 生成器内部，
# 那时请求上下文已拆，读 current_app 会抛 Working outside of application context。
configure_workspace(os.environ.get('PROMPT_WORKSPACE_DIR', 'prompt_workspace'))

if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

load_env()

app.register_blueprint(library)
app.register_blueprint(history)
app.register_blueprint(jobs)
app.register_blueprint(predictions)
app.register_blueprint(quality)


@app.errorhandler(400)
@app.errorhandler(409)
def invalid_operation(error):
    return jsonify(error=error.description), error.code


app.register_blueprint(translation_bp)
app.register_blueprint(tagger_bp)
app.register_blueprint(file_ops_bp)
app.register_blueprint(tag_ops_bp)
app.register_blueprint(image_editor_bp)
app.register_blueprint(prompt_tool_bp)
app.register_blueprint(prompt_workspace_bp)


@app.route('/')
def index():
    """Danbooru 标签查询页面（wiki 风格，搜索本地标签数据库）"""
    return render_template('danbooru_wiki.html')


@app.route('/tag_editor')
def tag_editor():
    """标签编辑主页"""
    images = get_image_files(workspace())
    return render_template('tag_editor.html', images=images, image_count=len(images))


@app.route('/img_editor')
def editor():
    """图片编辑器页面"""
    images = get_image_files(workspace())
    return render_template('image_editor.html', images=images, image_count=len(images))


@app.route('/prompt_tool')
def prompt_tool_page():
    """提示词优化器页面（参考图工作区 + 提示词 + 优化要求 → 结合标签库重调提示词）。

    **不注入 uploads/ 的图片列表** —— 本页与标签编辑功能完全独立，
    参考图来自自己的工作区（prompt_workspace/），前端另行 AJAX 拉取。
    """
    return render_template('prompt_tool.html')


def _preheat_cooc():
    """后台预热共现数据（首次 _load_cooc_data 要 3~6s，纯 CPU/磁盘、不占显存）。
    预热与首次请求竞争时只是重复读一次，无正确性问题。

    PREHEAT_COOC 开关（默认 true，保持既有行为）：冷加载实测 4s、Python 堆
    ~106MB、峰值 ~558MB（5 万标签/87 万关系）。低内存机器可设 false 关掉——
    关掉后首次请求自己触发加载（多等这几秒），不影响正确性。
    """
    if os.environ.get('PREHEAT_COOC', 'true').strip().lower() in ('false', '0', 'no', 'off'):
        log.info('[预热] 共现数据预热已关闭（PREHEAT_COOC=false），首次请求时再加载')
        return
    import threading
    import time

    def warmup():
        time.sleep(2)
        try:
            from tageditor.core.config import get_tag_db_config
            from tageditor.translate.llm_pipeline import _load_cooc_data
            log.info("[预热] 后台加载共现数据...")
            data = _load_cooc_data(get_tag_db_config()['db_path'], top_k=8)
            log.info(f"[预热] 共现数据预热完成（{len(data)} 个标签有共现关系）")
        except Exception as e:
            log.error(f"[预热] 共现数据预热失败（不影响应用，首次调用会重试）: {e}")

    threading.Thread(target=warmup, daemon=True).start()


def _preheat_models():
    """后台预热常驻模型，减少用户首次操作等待。
    仅预热轻量模型（WD14 ONNX），重型模型（BiRefNet+ToonOut ~1.3GB 显存、Real-ESRGAN）
    保持懒加载，避免启动即占满显存、且用户未必用到。

    容错：模型文件缺失/损坏时仅打印警告，不影响应用启动与该功能（首次使用时仍会按懒加载报错）。
    线程：daemon=True，主进程退出时自动结束，不阻塞 Flask 启动。"""
    import threading
    import time

    def warmup():
        # 略等 Flask 起来，避免预热与首次请求竞争 GPU/IO
        time.sleep(2)
        try:
            from tageditor.core.config import get_wd14_config
            from tageditor.image.tagger import wd14_load_model
            cfg = get_wd14_config()
            onnx_path = os.path.join(cfg['model_path'], 'model.onnx')
            if not os.path.exists(onnx_path):
                log.warning(f"[预热] WD14 模型不存在（{onnx_path}），跳过，首次打标时按懒加载处理")
                return
            log.info(f"[预热] 后台加载 WD14 模型...")
            wd14_load_model(cfg['model_path'])
            log.info("[预热] WD14 模型预热完成，首次打标将即时响应")
        except Exception as e:
            log.error(f"[预热] WD14 预热失败（不影响应用，首次打标会重试）: {e}")

    threading.Thread(target=warmup, daemon=True).start()


if __name__ == '__main__':
    # 可选后台预热：PRELOAD_MODELS=true 时启动后预热轻量模型（默认关，避免改变默认行为）
    # 考虑到 GPU 显存与启动资源，重型模型始终懒加载。
    if os.environ.get('PRELOAD_MODELS', 'false').strip().lower() in ('true', '1', 'yes'):
        _preheat_models()
    # 共现数据预热只读 parquet（3~6s，不占显存）——否则提示词优化器首次运行要多等这么久
    _preheat_cooc()
    # debug 默认关闭（生产避免暴露 Werkzeug 调试器）；通过 FLASK_DEBUG=1 显式开启
    app.run(debug=os.environ.get('FLASK_DEBUG', '0') == '1', port=8001)
