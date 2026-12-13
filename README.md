# TagEditor Web

标签批量编辑工具 — 基于 Flask 的 Web 应用，用于批量上传图片及对应文本标签，支持中英文双向翻译（OpenAI 兼容大模型 API）、在线编辑保存，并内置图片编辑器（裁剪、旋转、透明转色底、Real-ESRGAN 超清放大、ToonOut 背景移除）、WD14 本地自动打标、VLM 自然语言描述生成，以及以本地标签库为词表的提示词优化器。

---

## 快速开始

```bash
# 1. 装依赖（Windows 一键；也可按下方「手动安装」逐步来）
setup.bat

# 2. 配好 .env（没有会自动从 .env.example 复制一份并打开）

# 3. 启动
run.bat
```

访问 http://127.0.0.1:8001。开发调试用 `FLASK_DEBUG=1 python app.py` 开启热重载。

### 环境要求

- Python 3.11（conda 环境 `tageditor`）
- GPU（可选，推荐）：超清放大 / 背景移除 / WD14 在 CUDA 上推理，CPU 也可运行但较慢

### 一键脚本（Windows）

| 脚本 | 作用 |
|------|------|
| `setup.bat` | 装依赖，可重复执行（已装的跳过）。除 `pip install -r requirements.txt` 外，单独处理特殊包：`torch`（CUDA 专用源）、`basicsr`（依赖已下架的 `tb-nightly`，需 `--no-deps` 再补运行时依赖）。`onnxruntime-gpu` 1.19+ 已发布到 PyPI，无需额外 index-url。**不会降级**已装好的包 |
| `run.bat` | 启动 + 自动开浏览器。缺 `.env` 时从 `.env.example` 复制并打开记事本；检测端口占用；异常退出时打印日志末尾 |
| `setup_check.py` | 环境自检，逐项报告哪个功能可用、哪个会降级，**只报告不修改环境** |

> 两个 `.bat` 是**纯 ASCII**（英文输出 + 英文注释），请勿把中文加回去。`cmd.exe` 按 GBK 逐字节解析批处理文件，UTF-8 的中文（3 字节）会让解码错位，最终吞掉一个 ASCII 字母当尾字节、把该行剩下的部分**当命令执行**——不是显示问题，是安全问题。

### 手动安装

```bash
conda activate tageditor
pip install -r requirements.txt
```

> `torch` 的 GPU 版需按 CUDA 版本从 [PyTorch 官方源](https://pytorch.org/) 安装：
> ```bash
> pip install torch==2.5.1 torchvision==0.20.1 --index-url https://download.pytorch.org/whl/cu121
> ```
> `basicsr==1.4.2` 需用 `--no-deps` 装再补运行时依赖（addict/future/lmdb/scipy/scikit-image/tqdm/yapf）。装完 `import basicsr` 仍可能报 `No module named 'torchvision.transforms.functional_tensor'` —— 那是它与 torchvision 0.20+ 的已知不兼容，**应用侧已在 `realesrgan_utils.py` 注入垫片，不影响运行**。

### 需要自行准备的文件

**模型**（下载后放到 `.env` 对应变量指定的路径，默认在 `models/` 下）：

| 功能 | 模型 | 下载地址 |
|------|------|----------|
| WD14 打标 | `model.onnx` + `selected_tags.csv` | https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3 |
| Real-ESRGAN 超清放大 | `RealESRGAN_x4plus_anime_6B.pth` | https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth |
| BiRefNet 背景移除 base | `birefnet.py` + `config.json` + 权重 | https://huggingface.co/ZhengPeng7/BiRefNet |
| ToonOut 微调权重 | `.pth` | https://huggingface.co/joelseytre/toonout |

**提示词**（放在 `prompts/`，每个一个 `.txt`，**缺失即报错、无内置默认**）：

| 文件 | 用途 |
|------|------|
| `vlm_caption.txt` | VLM 自然语言描述（必填） |
| `llm_entity.txt` / `llm_general.txt` / `llm_fallback.txt` | LLM 深度翻译三层系统提示词 |
| `rules_tag_groups.txt` / `rules_cooc.txt` | 注入的规则片段 |
| `prompt_planner.txt` / `prompt_adjust.txt` / `prompt_repair.txt` | 提示词优化器三轮调用 |

### 构建标签数据库

```bash
# 1. 首次构建（从 danbooru-tag-pipeline 项目的 csv + parquet 导入）
python build_tag_db.py init --csv <tags_enhanced.csv> --parquet <wiki_pages.parquet>

# 2. 从上游 GitHub SQLite 同步新标签（--no-download 用本地已下载的 tag.sqlite）
python build_tag_db.py sync-tags

# 3. 增量抓取 Danbooru wiki（需配置 DANBOORU_USER_NAME / DANBOORU_API_KEY）
python build_tag_db.py update

# 4. 查看统计
python build_tag_db.py stats
```

---

## 配置

所有配置通过 `.env` 管理，修改后**无需重启**（按 mtime 热更新）。

**两种查法**：
- **`.env.example`** —— 照着填就能跑，只列必填/常改的项
- **下面的表格** —— 完整参考，连「有默认值、不必配」的也列出来并给出默认值

> `.env` 与 `.env.example` 的一致性由 `test_invariants.py` 自动校验（含「有没有写了却不生效的死配置」）。

### 纯文本模型（`LLM_TEXT_*`）

用途：标签翻译、批量深度翻译。

| 变量 | 说明 | 默认 |
|------|------|------|
| `LLM_TEXT_API_URL` | API 地址 | — |
| `LLM_TEXT_API_KEY` | API 密钥（本地部署可留空） | — |
| `LLM_TEXT_MODEL` | 模型名称 | — |
| `LLM_TEXT_MAX_TOKENS` | 单次输出上限（思考与正式回答**共享**该额度） | `8192` |
| `LLM_TEXT_THINKING` | 思考模式开关。**建议 off**：思考会吃掉大部分额度（实测一条请求 444 个输出 token 里思考占 410、正式回答只有 30），额度吃光就返回空内容。翻译是结构化任务，不需要推理 | `off` |
| `LLM_TEXT_TIMEOUT` | 单次请求超时（秒）。**必须大于一批的真实生成时间**，否则每次都超时；而远端在客户端断开后仍会把那批跑完，重试纯属白烧并堆队列。实测 batch=8 每批约 94 秒，240 秒有 2.6 倍余量。**换模型或换硬件后要重算** | `240` |

### 视觉模型（`LLM_VISION_*`）

用途：VLM 自然语言描述生成、提示词优化器（复用这一组端点）。

| 变量 | 说明 | 默认 |
|------|------|------|
| `LLM_VISION_API_URL` | API 地址 | — |
| `LLM_VISION_API_KEY` | API 密钥（本地部署可留空） | — |
| `LLM_VISION_MODEL` | 模型名称 | — |
| `LLM_VISION_MAX_TOKENS` | 单次输出上限（只需 2~3 句描述，额度可小） | `1024` |
| `LLM_VISION_THINKING` | 思考模式开关。思考模式下服务端会**静默忽略 `temperature`** | `off` |
| `LLM_VISION_TIMEOUT` | 单次请求超时（秒）。不配则 SDK 默认 600 秒，端点卡住会挂很久 | `180` |

**提示词优化器自己的三项**（`/prompt_tool`，端点复用上面的 `LLM_VISION_*`）：`PROMPT_TOOL_MAX_TOKENS`（`8192`）、`PROMPT_TOOL_THINKING`（`off`）、`PROMPT_TOOL_TIMEOUT`（`180`）。它一轮跑三次调用（规划 / 多图改写 / 未收录修补），输出是逐条 diff，条目多、额度要大。另有 `PROMPT_WORKSPACE_DIR`（`prompt_workspace`）指定会话存储位置。其余检索口径与图片编码上限写死在 `config.py` 的 `_PROMPT_*` 常量。

> **API Key 可空**：本地部署的 OpenAI 兼容端点（Ollama / LM Studio / vLLM / llama.cpp）不校验 Key，留空即可 —— 空值由 `config.resolve_api_key()` 归一化为占位串。缺 `API_URL` 仍会报错。

### Danbooru 抓取

| 变量 | 说明 | 默认 |
|------|------|------|
| `DANBOORU_USER_NAME` / `DANBOORU_API_KEY` | API 凭证（[申请](https://danbooru.donmai.us/wiki_pages/help:api)） | — |
| `DANBOORU_PROXY` | 代理地址，访问不通时才填。**Bangumi 查证也复用这个代理** | — |
| `DANBOORU_API_URL` | API 基址 | `https://danbooru.donmai.us` |
| `DANBOORU_ENABLED` | 抓取总开关 | `true` |
| `DANBOORU_USER_AGENT` | 自定义 UA。默认值是**合规格式**（含开发者 ID + 应用名 + 项目主页）——公开 API 普遍要求 UA 可识别身份，`应用名/版本号` 这种形态会被限流甚至封禁 | 见 `config.USER_AGENT` |
| `DANBOORU_DELAY` / `DANBOORU_DELAY_JITTER` | 请求间隔与抖动（秒） | `0.15` / `0.3` |
| `DANBOORU_PAGE_LIMIT` | 每页条数（服务端上限 200） | `200` |
| `DANBOORU_TIMEOUT` | 请求超时（秒） | `15` |
| `DANBOORU_PAUSE_EVERY_PAGES` / `DANBOORU_PAUSE_SECONDS` | 每 N 页暂停 M 秒 | `100` / `5` |
| `BANGUMI_ACCESS_TOKEN` | Bangumi API 令牌（[申请](https://next.bgm.tv/demo/access-token)），深度翻译「角色/作品」时查证中文名用。**留空不会跳过查询**——请求照样会发（只是不带认证头），必然失败还白等一次超时。不做角色/作品翻译就把整行删掉 | — |

### 本地模型

| 变量 | 说明 | 默认 |
|------|------|------|
| `TAGGER_MODEL_PATH` | WD14 模型目录（需含 `model.onnx` + `selected_tags.csv`） | `models/wd-eva02-large-tagger-v3` |
| `TAGGER_GENERAL_THRESHOLD` | general 标签置信度阈值（调高更准更少，调低更多更全） | `0.3` |
| `TAGGER_CHARACTER_THRESHOLD` | character 标签置信度阈值（同上；角色标签通常比 general 给得低） | `0.1` |
| `REALESRGAN_MODEL_PATH` | 超分模型权重 `.pth` | `models/RealESRGAN_x4plus_anime_6B.pth` |
| `REALESRGAN_TILE` | 分块推理尺寸（显存不足时设置，如 `400`） | `0`（不分块） |
| `REALESRGAN_TILE_PAD` | 分块推理边距 | `10` |
| `BIREFNET_BASE_DIR` | 背景移除 base 模型目录 | `models/birefnet-base` |
| `BIREFNET_WEIGHTS` | ToonOut 微调权重 `.pth` | `models/toonout.pth` |
| `SAM2_CHECKPOINT` | SAM2 描点门控权重（可点选要抠的人物） | `models/sam2.1_hiera_base_plus.pt` |
| `SAM2_CONFIG` | SAM2 的 config 名（与上面权重必须成对） | `configs/sam2.1/sam2.1_hiera_b+.yaml` |
| `SAM2_GATE_DILATE_PX` | 门控外扩半径（原图像素，太小会削掉发丝） | `20` |
| `SAM2_GATE_FEATHER_PX` | 门控羽化半径 | `10` |
| `PRELOAD_MODELS` | 启动时预热轻量模型（占内存，默认关） | `false` |
| `PREHEAT_COOC` | 启动时后台预热共现数据（默认开；实测峰值内存 ~558MB，低内存机器可关） | `true` |

### 其它

| 变量 | 说明 | 默认 |
|------|------|------|
| `TAG_DB_PATH` | 标签数据库路径 | `data/danbooru_tags.db` |
| `FLASK_DEBUG` | 设为 `1` 开启调试热重载 | `0` |

### 日志

| 变量 | 说明 | 默认 |
|------|------|------|
| `LOG_LEVEL` | 控制台级别 | `INFO` |
| `LOG_FILE_LEVEL` | 文件级别 | `INFO` |
| `LOG_DIR` | 日志目录 | `logs` |
| `LOG_TO_FILE` | 设为 `false` 则只输出控制台 | `true` |

运行日志写到 `logs/tageditor.log`（单文件 5MB，自动轮转保留 5 份），同时输出到控制台。排查抓取/翻译这类长任务的失败原因时看这个文件：

```bash
# 只看错误和警告
grep -E '\[(ERROR|WARNING)\]' logs/tageditor.log

# 太吵就把控制台调安静（文件仍记全部）
LOG_LEVEL=WARNING python app.py
```

`build_tag_db.py stats` 这类命令的**统计表格仍直接打印到终端**，不写日志文件——那是命令的输出结果，不是诊断信息。

---

## 测试

```bash
python tests/test_invariants.py        # 核心回归测试
python tests/test_library.py           # 临时数据集集成测试
python tests/test_invariants.py -v     # 失败时打印 traceback
python tests/test_mutations.py         # 验证上面的断言「真的测得动」
```

不需要网络或标签库。覆盖的是**静默失败**类的不变量（翻译合并去重/拆全角、提示词切分不炸假标签、API Key 归一化、`lookup_tags` 只查主表、原子写、批量操作幂等与精确匹配、`clear_all` 危险默认值防线、Bangumi 熔断、`.env` 与代码的配置一致性，以及若干源码级约定）。改动相关模块后跑一遍。

`tests/test_mutations.py` 是给**改断言的人**用的：它把每条断言对应要守的那行代码改坏，确认断言真的会红。断言写错方向（查调用点而非实现、锚点落在注释上、`in` 只要求「出现过」而实际有两处）时，基线照样全绿，但代码被改坏也不会报警 —— 那种断言等于没写。它会原地改写源文件，跑完自动还原。

> `setup_check.py` 不在 `tests/` 里：它是**环境自检**工具（`setup.bat` 按路径调用），不是测试。

---

## 功能

### 标签编辑（`/tag_editor`）

- **批量上传**：图片（PNG/JPG/JPEG/GIF/WEBP）及同名 txt 标签文件，总上限 256MB
- **在线编辑**：三栏布局（文件列表 / 图片预览 / 标签编辑器），标签可上下移动排序
- **键盘快捷键**（页内按 `?` 查看）：`A` 新增、`S` 保存、`J`/`K` 或 `←`/`→` 切图、`↑`/`↓` 在标签行间移动（输入框内也能用）、输入框内 `Enter` 另起一条、输入框为空时 `Backspace` 删掉该行并退回上一条
- **翻译列可点击**：无翻译的行显示「无翻译，点击处理」，点开标签详情；主库未收录的标签会说明原因并给出一键跳转到「新标签」录入入口
- **自动打标**：WD14 填充标签数组，VLM 独立生成自然语言描述。
- **批量操作**：全局查找替换、触发词添加、批量重命名（`{名称}-{宽}x{高}-{编号}`）、标签统计、按模式清空

在标签编辑器左上角可以新建和切换数据集。默认数据集沿用 `uploads` 目录，新数据集位于 `uploads/.datasets/<名称>`。各自保存图片、结构化标注、后台任务和操作历史。当前浏览器按数据集记住上次查看的图片、阈值、裁剪设置、收藏和模板。

标签和描述共同自动保存，切图和导出前会等待保存完成。使用列表上方的状态筛选和勾选框，可以将批量操作限定在当前图片、已勾选图片或筛选结果。橙色文字表示词库未收录，浅黄色背景提示重复项或低置信度。数据检查提供重复和相似图片预览、缺失项、异常标注、分辨率及标签分布。相似图片需人工核对，系统不会自动删除。

“操作历史”可撤销和重做已保存的更改。如果文件有后续编辑，需要先撤销后续编辑。数据集中的 `.history` 存放恢复所需的文件，`.predictions` 存放完整模型分数，`.thumbs` 存放缩略图。备份会占用额外磁盘空间，不会进入训练 ZIP。

上传文件夹或使用“导入 TXT”时，同名 UTF-8 TXT 的首行按逗号拆分为标签，后续各行作为描述，保留描述中的逗号和段落。单行默认是标签。纯描述可将首行留空，或使用同名 `.nl.txt` 文件。独立描述优先，单独上传标签会保留已有描述。

导出 ZIP 时可选「仅标签」或「标签 + 自然语言描述」。合并格式第一行是标签，第二行是描述，描述内部的换行转为空格。所选内容为空时仅导出图片。

### 图片编辑器（`/img_editor`）

- **导航**：`←`/`→` 或 `K`/`J` 切换图片（有未保存编辑时会先确认）
- **Canvas 裁剪**：锁定宽高比，拖角缩放、拖体移动，框大小即输出分辨率
- **旋转**：顺时针旋转，暂存后可撤销、重做，点击保存才写入磁盘
- **整图缩放**：保持宽高比（宽高联动 + 长边预设）
- **透明转色底**：将透明背景转为指定纯色（单张或全部）
- **超清放大**：Real-ESRGAN（anime_6B）4x 超分，支持 1~4x 自定义尺寸
- **背景移除**：ToonOut（BiRefNet 动漫微调），输出透明 PNG 或合成纯色底

训练尺寸下拉框可快速设置裁剪比例。批量缩放可以指定长边、短边或总像素数。透明转色底和批量缩放会直接写入磁盘，操作前保留原文件。保存图片后，标注会回到待审核状态，旧的预测缓存不再用于重筛。

使用 SAM2 时，左键添加保留点，Shift 加左键或右键添加排除点。可以切换候选、反选遮罩，在移除背景后拖动滑块对比原图。Alpha 修补支持硬度、擦除和恢复。滚轮缩放，中键拖动，双击复位。

### Danbooru 标签查询（`/`）

- **标签搜索**：FTS5 全文索引（trigram），空格/下划线/连字符兼容；下拉支持 `↑`/`↓` 选择、`Enter` 打开、`Esc` 关闭
- **标签详情**：中文名/英文名/别名/分组/使用次数、英文 wiki（只读）、中文 wiki（内联编辑）
- **深度翻译**：单条标签的 LLM 三层深度翻译（中文名 + 中文 wiki + NSFW 标记）
- **锁定保护**：中文名和中文 wiki 可独立锁定，锁定后深度翻译和手动编辑均无法覆盖
- **共现推荐** / **标签组** / **浏览记录**（纯前端 `localStorage`，最多 200 条）/ **随机推荐**
- **增量同步**：从 Danbooru 上游同步新标签和 wiki 更新
- **用户新标签**：打标中遇到、主库未收录的标签在此手动维护与翻译

标签详情可以收藏到自定义分组，查看当前数据集的匹配图片、共现标签和可能冲突的组合。“补齐翻译”会调用已配置的模型处理缺少中文名的主库标签。

### 提示词优化器（`/prompt_tool`）

参考图（工作区**数量不限**，**勾选**最多 5 张提交）+ 当前提示词（可空）+ 中文优化要求（必填）→ 标签 diff + 改写后的自然语言描述。

- **意图由模型自决**：用户的要求可能是精炼、清理假标签、按图校正、调整动作等，不写死关键词表去猜
- **本地标签库当词表与校验器**：四工具零 LLM 检索（`search_tags` / `tag_detail` / `cooc` / `tag_groups`），压住模型编造标签的倾向
- **参考图分两层**：会话的 `images/` 是**素材库**（随你攒多少张），送模型的那一步才由勾选限到 5 张。勾选的图按工作区顺序**连续编号**为「图1、图2…」，可在优化要求里指代（「用图1 的人物配图2 的动作」）；编号即模型看到的顺序，结果区会列出本次实际送出的清单供核对
- 每轮生成自动保留前一轮结果。可对比和恢复版本、保存要求模板、固定前缀、锁定原标签、排除标签或逐项接受更改。点击“应用到图片”后核对目标图片和两个字段，确认才写入标注。

---

## 数据存储

- `uploads/` — 图片及同名 `.annotation.json` 标注
- `data/danbooru_tags.db` — 标签本地数据库（SQLite）
- `data/cooc/` — 共现矩阵（parquet）
- `data/tag_groups.json` — 标签组体系
- `logs/` — 运行日志
- `models/` — 模型权重（需自行准备，不入库）

例如 `cat.png` 的标注保存在 `cat.annotation.json`，内容为 `{"tags":["cat","grass"],"description":"A cat sits on the grass."}`。编辑器保存标签时转小写并去重。旧目录中的 TXT 可直接读取，首次修改会写入 JSON，保留原 TXT，以后以 JSON 为准。

### 标签数据库（SQLite）

主表 `tags` 为 11 列：

| 列 | 含义 | 来源 |
|----|------|------|
| `name` | 英文标签名（主键，如 `blue_hair`） | 上游 SQLite + Danbooru 增量 |
| `cn_name` | 中文翻译（逗号分隔多词，如 `蓝发,蓝色头发`） | 上游 SQLite + LLM 深度翻译 + 手动编辑 |
| `en_wiki` | 英文 wiki 正文（Danbooru DText 格式，只读） | Danbooru 增量抓取 |
| `cn_wiki` | 中文 wiki（LLM 翻译或手写） | LLM 深度翻译 + 手动编辑 |
| `other_names` | 多语言别名（JSON 数组，如 `["蓝发","蓝毛","青髪"]`） | Danbooru 增量抓取 |
| `category` | 标签分类（0=通用/1=艺术家/3=版权/4=角色/5=元数据） | 上游 SQLite |
| `post_count` | 热门度（Danbooru 使用该标签的图片数） | 上游 SQLite |
| `updated_at` | 最后更新时间（增量抓取的时间锚点） | Danbooru 增量抓取 |
| `nsfw` | NSFW 标记（0=安全 1=不安全） | LLM 深度翻译 |
| `cn_name_locked` | 中文名锁定（0=未锁定 1=锁定） | 手动设置 |
| `cn_wiki_locked` | 中文 wiki 锁定（0=未锁定 1=锁定） | 手动设置 |

外加 FTS5 全文索引表 `tags_fts`（contentless，trigram 分词）、抓取状态表 `fetch_state`，以及**独立的**用户新标签表 `user_tags`（同步或重建 `tags` 不影响它）。

翻译查询优先级：**SQLite（cn_name）→ LLM（未命中时）→ 回写 SQLite**。

---

## 项目结构

```
.
├── app.py                  # 入口，注册 Blueprint + 页面路由 + 共现预热
├── build_tag_db.py         # 兼容薄壳：`python build_tag_db.py <子命令>` 仍可用
├── run.bat / setup.bat     # 一键启动 / 一键安装
├── setup_check.py          # 环境自检（不是测试，故不在 tests/ 里）
├── tests/                  # 测试脚本（含临时数据集集成验证）
│   ├── test_invariants.py  #   关键不变量测试（「别退回」断言）
│   └── test_mutations.py   #   变异测试：验证上面的断言真的测得动
├── tageditor/              # 后端代码（按功能分层）
│   ├── core/               基础：配置、日志、SSE 格式化
│   ├── db/                 数据：标签库构建与爬取
│   ├── translate/          翻译：查询、三层管线、提示词优化器
│   ├── image/              图像：打标、图片编辑、超分、抠图
│   └── ops/                运维：上传/删除/统计/批量标签操作
├── prompts/                # LLM/VLM 提示词（.txt，热更新）
├── templates/              # 四个页面
├── data/ uploads/ models/ logs/ dump/    # 运行时数据（不入库）
└── .env                    # 配置文件（不入库）
```

> **`config.py` 的项目根锚点**：它位于 `tageditor/core/`，用
> `_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent` 定位项目根
> （`.env` / `prompts/` / `models/` / `data/` 都在那儿）。移动它必须同步改这一行。
>
> **包内一律用完整包路径 import**，不要写 `import llm_pipeline` 这类短名 ——
> Python 3 是绝对导入，短名在调用时才炸（`ModuleNotFoundError`），导入期完全不报。

---

## 架构要点

- **Blueprint 拆分**：标注、图片和任务通过 `workspace()` 定位当前数据集
- **SSE 流式**：打标 / 描述生成 / 批量翻译 / 同步 / 爬取等长任务用 SSE 推送进度。后端 `Response(generator(), mimetype='text/event-stream')`，前端 `fetch()` + `ReadableStream` 消费 POST 流（因需 POST，不能用 EventSource）。事件类型 `progress` / `error` / `complete` / `fatal`
- **取消机制**：`GeneratorExit` 继承 `BaseException`，绕过 `except Exception`，所以每个 SSE generator 必须显式 `except GeneratorExit: cancel_evt.set(); raise`，否则取消标志永不置位
- **进程级连接**：SQLite 单例连接（`check_same_thread=False` + `busy_timeout=5000` + `journal_mode=WAL`）；单 worker 运行时无并发竞争
- **原子写入**：parquet / PNG / 数据库迁移 / 用户标签文件一律「写临时文件 → `os.replace`」，避免中途失败留下截断文件
- **懒加载**：WD14（onnxruntime/cv2/pandas）、Real-ESRGAN（torch/basicsr）、BiRefNet（torch/transformers）在函数内按需 import，未安装时仅禁用对应功能
- **模型缓存**：三套模型首次加载后常驻内存，按各自配置 key 失效

## 性能参考

RTX 4060 Laptop + torch 2.5.1+cu121（FP32）下的单张推理耗时：

| 操作 | 耗时 |
|------|------|
| Real-ESRGAN 4x 超分（1024×576 → 4096×2304） | ~4 秒 |
| ToonOut 背景移除（1024×576） | ~2 秒 |

CPU 推理会慢得多（背景移除可达数十秒），建议有 GPU 时启用。

共现数据（`cooccurrence_clean.parquet`）首次加载 3~6 秒，启动后用 daemon 线程无条件预热。

## 备注

- 所有 API 均为 OpenAI 兼容格式，支持 Ollama、DeepSeek 等本地或远程服务
- WD14 和 VLM 默认仅补缺失，可切换覆盖。WD14 还支持合并，并可直接使用缓存重筛阈值。手工修改默认受保护。任务可在离开页面后继续运行，每批结束时处理暂停或取消。服务重启后，在“任务”中继续未完成批次或重试失败项。使用单个 Flask 进程运行，VLM 最多同时处理两张图片。
- 透明转色底仅处理含 alpha 通道的图片，并跳过 GIF
- 四个页面通过 URL hash 互相跳转并保持当前图片位置
