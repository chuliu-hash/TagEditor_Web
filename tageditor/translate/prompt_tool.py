# -*- coding: utf-8 -*-
"""提示词优化器（/prompt_tool）：参考图工作区 + 提示词 + 优化要求 → 以标签库为知识库重调提示词。

**与标签编辑功能完全独立**，体现在三处：
  1. 参考图来自自己的 `prompt_workspace/`，不是 uploads/（见 prompt_workspace.py）
  2. 不读标签编辑产生的 `.txt` / `.nl.txt`（早期会把 `{图}.nl.txt` 当参照并入，
     那让两套功能纠缠在一起，且参考图本来就只是「给模型看的素材」）
  3. 不写入任何文件：产出只供复制（原 `/save_prompt_result` 已删除）

参考图**多张、有序**：列表下标 +1 就是提示词里说的「图1 / 图2」。典型用法是组合
（「用图1 的人物配图2 的动作」）—— 这也是规划轮改成带图的原因。

提示词是**两段式**：标签行 + 自然语言描述段。实测真实文件 1808 字符、只有 1 个换行、
50 个逗号块——第 0~35 块是真标签，换行落在第 36 块中间，第 37~49 块是散文段
（英文句读的逗号被逗号切分炸成 14 个假标签）。所以：
**首个换行是标签与描述的唯一可靠分界，逗号切分只作用于标签行。**

用户的输入是**对这份提示词的优化要求**，不一定是画面效果 —— 还可能是精炼、清理假标签、
按图校正、调整动作、去重/规范格式等元操作。所以**不在本地猜意图**（硬编码中文关键词表对
「精简一下」抽出的词是 `提示词/精简/一下`，搜 cn_name 全是噪声）：先跑一次「规划」调用，
由模型判断意图并点名要查哪些工具，本地执行（零 LLM），再带图改写。

三次模型调用：
  ① `_call_planner`    规划（**带参考图**）→ {intent, understanding, plan, tools:[{tool, ...}]}
  ② `_call_vlm_json`   多图综合改写（payload 里带 ① 的意图 + 工具结果）
  ③ `_call_llm_repair` 未收录标签修补（仅当 ② 产出了库内查不到的标签；纯文本，不重发图）

四个工具全部复用现成函数，不新写检索逻辑（见 _TOOL_SPECS）：
  search_tags → `_tool_search_tags`（中文走 cn_name 首段/FTS，英文走 build_tag_db.search_tags）
  tag_detail  → `classify_tags`
  cooc        → `cooc_recommendations`
  tag_groups  → data/tag_groups.json（复用 translation._load_tag_groups_cache 的进程级缓存）
"""
import json
import os
import re
import time

from flask import Blueprint, Response, jsonify, request

from tageditor.core.config import get_prompt, get_prompt_tool_config, get_tag_db_config
from tageditor.core.llm_metrics import log_llm_usage
from tageditor.core.sse_utils import sse_event
import logging


log = logging.getLogger(__name__)

prompt_tool_bp = Blueprint('prompt_tool', __name__)

# ── 常量 ───────────────────────────────────────────────────────────────────

# 标签库不收的质量/元标签类目（sync 只收 category∈{0,3,4} 且 post_count>=100）。
# 命中即「库不收 ≠ 编造」，默认保留，不允许因为"查不到"就删。
#
# **名单外置到 prompts/meta_tags.txt**（每行一个，`#` 开头与空行忽略），
# 理由与 prompts/ 其它文件一致：这是「用户自己的词表」而不是预算/口径防线 ——
# 用户很可能有自己的质量标签（比如某个底模的关键词、自己加的 meta tag），
# 而写死在代码里他改不了。文件缺失/为空时退回下面这份内置默认，
# **绝不静默变成空集合** —— 那会让所有元标签被判成 uncollected，进而被模型当假标签删掉。
_META_TAGS_DEFAULT = {
    'masterpiece', 'best_quality', 'good_quality', 'normal_quality', 'worst_quality',
    'low_quality', 'bad_quality', 'high_quality', 'very_aesthetic', 'aesthetic',
    'highres', 'absurdres', 'lowres', 'newest', 'oldest', 'recent', 'quality',
    'bad_proportions', 'bad_anatomy', 'bad_hands', 'very_bad_quality', 'error',
    'jpeg_artifacts', 'signature', 'watermark', 'artist_name', 'username',
}


def _load_meta_tags():
    """读 prompts/meta_tags.txt（每行一个），缺失/为空时退回内置默认。"""
    text = get_prompt('meta_tags')
    if not text:
        return set(_META_TAGS_DEFAULT)
    tags = {ln.strip().lower() for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith('#')}
    return tags or set(_META_TAGS_DEFAULT)


# 注意：**没有**模块级 `_META_TAGS` / `_MAX_ADD` 常量了。
# 它们原先存在，但冻在 import 期 → promises 的热更新对手改 prompts/ 不生效。
# 使用点（classify_tags / _normalize_diff）改为调用 _load_meta_tags() / _load_max_add()，
# 不要再把结果缓存成模块常量（那就是"两个真相来源"）。

# 中文关键词抽取的停用词（n-gram 里出现即丢弃）
_CN_STOPWORDS = {
    '想要', '希望', '效果', '风格', '感觉', '一点', '一些', '稍微', '比较', '非常', '更加',
    '不要', '需要', '应该', '尽量', '有点', '可以', '变成', '改成', '换成', '保持', '增加',
    '减少', '画面', '图片', '照片', '角色', '人物', '整体', '现在', '还是', '就是', '一个',
    '什么', '怎么', '这样', '那样', '时候', '并且', '而且', '但是', '如果', '让她', '让他',
}

# 新增标签上限。**必须与 prompts/prompt_adjust.txt 的硬规则 4 一致**：
# 提示词让模型「新增 ≤ N 条」，代码这里再校验一次。提示词是可以热更新的
# （prompts/ 改完即生效），所以两处会漂移 —— 用户把提示词改成 8 条，代码还放行 12 条，
# 没有任何告警。故这里改成**从提示词里解析**，解析不到才退回默认值。
_MAX_ADD_DEFAULT = 12


def _load_max_add():
    """从 prompts/prompt_adjust.txt 的「≤ N 条」硬规则里解析新增上限。

    解析不到（提示词改写了措辞/文件缺失）时退回 _MAX_ADD_DEFAULT，
    并在日志里说明 —— 宁可宽松也不要静默收紧到 0（那会让优化器一条也加不了）。
    """
    text = get_prompt('prompt_adjust')
    m = re.search(r'新增[^\n]{0,20}?(\d+)\s*条', text or '')
    if m:
        try:
            n = int(m.group(1))
            if 1 <= n <= 200:
                return n
        except ValueError:
            pass
    return _MAX_ADD_DEFAULT

# 规划器可点名的工具清单：白名单 + 参数说明 + 返回上限。
# 每个工具只吃**一个列表参数**（`param`），因为四次检索都是「给我一批词，还你一批标签」的形状。
# 这份 dict 同时是三个地方的唯一出处：规划提示词的 available_tools、参数裁剪的 bounds、
# 以及执行时的分派 —— 加工具只改这里（记得同时更新 prompts/prompt_planner.txt 的选择准则）。
_TOOL_SPECS = {
    'search_tags': {
        'param': 'keywords', 'bound': 6, 'limit': 48,
        'example': ['侧躺', '室内夜景'],
        'desc': '按关键词检索标签库里的真实标签（中文英文都可以）。要求涉及画面内容/风格/动作时用它找词。'
                '已在提示词里的标签不会重复返回（它们的含义见 input_prompt）',
    },
    'tag_detail': {
        'param': 'names', 'bound': 40, 'limit': 40,
        'example': ['backlighting', 'black_bowtie'],
        'desc': '查一批标签的确切含义（中文名/分类/热度/wiki 摘要）与是否收录，用来判断某个标签到底指什么、'
                '以及未收录的标签有没有近似真实项',
    },
    'cooc': {
        'param': 'seeds', 'bound': 30, 'limit': 16,
        'example': ['lying', 'on_bed'],
        'desc': '给定一批已有标签，返回库里常与它们同时出现的标签（按 lift 排序）。用于按图补缺、动作/场景补全',
    },
    'tag_groups': {
        'param': 'names', 'bound': 40, 'limit': 20,
        'example': ['red_lingerie', 'red_bra'],
        'desc': '返回标签所在的 Danbooru 标签组及同组标签。同组常有上下位/近义关系，是判断「冗余、可合并」的硬依据。'
                '注意标签组只覆盖一部分标签，查不到不等于有冗余',
    },
}

# 工具结果的总字符预算（进 ② 的 payload，与其他知识一起挤 max_tokens）
_TOOL_RESULT_CHARS = 12000

# tag_groups **每个标签**的成员预算（防止 people 这种 1831 人的大组撑爆 payload）
_TG_MEMBER_BUDGET = 500
_TG_MAX_GROUPS_PER_TAG = 3

# 中文描述性虚词：命中即判定该块是「诉求/描述」而非标签（只在无换行的回退路径上用）
_PROSE_MARKERS = ('想要', '希望', '感觉', '氛围', '效果', '风格', '尽量', '不要', '一点',
                  '稍微', '应该', '然后', '而且', '但是', '这样', '那样')

_CJK_RE = re.compile(r'[一-鿿]')
_HANZI_RE = re.compile(r'[一-鿿]')
# 权重语法：(tag:1.2) / (tag) / [tag]
_WEIGHT_PAREN_RE = re.compile(r'^\(\s*(.+?)\s*(?::\s*([0-9]*\.?[0-9]+)\s*)?\)$')
_WEIGHT_BRACKET_RE = re.compile(r'^\[\s*(.+?)\s*\]$')
# 权重的可接受区间。模型偶尔返回 0 / 负数 / 9.9 这类值，
# 0 会让该标签在前端被完全抹掉，越界值则是明显的输出错误。
_WEIGHT_MIN, _WEIGHT_MAX = 0.1, 2.0


class _PromptFatal(ValueError):
    """致命错误：模型失败 / 输出不可解析 / 被 max_tokens 截断。

    继承 ValueError，路由里 except 后转成 SSE 的 fatal 事件并 return 终止 generator。"""


class _UnsupportedResponseFormat(Exception):
    """服务端不支持 response_format —— 触发降级重试，不是真错误。"""


# ── ① 解析输入提示词 ───────────────────────────────────────────────────────

def _split_by_comma(text):
    """按半角/全角逗号切分（cn_name 与用户输入都混用两种逗号）。"""
    return [p for p in re.split(r'[,，]', text)]


def _sanitize_weight(value, fallback=None):
    """把模型返回的 weight 收敛成合法浮点数或 None（= 无权重语法）。

    模型经常返回 null / "" / "1.2" / 越界值。直接透传会让前端拼出
    `(tag:null)` 这种坏语法；把 None 当成「无权重」而不是 1.0，
    是因为「显式写了 (tag:1.0)」和「没写权重」在用户提示词里是不同的东西。
    """
    if value is None or value == '':
        return fallback
    try:
        w = float(value)
    except (TypeError, ValueError):
        return fallback
    if w != w or w in (float('inf'), float('-inf')):  # NaN / inf
        return fallback
    return min(max(w, _WEIGHT_MIN), _WEIGHT_MAX)


def _parse_tag_chunk(chunk):
    """解析单个标签块，保留权重语法（丢了等于偷改用户提示词）。

    返回 {'raw', 'tag', 'weight'}；空块返回 None。
    """
    raw = (chunk or '').strip()
    if not raw:
        return None
    weight = 1.0
    inner = raw
    m = _WEIGHT_PAREN_RE.match(raw)
    if m:
        inner = m.group(1).strip()
        if m.group(2):
            try:
                weight = float(m.group(2))
            except ValueError:
                weight = 1.0
    else:
        m = _WEIGHT_BRACKET_RE.match(raw)
        if m:
            inner = m.group(1).strip()
            weight = 0.9  # [tag] 在多数前端里等价于 (tag:0.9)
    if not inner:
        return None
    return {'raw': raw, 'tag': inner, 'weight': weight}


def _looks_like_prose(chunk):
    """散文判定：去空白后 >80 字符，或英文词数 >8，或含句读 '. '，或中文长句/含描述性虚词。

    仅在**没有换行**的输入上作为回退使用——那时无法靠结构分界，只能按块猜。
    中文拿捏：中文标签一般很短（白发 / 双马尾 / 黑色过膝袜），而「想要黄昏逆光的氛围感」
    这种是诉求不是标签。判错方向的代价不对称——把描述当标签会污染 diff（多出一条无法校验的
    uncollected 假标签并混进输出），把标签当描述只是少一次中文转英文，故宁偏描述。
    """
    text = (chunk or '').strip()
    if not text:
        return False
    if len(text) > 80:
        return True
    if len(text.split()) > 8:
        return True
    if '. ' in text:
        return True
    if _CJK_RE.search(text):
        if len(text) >= 8:
            return True
        if any(m in text for m in _PROSE_MARKERS):
            return True
    return False


def _split_prompt_entries(raw):
    """解析用户提示词 → {'mode', 'tags': [...], 'prose': str}。

    mode ∈ {both, tags_only, prose_only, empty}。
    换行是硬分界：换行前 = 标签行（按逗号切），换行后 = 描述段（**整段保留，绝不按逗号切**）。
    无换行时回退到逐块散文判定，一旦出现散文块，其后所有块都归入描述段。
    """
    text = (raw or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text:
        return {'mode': 'empty', 'tags': [], 'prose': ''}

    if '\n' in text:
        head, _, tail = text.partition('\n')
        tags = [e for e in (_parse_tag_chunk(c) for c in _split_by_comma(head)) if e]
        prose = tail.strip()
    else:
        tags, prose_parts, prose_started = [], [], False
        for chunk in _split_by_comma(text):
            if prose_started or _looks_like_prose(chunk):
                prose_started = True
                if chunk.strip():
                    prose_parts.append(chunk.strip())
            else:
                e = _parse_tag_chunk(chunk)
                if e:
                    tags.append(e)
        prose = ', '.join(prose_parts)

    if tags and prose:
        mode = 'both'
    elif tags:
        mode = 'tags_only'
    elif prose:
        mode = 'prose_only'
    else:
        mode = 'empty'
    return {'mode': mode, 'tags': tags, 'prose': prose}


# ── 检索原语（刻意不复用 search_tags）────────────────────────────────────────

def _conn_exec(conn, sql, params):
    """执行查询并把行转成 dict（连接未设置 row_factory）。"""
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _batch_cn_first_segment(conn, terms, per_term=8):
    """按 cn_name 首段批量反查中文输入 → {term: [row, ...]}。

    **不用 search_tags**：它的 MATCH 里 OR 了 other_names，中文被别名污染
    （搜 '白发' 首位是 red_eyes，'和服' 混进 leotard）。
    cn_name 首段同时兼容半角/全角逗号（实测 1girl = 单人少女,单人女性，一位女孩，独居少女）。

    写法用**范围比较而非 LIKE**：`cn_name >= '词,' AND cn_name < '词/'` 能走
    idx_tags_cn_name 的索引范围扫描，N 个词的 OR 由 SQLite 用 MULTI-INDEX OR 合并
    （5 词实测 0.09ms）；原先的 `LIKE '词,%'` 是非前缀通配，SQLite 无法优化，
    退化成 SCAN tags（同条件 110ms，差 1200 倍）。',' 是 0x2C、全角'，' 是 U+FF0C，
    上界取 '词' + chr(0x2C+1) 即可覆盖所有以「词,」开头的值。
    """
    terms = [t for t in dict.fromkeys(terms) if t]
    if not terms:
        return {}
    # 每个词一组 (精确 | [词, 半角逗号) | [词， 全角逗号+1)，组间 OR
    clause = "(cn_name >= ? AND cn_name < ?) OR cn_name = ? OR (cn_name >= ? AND cn_name < ?)"
    params = []
    for t in terms:
        params.extend([t + ',', t + chr(0x2C + 1), t,
                       t + '，', t + chr(0xFF0C + 1)])
    sql = (f"SELECT name, cn_name, category, post_count FROM tags "
           f"WHERE {' OR '.join(['(' + clause + ')'] * len(terms))}")
    rows = _conn_exec(conn, sql, params)

    term_set = set(terms)
    buckets = {}
    for row in rows:
        cn = row.get('cn_name') or ''
        first = re.split(r'[,，]', cn, 1)[0].strip()
        if first in term_set:
            buckets.setdefault(first, []).append(row)
    for k in buckets:
        buckets[k].sort(key=lambda r: (r.get('post_count') or 0), reverse=True)
        buckets[k] = buckets[k][:per_term]
    return buckets


def _search_cn_fts(conn, kw, limit=8):
    """cn_name 单列 FTS5 trigram 匹配（≥3 字符，2~4ms）。

    刻意不复用 search_tags：它的 `OR other_names` 会引入别名噪音。
    """
    kw = (kw or '').strip()
    if len(kw) < 3:
        return []
    try:
        q = 'cn_name:"{}"'.format(kw.replace('"', '""'))
        return _conn_exec(conn, """
            SELECT name, cn_name, category, post_count FROM tags WHERE rowid IN (
                SELECT rowid FROM tags_fts WHERE tags_fts MATCH ?
            ) ORDER BY post_count DESC, length(name), name LIMIT ?
        """, (q, limit))
    except Exception:
        return []


def _extract_terms(text, limit=24):
    """从中文要求里抽关键词（纯规则、零成本、确定性）。

    只服务于「规划器失败时的兜底检索」（见 /prompt_adjust 阶段 4），别处不再依赖它：
    主路径是模型自己点名工具，规则抽词只是它挂掉时的保险。

    中文连续段生成 **2~4 字** n-gram（跳过停用词与含停用词的 gram），英文词原样保留。
    抽出的词是拿去和 `cn_name` 做**首段 / 子串**匹配的（`_batch_cn_first_segment`、
    `_search_cn_fts`），所以**短词优先**：5 字以上的长 gram 在中文标签名里几乎不存在，
    长词优先只会把 limit 名额占满 —— 实测「白发少女在窗边逆光」12 个名额全被 5~6 字
    gram 吃掉，命中 0 条；短词优先则能拿到 `白发 / 少女 / 窗边 / 逆光`。
    """
    if not text:
        return []
    terms = []
    # 英文词是完整词，命中率最高，先占名额
    for word in re.findall(r'[A-Za-z][A-Za-z_\-]{2,}', text):
        w = word.lower()
        if w not in terms:
            terms.append(w)
    for run in re.findall(r'[一-鿿]+', text):
        n = len(run)
        for size in range(2, min(4, n) + 1):
            for i in range(n - size + 1):
                gram = run[i:i + size]
                if gram in _CN_STOPWORDS:
                    continue
                if any(sw in gram for sw in _CN_STOPWORDS):
                    continue
                if gram not in terms:
                    terms.append(gram)
    return terms[:limit]


# ── ③ 标签校验（含输入侧含义注入）───────────────────────────────────────────

def _tag_suggestions(conn, name, limit=3):
    """给未收录的「像标签的」名字取库内近似项。

    只对短名跑（长句跑 LIKE 没意义还慢）。中文允许：中文标签很短（白发/背光），
    ≥3 字走 cn_name FTS、2 字走全表 LIKE，都很快——**输入提示词里混中文是常态**。
    """
    norm = name.strip().lower().replace(' ', '_')
    if not norm or len(norm.split('_')) > 4 or len(norm) > 40:
        return []
    if _CJK_RE.search(norm) and len(norm) > 12:
        return []
    try:
        from tageditor.db.build_tag_db import search_tags
        return [{'name': r['name'], 'cn_name': r.get('cn_name') or ''}
                for r in search_tags(conn, norm, limit)]
    except Exception:
        return []


def classify_tags(conn, names, cfg, with_wiki=False):
    """批量分类标签 → {规范化 name: {status, cn_name, category, post_count, ...}}。

    status: in_db / user_tag / quality_meta / uncollected
    只用主表 + user_tags 判定，**不做** cn_name 回落猜测。
    """
    if not names:
        return {}
    from tageditor.db.build_tag_db import lookup_tags, lookup_user_tags, normalize_tag_key

    # 按调用时读 prompts/meta_tags.txt（不是模块级常量）：prompts/ 是热更新的，
    # 冻在 import 期的常量会让用户改了名单却不生效，且没有任何提示。
    meta_tags = _load_meta_tags()

    norm_list = []
    for n in names:
        k = normalize_tag_key(n)
        if k and k not in norm_list:
            norm_list.append(k)

    main = lookup_tags(conn, norm_list)
    user = lookup_user_tags(conn, [k for k in norm_list if k not in main])

    result = {}
    for k in norm_list:
        info = main.get(k)
        if info:
            item = {
                'status': 'in_db',
                'cn_name': info.get('cn_name') or '',
                'category': info.get('category'),
                'post_count': info.get('post_count') or 0,
            }
            hint = ''
            try:
                from tageditor.translate.llm_pipeline import _extract_chinese_hint
                hint = _extract_chinese_hint(info.get('other_names'))
            except Exception:
                hint = ''
            if hint:
                item['cn_hint'] = hint
            if with_wiki and info.get('en_wiki'):
                item['wiki_excerpt'] = info['en_wiki'][:cfg['wiki_chars']]
            result[k] = item
            continue
        u = user.get(k)
        if u:
            result[k] = {'status': 'user_tag', 'cn_name': u.get('cn_name') or ''}
            continue
        if k in meta_tags:
            result[k] = {'status': 'quality_meta'}
            continue
        result[k] = {'status': 'uncollected', 'suggestions': _tag_suggestions(conn, k)}
    return result


def _trim_knowledge(entries, limit=8000):
    """token 预算：整块超出 limit 字符时，按 post_count 升序先丢 wiki_excerpt，再丢 cn_hint。"""
    def size():
        return len(json.dumps(entries, ensure_ascii=False))

    if size() <= limit:
        return entries
    order = sorted(range(len(entries)), key=lambda i: entries[i].get('post_count') or 0)
    for drop in ('wiki_excerpt', 'cn_hint'):
        for i in order:
            if drop in entries[i]:
                entries[i].pop(drop)
                if size() <= limit:
                    return entries
    return entries


def build_input_knowledge(conn, entries, cfg):
    """给输入的标签逐条补上「库里的确切含义」，让模型知道每个词在 Danbooru 里指什么。

    两条补充链路（都在这一层做完，模型不必猜）：
    - 中文输入（白发 / 背光）→ `_batch_cn_first_segment` 反查库内英文标签，附 cn_match，
      模型据此产出 op:'modify' 的中文转英文（用户可拒绝）
    - 未收录的英文输入 → 给近似真实标签（同 validate_tags 口径）
    """
    from tageditor.db.build_tag_db import normalize_tag_key
    names = [e['tag'] for e in entries]
    knowledge = classify_tags(conn, names, cfg, with_wiki=True)

    cn_matches = {}
    cn_terms = []
    for e in entries:
        k = normalize_tag_key(e['tag'])
        if _CJK_RE.search(e['tag']) and (knowledge.get(k) or {}).get('status') == 'uncollected':
            if e['tag'] not in cn_terms:
                cn_terms.append(e['tag'])
    if cn_terms:
        for term, rows in _batch_cn_first_segment(conn, cn_terms, per_term=3).items():
            cn_matches[term] = [{'name': r['name'], 'cn_name': r.get('cn_name') or ''} for r in rows]

    out = []
    for e in entries[:cfg['max_input_tags']]:
        k = normalize_tag_key(e['tag'])
        item = {'raw': e['raw'], 'tag': e['tag'], 'weight': e['weight']}
        item.update(knowledge.get(k) or {'status': 'uncollected'})
        item.pop('suggestions', None)   # 输入侧统一用 cn_match / 输入侧不需要建议列表
        if e['tag'] in cn_matches:
            item['cn_match'] = cn_matches[e['tag']]
        out.append(item)
    return _trim_knowledge(out), knowledge


def validate_tags(conn, names, cfg):
    """校验模型输出的标签是否真实存在。suggestions 只在未收录时给。"""
    return classify_tags(conn, names, cfg, with_wiki=False)


# ── ④ 共现推荐 ─────────────────────────────────────────────────────────────

_tags_total_cache = None


def _invalidate_tags_total():
    """标签库被重建/同步后调用，让下次 _tags_total 重新计数。"""
    global _tags_total_cache
    _tags_total_cache = None


def _tags_total(conn):
    """tags 表总行数（lift 的 N），进程级缓存。

    只缓存成功结果：库被 build_tag_db.py init 重建、或 sync 同步进上万条新标签后，
    行数会显著变化，而 lift = P(a,b)/(P(a)P(b)) 里的 N 直接参与分母。旧实现把
    一次 count 永久钉死，重建后的 lift 会系统性偏大。异常时返回 1 且**不缓存**——
    缓存 1 会让后续所有请求都用一个错误的分母算出巨大的 lift。"""
    global _tags_total_cache
    if _tags_total_cache is None:
        try:
            _tags_total_cache = conn.execute("SELECT count(*) FROM tags").fetchone()[0] or 1
        except Exception:
            return 1
    return _tags_total_cache


def cooc_recommendations(conn, seeds, exclude, cfg, warnings):
    """真实共现推荐，按 **lift** 排序。

    实测裸 count 会把 1girl 引向 three-tone_hair(778670)/music/multiple_penises；
    lift = count*N/(post_count_a*post_count_b) 才捞得出 cat_ears→cat_tail、
    squatting→spread_legs 这类有信息量的补充。count<200 的一律丢（长尾噪声）。

    两道一致性防线（实测驱动，别删）：
    - count > 该标签自己的 post_count 是不可能的（共现数不可能超过标签自身出现数），
      出现即说明 parquet 与 tags 表的统计口径对不上——实测 three-tone_hair 在 tags 表里
      post_count=237，却与 1girl 共现 778670 次，lift 被抬到 20.78 霸榜。这类行一律丢。
    - 候选自身 post_count < cfg['cooc_min_post']（config._PROMPT_COOC_MIN_POST，500）的冷门标签，
      lift 天然虚高。该常量只是这条防线的下限，**不是**可在 .env 里调的口径开关。
    """
    from tageditor.db.build_tag_db import normalize_tag_key
    db_path = get_tag_db_config()['db_path']
    try:
        from tageditor.translate.llm_pipeline import _load_cooc_data
        cooc = _load_cooc_data(db_path, top_k=cfg['cooc_topk'])
    except Exception as e:
        warnings.append(f'共现数据加载失败，已跳过推荐：{e}')
        return []
    if not cooc:
        return []

    seed_keys = [normalize_tag_key(s) for s in seeds]
    seed_keys = [s for s in seed_keys if s]
    if not seed_keys:
        return []

    agg = {}   # name -> {'count': 最大共现次数, 'seed_hits': set, 'seed': 该 count 对应的 seed}
    for s in seed_keys:
        for rel, cnt in cooc.get(s, []):
            if cnt < 200:
                continue
            e = agg.setdefault(rel, {'count': 0, 'seed_hits': set(), 'seed': s})
            e['seed_hits'].add(s)
            if cnt > e['count']:
                e['count'] = cnt
                e['seed'] = s
    if not agg:
        return []

    exclude = {e for e in exclude if e} | set(seed_keys)
    names = [n for n in agg if n not in exclude]
    if not names:
        return []

    rows = {}
    for i in range(0, len(names), 500):
        chunk = names[i:i + 500]
        ph = ','.join('?' * len(chunk))
        for r in _conn_exec(conn,
                            f"SELECT name, cn_name, category, post_count, nsfw FROM tags WHERE name IN ({ph})",
                            chunk):
            rows[r['name']] = r
    # seed 的 post_count 也要用于 lift
    seed_pc = {}
    for i in range(0, len(seed_keys), 500):
        chunk = seed_keys[i:i + 500]
        ph = ','.join('?' * len(chunk))
        for r in _conn_exec(conn, f"SELECT name, post_count FROM tags WHERE name IN ({ph})", chunk):
            seed_pc[r['name']] = r['post_count'] or 0

    N = _tags_total(conn)
    hide_nsfw = cfg['cooc_nsfw'] != 'show'
    min_post = cfg['cooc_min_post']
    out = []
    dropped = 0
    for name in names:
        row = rows.get(name)
        if not row:
            continue    # parquet 里有、tags 表没有的标签（无法给中文名与 lift）
        if hide_nsfw and row.get('nsfw'):
            continue
        pc_b = row['post_count'] or 0
        pc_a = seed_pc.get(agg[name]['seed'], 0)
        if pc_b < min_post or pc_a <= 0:
            dropped += 1
            continue
        if agg[name]['count'] > pc_b:
            dropped += 1     # 口径对不上的行：共现数不可能超过标签自身 post_count
            continue
        lift = agg[name]['count'] * N / (pc_a * pc_b)
        out.append({
            'name': name,
            'cn_name': row.get('cn_name') or '',
            'category': row.get('category'),
            'post_count': pc_b,
            'count': agg[name]['count'],
            'lift': round(lift, 2),
            'seed_hits': sorted(agg[name]['seed_hits']),
        })
    if dropped and not out:
        # 全被过滤掉时要说清原因，否则用户看到的是"共现推荐为空"这种没法排查的现象
        warnings.append(f'共现数据与标签库的统计口径不一致（或候选过于冷门），'
                        f'{dropped} 条推荐已过滤，本次不给共现建议')
    out.sort(key=lambda c: (-len(c['seed_hits']), -c['lift']))
    return out[:cfg['cooc_topk'] * 2]


# ── ⑤ 工具层（规划器点名 → 本地执行，零 LLM）─────────────────────────────────

def _clean_arg_list(values, bound, warnings, tool, param):
    """工具参数清洗：非列表 → 空；元素强制 str、去空白、去重、按 bound 截断。"""
    if values is None:
        return []
    if isinstance(values, (str, int, float)):
        values = [values]
    if not isinstance(values, list):
        warnings.append(f'工具 {tool} 的参数 {param} 不是列表，已忽略')
        return []
    out = []
    for v in values:
        if not isinstance(v, (str, int, float)):
            continue
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    if len(out) > bound:
        warnings.append(f'工具 {tool} 的参数 {param} 超过 {bound} 项，已截断')
        out = out[:bound]
    return out


def _tool_search_tags(conn, keywords, exclude, cfg):
    """search_tags 工具：关键词 → 真实候选标签（新增标签的唯一词源）。

    中英文走两条路，**别合并**：
    - 含 CJK → `_batch_cn_first_segment`（cn_name 首段精确）+ `_search_cn_fts`（cn_name 单列 FTS）。
      不用 build_tag_db.search_tags：它的 MATCH OR 了 other_names，中文会被别名污染
      （实测搜 '白发' 首位是 red_eyes、'和服' 混进 leotard）
    - 纯 ASCII → `build_tag_db.search_tags`（name_norm + other_names + cn_name 三列 FTS），
      这正是英文需要的：模型给的是英文标签词，别名命中是加分项

    排序沿用原 retrieve_candidates 的口径：(被几个关键词命中 DESC, post_count DESC)。
    纯 post_count 会让 1girl/long_hair 这类巨物霸榜。
    """
    from tageditor.db.build_tag_db import search_tags as fts_search
    if not keywords:
        return []

    hits = {}   # name -> {'row':..., 'kw': set()}
    for kw in keywords:
        if _CJK_RE.search(kw):
            rows = []
            for bucket in _batch_cn_first_segment(conn, [kw], per_term=8).values():
                rows.extend(bucket)
            rows.extend(_search_cn_fts(conn, kw, limit=8))
        else:
            rows = fts_search(conn, kw, limit=8)
        for row in rows:
            name = row.get('name')
            if name:
                hits.setdefault(name, {'row': row, 'kw': set()})['kw'].add(kw)

    exclude = {e for e in exclude if e}
    categories = cfg['candidate_categories']
    out = []
    for name, e in hits.items():
        row = e['row']
        if name in exclude:
            continue
        if categories and row.get('category') not in categories:
            continue
        if (row.get('post_count') or 0) < 20:
            continue
        out.append({'name': name, 'cn_name': row.get('cn_name') or '',
                    'category': row.get('category'), 'post_count': row.get('post_count') or 0,
                    'kw_hits': len(e['kw'])})
    out.sort(key=lambda c: (-c['kw_hits'], -c['post_count']))
    for c in out:
        c.pop('kw_hits', None)
    return out[:_TOOL_SPECS['search_tags']['limit']]


def _tool_tag_detail(conn, names, cfg):
    """tag_detail 工具：一批标签的确切含义（复用输入侧那套 classify_tags，含 wiki 摘要与近似建议）。"""
    out = []
    for k, item in classify_tags(conn, names, cfg, with_wiki=True).items():
        out.append(dict(item, name=k))
    return out[:_TOOL_SPECS['tag_detail']['limit']]


def _tool_cooc(conn, seeds, exclude, cfg, warnings):
    """cooc 工具：给一批种子标签，返回常与它们同现的标签（lift 排序 + 口径一致性过滤，见 cooc_recommendations）。

    只回 name/lift/seed_hits —— `count`/`post_count` 对模型判断没用，白占 token。
    """
    seeds = [s for s in seeds if s]
    if not seeds:
        return []
    drop = {e for e in exclude if e} | set(seeds)
    rows = cooc_recommendations(conn, seeds, drop, cfg, warnings)
    return [{'name': c.get('name'), 'lift': c.get('lift'), 'seed_hits': c.get('seed_hits')}
            for c in rows][:_TOOL_SPECS['cooc']['limit']]


def _tool_tag_groups(names):
    """tag_groups 工具：标签 → 所属标签组 + 同组成员。

    数据源是 data/tag_groups.json（**不是 SQLite**），复用 translation._load_tag_groups_cache
    的进程级缓存 —— 爬取完成后 translation.py 会把它置 None，所以这里不必自建缓存。
    members 按字母序截断（没有 DB 连接，拿不到 post_count 排序），`member_total` 给出真实组大小。

    注意：tag_to_groups 只覆盖一万多个标签，`groups` 为空**只说明库里没收录它的分组**，
    不是「它有冗余」—— 这条口径同时写进了 prompts/prompt_adjust.txt，别在这里补猜测。
    """
    from tageditor.translate.translation import _load_tag_groups_cache
    tg = _load_tag_groups_cache()
    tag_to_groups = tg.get('tag_to_groups') or {}
    group_to_tags = tg.get('group_to_tags') or {}
    cn_names = tg.get('group_cn_names') or {}

    out = []
    for name in names[:_TOOL_SPECS['tag_groups']['limit']]:
        # 预算按标签重置：预算的语义是「每个标签最多带回多少成员」。
        # 旧实现把 budget 初始化和递减都放在外层，第一个标签吃掉 500 后，
        # 后面所有标签的 members 全是空数组——看起来像「这些标签没有分组」。
        budget = _TG_MEMBER_BUDGET
        key = name.strip().lower().replace(' ', '_')
        groups = []
        for gid in (tag_to_groups.get(key) or [])[:_TG_MAX_GROUPS_PER_TAG]:
            members = sorted(set(group_to_tags.get(gid) or []))
            take = members[:max(budget, 0)]
            budget -= len(take)
            groups.append({'id': gid, 'cn_name': cn_names.get(gid, ''),
                           'member_total': len(members), 'members': take})
        out.append({'name': key, 'groups': groups})
    return out


def _run_tool(name, conn, values, cfg, warnings, exclude):
    """分派到具体工具实现。DB 类工具在 conn is None 时返回空；tag_groups 只读 JSON，照常可跑。"""
    if not values:
        return []
    if name == 'tag_groups':
        return _tool_tag_groups(values)
    if conn is None:
        warnings.append(f'标签库不可用，工具 {name} 本次没有结果')
        return []
    if name == 'search_tags':
        return _tool_search_tags(conn, values, exclude, cfg)
    if name == 'tag_detail':
        return _tool_tag_detail(conn, values, cfg)
    if name == 'cooc':
        return _tool_cooc(conn, values, exclude, cfg, warnings)
    return []


def _trim_tool_results(tool_results, warnings):
    """整块超过 _TOOL_RESULT_CHARS 时按块丢弃（先丢最大的那块），保证改写轮的输入不失控。"""
    while tool_results:
        size = len(json.dumps(tool_results, ensure_ascii=False))
        if size <= _TOOL_RESULT_CHARS:
            break
        biggest = max(tool_results, key=lambda k: len(json.dumps(tool_results[k], ensure_ascii=False)))
        tool_results.pop(biggest)
        warnings.append(f'工具结果过大，「{biggest}」本次未送入模型')
    return tool_results


def _available_tools(allowed):
    """本次开放的工具清单（进规划器的 payload）—— 被开关关掉的不写进去，模型自然不会点。"""
    return [{'name': n, 'args': {s['param']: s['example']}, 'bound': s['bound'], 'desc': s['desc']}
            for n, s in _TOOL_SPECS.items() if n in allowed]


def _tool_brief(tool_results):
    """progress 文案用的一句话摘要。"""
    return ' / '.join(f'{k} {len(v)} 条' for k, v in tool_results.items() if v) or '无命中'


def _normalize_plan(parsed):
    """规划器输出归一化。字段缺失 / 类型不对一律降级为空计划，**不抛**——
    「一个工具都不点」本来就是合法计划（纯格式类要求），不能当错误处理。"""
    if not isinstance(parsed, dict):
        parsed = {}
    tools = parsed.get('tools')
    if not isinstance(tools, list):
        tools = []
    return {
        'intent': str(parsed.get('intent') or '').strip(),
        'understanding': str(parsed.get('understanding') or '').strip(),
        'plan': str(parsed.get('plan') or '').strip(),
        'tools': [t for t in tools if isinstance(t, dict)],
    }


def execute_tool_calls(conn, calls, cfg, warnings, exclude, allowed):
    """执行规划器点名的工具 → {工具名: [结果...]}。

    三道防线，模型乱点也不会 500：
    1. 白名单 —— 名字不在 _TOOL_SPECS，或不在本次 allowed（前端开关决定）里 → 丢弃 + warnings
    2. 参数清洗 —— 非列表/非字符串/空串/重复 → 清理，超 bound 截断
    3. 单项 try/except —— 某个工具炸了只记 warnings，其余照常返回
    同一工具的多次调用**合并**（模型可能把关键词拆成几个调用），每个工具只执行一次。
    """
    if not isinstance(calls, list):
        return {}
    if allowed is None:
        allowed = set(_TOOL_SPECS)

    pending = {}   # tool -> [原始参数值, ...]
    for call in calls:
        if not isinstance(call, dict):
            continue
        name = (call.get('tool') or '').strip()
        spec = _TOOL_SPECS.get(name)
        if spec is None:
            warnings.append(f'规划器点名了未知工具「{name}」，已忽略')
            continue
        if name not in allowed:
            warnings.append(f'规划器点名了本次未开放的工具「{name}」，已忽略')
            continue
        if call.get(spec['param']) is not None:
            pending.setdefault(name, []).append(call.get(spec['param']))

    results = {}
    for name, raws in pending.items():
        spec = _TOOL_SPECS[name]
        merged = []
        for raw in raws:
            merged.extend(_clean_arg_list(raw, spec['bound'], warnings, name, spec['param']))
        merged = _clean_arg_list(merged, spec['bound'], warnings, name, spec['param'])
        try:
            found = _run_tool(name, conn, merged, cfg, warnings, exclude)
        except Exception as e:
            log.error(f"[PromptTool] 工具 {name} 执行失败: {e}")
            warnings.append(f'工具 {name} 执行失败：{e}')
            continue
        if found:
            results[name] = found   # 空结果不落 key：与「这个工具没被调用」对模型是一回事，省 token
    return results


# ── 模型调用层 ─────────────────────────────────────────────────────────────

def _system_prompt(key):
    """读取 prompts/<key>.txt（缺失即报错，与 llm_pipeline.get_system_prompt 同口径）。"""
    text = get_prompt(key)
    if not text:
        raise _PromptFatal(f'提示词文件缺失或为空: prompts/{key}.txt')
    return text


def _create_completion(client, attempts=3, label='prompt_tool', **kwargs):
    """带退避重试的 create：网络/5xx 重试 2 次；response_format 不被支持时立刻抛出交由调用方降级。

    本函数是**本页所有模型调用的唯一收口点**（规划轮 / 带图改写 / 修补轮都走它），
    所以指标日志放在这里一处即可覆盖三轮 —— 见 core/llm_metrics.py 的说明。
    失败路径也记耗时：超时前等了多久，本身就是「那 82 秒固定开销」的证据。
    """
    last = None
    model = kwargs.get('model', '-')
    for i in range(attempts):
        _t0 = time.perf_counter()
        try:
            resp = client.chat.completions.create(**kwargs)
            log_llm_usage(label, model, time.perf_counter() - _t0, resp,
                          note=f'attempt={i + 1}')
            return resp
        except Exception as e:
            log_llm_usage(label, model, time.perf_counter() - _t0, None,
                          note=f'attempt={i + 1} 失败={type(e).__name__}',
                          level=logging.WARNING)
            msg = str(e)
            if 'response_format' in msg or 'json_object' in msg:
                raise _UnsupportedResponseFormat(msg) from e
            last = e
            if i < attempts - 1:
                time.sleep(1.5 * (i + 1))
    raise last


def _parse_json_loose(text):
    """三级回退解析：json.loads → json_repair → 正则抽最外层 {...}。"""
    text = (text or '').strip()
    if not text:
        return None
    # 去掉 markdown 代码块围栏
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        import json_repair
        parsed = json_repair.loads(text)
        if isinstance(parsed, dict) and parsed:
            return parsed
    except Exception:
        pass
    m = re.search(r'\{.*\}', text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def _encode_image(file_path, cfg, warnings):
    """读图 → (base64, mime)。超字节上限或最长边超限时用 Pillow 压缩到 JPEG q90。

    压缩逻辑**已抽到 core/image_io.encode_for_vlm** —— 同一台 VLM 后端上，
    `tagger.py` 的「自然语言描述」路径早先一直是**原图直送**（无任何上限检查），
    与本页一个压一个不压。两条路径现在共用同一份实现与同一套默认上限，
    改口径只改一处。
    """
    from tageditor.core.image_io import encode_for_vlm
    ext = os.path.splitext(file_path)[1].lstrip('.').lower() or 'png'
    with open(file_path, 'rb') as f:
        raw = f.read()
    return encode_for_vlm(raw, ext,
                          max_bytes=cfg['image_max_bytes'],
                          max_side=cfg['image_max_side'],
                          warnings=warnings)


def _completion_text(resp):
    """取正式回答；为空且被 max_tokens 截断时抛 _PromptFatal（**不静默返回空结果**）。"""
    choice = resp.choices[0]
    content = (choice.message.content or '').strip()
    if content:
        return content
    finish = choice.finish_reason
    reasoning = getattr(choice.message, 'reasoning_content', None)
    if finish == 'length':
        raise _PromptFatal('模型输出被 max_tokens 截断（思考与正式回答共享额度）：'
                           '请调大 PROMPT_TOOL_MAX_TOKENS 或减少输入标签')
    if reasoning:
        raise _PromptFatal(f'模型把额度花在思考上没有正式回答（finish={finish}）：'
                           f'请确认 PROMPT_TOOL_THINKING=off')
    raise _PromptFatal(f'模型返回空内容（finish={finish}）')


def _build_image_content(images, label_prefix='参考图'):
    """把若干参考图编码成 OpenAI 多模态 content 片段，并按序打「图N」标记。

    为什么要打标记：用户会用「图1」「图2」指代（「用图1 的人物配图2 的动作」），
    而 OpenAI 接口的图片数组**没有编号字段** —— 模型只能按出现顺序数。
    所以在每张图前面插一条文字，让「图N」这个指代在上下文里有明确锚点。
    不标的话模型仍可能按顺序猜对，但一旦它数错，错误是静默的（改出来的提示词
    人物/动作张冠李戴，用户得自己发现）。
    """
    parts = []
    for i, img in enumerate(images or [], 1):
        b64, mime = img.get('b64'), img.get('mime')
        if not b64:
            continue
        if len(images) > 1:
            parts.append({'type': 'text', 'text': f'[{label_prefix}{i}]'})
        parts.append({'type': 'image_url',
                      'image_url': {'url': f'data:{mime};base64,{b64}'}})
    return parts


def _call_vlm_json(images, payload, cfg):
    """第 2 轮：带（多）图的综合改写，返回解析后的 JSON dict。

    `images` 是 [{'name','b64','mime'}, ...]，可为空（纯文本模式）。
    """
    from openai import OpenAI
    client = OpenAI(base_url=cfg['api_url'], api_key=cfg['api_key'], timeout=cfg['timeout'])
    system_prompt = _system_prompt('prompt_adjust')

    # 无图时的提示由调用方写进 payload['warnings']（这里再 copy 一份就传不回前端了）
    user_content = _build_image_content(images)
    user_content.append({'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)})

    extra = {}
    if cfg['thinking'] not in ('on', 'true', '1', 'enabled'):
        extra['extra_body'] = {'thinking': {'type': 'disabled'}}

    kwargs = dict(model=cfg['model'],
                  messages=[{'role': 'system', 'content': system_prompt},
                            {'role': 'user', 'content': user_content}],
                  temperature=cfg['temperature'],
                  max_tokens=cfg['max_tokens'],
                  **extra)
    try:
        resp = _create_completion(client, response_format={'type': 'json_object'},
                                  label='提示词优化/带图改写', **kwargs)
    except _UnsupportedResponseFormat:
        # 端点不支持 response_format：降级为不带，并在系统提示词里再强调一次只输出 JSON
        log.warning("[PromptTool] 端点不支持 response_format，降级重试")
        kwargs['messages'][0]['content'] = system_prompt + '\n\n只输出一个 JSON 对象，不要 markdown 代码块、不要解释文字。'
        resp = _create_completion(client, label='提示词优化/带图改写', **kwargs)

    content = _completion_text(resp)
    parsed = _parse_json_loose(content)
    if not isinstance(parsed, dict):
        raise _PromptFatal('模型输出无法解析为 JSON：' + content[:200])
    return parsed


def _call_json_text(prompt_key, payload, cfg, label, images=None):
    """JSON 调用：规划轮与修补轮共用。

    `images` 默认 None（纯文本）。规划轮现在会传参考图 —— 组合类需求
    （「用图1 的人物配图2 的动作」）必须看图才知道该去标签库查什么关键词，
    不看就只能从用户文字里猜。修补轮仍纯文本（它只处理未收录标签的替换，
    不涉及画面判断，重发图纯属浪费额度）。
    """
    from openai import OpenAI
    client = OpenAI(base_url=cfg['api_url'], api_key=cfg['api_key'], timeout=cfg['timeout'])
    system_prompt = _system_prompt(prompt_key)

    extra = {}
    if cfg['thinking'] not in ('on', 'true', '1', 'enabled'):
        extra['extra_body'] = {'thinking': {'type': 'disabled'}}

    if images:
        user_content = _build_image_content(images)
        user_content.append({'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)})
    else:
        user_content = json.dumps(payload, ensure_ascii=False)

    kwargs = dict(model=cfg['model'],
                  messages=[{'role': 'system', 'content': system_prompt},
                            {'role': 'user', 'content': user_content}],
                  temperature=cfg['temperature'],
                  max_tokens=cfg['max_tokens'],
                  **extra)
    try:
        resp = _create_completion(client, response_format={'type': 'json_object'},
                                  label=f'提示词优化/{label}', **kwargs)
    except _UnsupportedResponseFormat:
        # 端点不支持 response_format：降级为不带，并在系统提示词里再强调一次只输出 JSON
        log.warning("[PromptTool] 端点不支持 response_format，降级重试")
        kwargs['messages'][0]['content'] = system_prompt + '\n\n只输出一个 JSON 对象，不要 markdown 代码块、不要解释文字。'
        resp = _create_completion(client, label=f'提示词优化/{label}', **kwargs)

    text = _completion_text(resp)
    parsed = _parse_json_loose(text)
    if not isinstance(parsed, dict):
        raise _PromptFatal(f'{label}输出无法解析为 JSON：' + text[:200])
    return parsed


def _call_planner(payload, cfg, images=None):
    """规划轮（在带图改写之前）：模型自报意图并点名要查的工具。

    **带参考图**：它要决定「去标签库查什么关键词」。组合类需求（「用图1 的人物
    配图2 的动作」）不看图就只能从用户文字里猜，检索会明显不准 ——
    而这正是本页最主要的用法，所以这里传图。
    （早期是刻意不带图的：当时的场景只有单图校正，看图对「改什么」无增益。
    多图组合场景改变了这个判断。）
    """
    return _call_json_text('prompt_planner', payload, cfg, '规划轮', images=images)


def _call_llm_repair(payload, cfg):
    """第 2 轮：纯文本修补未收录标签（不重发图片），返回解析后的 JSON dict。"""
    return _call_json_text('prompt_repair', payload, cfg, '修补轮')


# ── diff 归一与输出契约 ────────────────────────────────────────────────────

_VALID_OPS = {'keep', 'add', 'remove', 'modify'}


def _normalize_diff(parsed, entries, conn, cfg, warnings):
    """防御性归一：保证前端拿到的 diff 结构自洽且覆盖全部输入标签。

    1. 模型没提到的输入条目补 {op:'keep'}（前端永远拿到完整列表）
    2. add/modify 的目标标签逐个回库校验，合并 status/cn_name/category/post_count/suggestions
    3. op 非法 / tag 为空 → 丢弃并记 warnings
    4. 返回 (diff, uncollected_targets) —— 后者非空时触发第 2 轮修补
    """
    from tageditor.db.build_tag_db import normalize_tag_key

    # 按调用时从 prompts/prompt_adjust.txt 解析「新增 ≤ N 条」，而不是用 import 期常量：
    # 提示词可热更新，冻住的常量会让用户改了 12→8 之后代码仍放行 12 条（无告警）。
    max_add = _load_max_add()

    raw_diff = parsed.get('diff')
    if not isinstance(raw_diff, list):
        warnings.append('模型返回的 diff 不是列表，已按全部保留处理')
        raw_diff = []

    by_key = {}
    for item in raw_diff:
        if not isinstance(item, dict):
            continue
        op = (item.get('op') or '').strip().lower()
        if op not in _VALID_OPS:
            warnings.append(f'模型返回了非法操作 op={item.get("op")!r}，已丢弃该条')
            continue
        tag = (item.get('tag') or '').strip()
        if not tag:
            warnings.append('模型返回了空标签，已丢弃该条')
            continue
        key = normalize_tag_key(item.get('from') if op == 'modify' else tag)
        if not key:
            continue
        by_key.setdefault(key, {'op': op, 'tag': tag,
                                'from': (item.get('from') or '').strip(),
                                'reason': (item.get('reason') or '').strip(),
                                'cn_name': (item.get('cn_name') or '').strip(),
                                'weight': _sanitize_weight(item.get('weight'))})

    diff = []
    for e in entries:
        key = normalize_tag_key(e['tag'])
        got = by_key.get(key)
        if not got:
            diff.append({'op': 'keep', 'tag': e['tag'], 'raw': e['raw'],
                         'weight': e['weight'], 'reason': '模型未提及，默认保留'})
            continue
        op = got['op']
        if op == 'modify':
            diff.append({'op': 'modify', 'tag': got['tag'], 'from': e['tag'],
                         'raw': e['raw'], 'weight': e['weight'],
                         'cn_name': got['cn_name'], 'reason': got['reason']})
        elif op == 'remove':
            diff.append({'op': 'remove', 'tag': e['tag'], 'raw': e['raw'],
                         'weight': e['weight'], 'reason': got['reason']})
        else:
            # 只有 add 落到已有标签上时才退化成 keep，避免同一标签既在原文又"新增"
            diff.append({'op': 'keep', 'tag': e['tag'], 'raw': e['raw'],
                         'weight': e['weight'], 'reason': got['reason'] or '保留'})

    adds = []
    for key, got in by_key.items():
        if got['op'] != 'add':
            continue
        # 同一标签既在原文里又被"新增" → 交给上面那条 keep，不重复列出
        if any(normalize_tag_key(e['tag']) == key for e in entries):
            continue
        adds.append({'op': 'add', 'tag': got['tag'], 'weight': got['weight'],
                     'cn_name': got['cn_name'], 'reason': got['reason']})
    if len(adds) > max_add:
        warnings.append(f'模型新增了 {len(adds)} 条标签，已截断到 {max_add} 条'
                        f'（上限取自 prompts/prompt_adjust.txt 的硬规则 4）')
        adds = adds[:max_add]
    diff.extend(adds)

    # 校验 add/modify 的目标标签（remove/keep 的目标本来就在输入里，输入侧已校验过）
    targets = [d['tag'] for d in diff if d['op'] in ('add', 'modify')]
    knowledge = validate_tags(conn, targets, cfg) if targets else {}
    uncollected = []
    for d in diff:
        if d['op'] not in ('add', 'modify'):
            continue
        info = knowledge.get(normalize_tag_key(d['tag'])) or {'status': 'uncollected'}
        d.update(info)
        if not d.get('cn_name'):
            d['cn_name'] = ''
        if info.get('status') == 'uncollected':
            uncollected.append({'key': normalize_tag_key(d['tag']), 'tag': d['tag'],
                                'op': d['op'], 'from': d.get('from', ''),
                                'reason': d.get('reason', ''),
                                'suggestions': info.get('suggestions') or []})
    return diff, uncollected


def _repair_key(item):
    """修补轮 diff 条目的匹配键：modify 用 from 对齐，其余用 tag。"""
    from tageditor.db.build_tag_db import normalize_tag_key
    op = (item.get('op') or '').strip().lower()
    name = (item.get('from') if op == 'modify' else item.get('tag')) or ''
    return normalize_tag_key(name)


def _apply_repair(base_diff, repair_parsed, uncollected):
    """把第 2 轮的裁决**合并**到第 1 轮结果上。

    刻意不做"整体替换"：模型若没把未裁决的条目带全，整体替换会把第 1 轮的 remove/keep
    悄悄退回成 keep（等于什么都没改）。这里只应用被裁决标签的结论。
    """
    from tageditor.db.build_tag_db import normalize_tag_key
    uc = {u['key']: u for u in uncollected}
    by_tag = {}
    for d in base_diff:
        if d['op'] in ('add', 'modify'):
            by_tag[normalize_tag_key(d['tag'])] = d
    raw = repair_parsed.get('diff')
    if not isinstance(raw, list):
        return base_diff
    for item in raw:
        if not isinstance(item, dict):
            continue
        op = (item.get('op') or '').strip().lower()
        if op not in _VALID_OPS:
            continue
        key = _repair_key(item)
        if key not in uc:
            continue        # 只管被裁决的标签，其余一律以第 1 轮为准
        base = by_tag.get(key)
        if base is None:
            continue
        reason = (item.get('reason') or '').strip()
        new_tag = (item.get('tag') or '').strip()
        base['repaired'] = True
        if op == 'remove':
            if base['op'] == 'add':
                base['op'] = 'dropped'      # 新增项被删 → 直接从 diff 移除
            else:
                base['op'] = 'remove'
                base['tag'] = base.get('from') or base['tag']
            base['reason'] = reason or base.get('reason') or ''
        elif op == 'modify' and new_tag:
            # add 项被换成真实标签 → 仍是新增；modify 项 → 换掉目标名
            if base['op'] == 'modify':
                pass
            base['tag'] = new_tag
            # _sanitize_weight 的 fallback 用原值：模型在 modify 里没写 weight
            # （返回 None 或缺字段）时必须保留第 1 轮定下的权重。
            # 旧写法 item.get('weight', base.get('weight')) 只在「键不存在」时兜底，
            # 模型显式返回 "weight": null 时会用 None 覆盖掉原本正确的权重，
            # 前端拼出 (tag:null) 或直接丢权重语法。
            base['weight'] = _sanitize_weight(item.get('weight'), base.get('weight'))
            base['reason'] = reason or base.get('reason') or ''
        else:   # keep：保留原结论，只更新理由
            if reason:
                base['reason'] = reason
    return [d for d in base_diff if d.get('op') != 'dropped']


# ── 路由：主流程（SSE）──────────────────────────────────────────────────────

def _save_result_to_session(sid, prompt_raw, user_request, result):
    """把本轮结果写回会话（会话是整体：图 + 输入 + 产出装在一起）。

    **只存原始结果，不存派生显示态**（final_prompt 由前端按勾选态拼）——
    存了它就会与 diff 的勾选状态构成两个真相来源，加载时不知道信谁。
    """
    from tageditor.translate.prompt_workspace import read_session, write_session
    data = dict(read_session(sid) or {})
    if data.get('result'):
        data.setdefault('versions', []).append({key: data.get(key) for key in
                                               ('prompt', 'request', 'result', 'updated_at')})
    data['prompt'] = prompt_raw
    data['request'] = user_request
    data['result'] = result
    # 这里**不写 title**：标题由 `prompt_workspace.session_title()` 读时从
    # `prompt` 现算。落盘一份就会与 prompt 脱节 —— 用户改了提示词重跑，
    # 磁盘上还是上一轮的标题，而列表显示的是算出来的（两个真相来源）。
    write_session(sid, data)


@prompt_tool_bp.route('/prompt_adjust', methods=['POST'])
def prompt_adjust():
    """主路由：规划（带参考图）→ 本地执行工具 → 多图改写 → 未收录修补（SSE 流式）。

    参考图属于**当前会话**（prompt_workspace/sessions/<sid>/images/），
    与标签编辑的 uploads/ 完全无关。顺序即语义：下标 +1 = 提示词里的「图1 / 图2」。
    """
    data = request.get_json(silent=True)
    # 合法 JSON 的非对象（列表/字符串）不能兜成 {} 往下走：那是「没看懂参数就执行」
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    prompt_raw = data.get('prompt') or ''
    user_request = (data.get('request') or '').strip()
    sid = (data.get('sid') or '').strip()
    # 必须显式判类型：`data.get('options') or {}` 只在 None/''/{}/0 时兜底，
    # 前端传成列表时它原样返回 list，下游 options.get(...) 直接 AttributeError → 500。
    options = data.get('options')
    if not isinstance(options, dict):
        options = {}

    # 前置校验：失败仍是普通 JSON 400（前端按 Content-Type 分流）
    # 「优化要求」必填：没有它就没有本次调整的目标（提示词本身可空，允许从零/纯描述起步）
    if not user_request:
        return jsonify({'error': '请填写优化要求（告诉模型怎么改这份提示词）'}), 400

    from tageditor.translate.prompt_workspace import (
        MAX_SUBMIT_IMAGES, list_images, resolve_image, selected_images, session_dir)
    if session_dir(sid) is None:
        return jsonify({'error': '会话不存在或已删除，请新建会话'}), 400

    # 参考图取**会话内被勾选的那几张**，顺序仍是工作区自然序（见 resolve_selection）。
    # 清单由服务端从会话目录自己列，前端不参与 —— 名字是路径的来源，让前端传
    # 「清单」就多一条「传的名字与会话里实际有的图不一致」的错路。勾选态落盘在
    # 会话里（selection.json），所以这里读到的是用户在工作台上的选择。
    all_names = list_images(sid)
    names = selected_images(sid)
    # 上限在这里硬校验一次：前端已拦、select 路由也拦，但**只有这里会真的花 token**。
    if len(names) > MAX_SUBMIT_IMAGES:
        return jsonify({'error': f'单次最多提交 {MAX_SUBMIT_IMAGES} 张参考图，'
                                 f'当前勾选 {len(names)} 张'}), 400
    image_paths = []
    for n in names:
        p = resolve_image(sid, n)
        if p is None:
            return jsonify({'error': f'参考图读取失败：{n}'}), 400
        image_paths.append((n, p))
    # 工作区张数要传进 generator：文案要区分「没勾」与「本来就没有图」三种情况
    workspace_count = len(all_names)

    try:
        # 提示词文件缺失时立刻 400（进 generator 之前，用户能看到明确原因）
        _system_prompt('prompt_planner')
        _system_prompt('prompt_adjust')
        _system_prompt('prompt_repair')
    except _PromptFatal as e:
        return jsonify({'error': str(e)}), 400

    from tageditor.translate.translation import (
        _register_cancel, _unregister_cancel, _cancel_name)

    def generate():
        # 并发守卫：同名旧轮先停掉，避免重复点击叠出多轮抢同一个模型端点。
        # 只停自己的名字，不影响同时可能在跑的标签库同步等操作。
        stale = _cancel_name('prompt_tool')
        if stale:
            log.warning('[PromptTool] 检测到 %d 个同名旧轮次，已请求其停止（本轮重新开始）', stale)

        cancel_evt = _register_cancel('prompt_tool')
        try:
            yield from _run(cancel_evt)
        except GeneratorExit:
            # 客户端断开 / 用户点「中断」：GeneratorExit 继承 BaseException，
            # 不走下面的 except Exception，必须在此处显式置位，
            # 否则 _run 内的 6 处 _cancelled() 检查全是死代码，已发出的 LLM 请求会跑满超时。
            #
            # 注意措辞：这条分支也覆盖页面刷新/导航，不只是用户点「中断」。
            cancel_evt.set()
            raise
        except _PromptFatal as e:
            log.error(f"[PromptTool] fatal: {e}")
            yield sse_event('fatal', {'error': str(e)})
        except Exception as e:
            import traceback
            traceback.print_exc()
            yield sse_event('fatal', {'error': f'内部错误：{e}'})
        finally:
            _unregister_cancel('prompt_tool', cancel_evt)

    def _run(cancel_evt):
        cfg = get_prompt_tool_config()
        warnings = []
        total = 6

        def _cancelled():
            return cancel_evt.is_set()

        yield sse_event('progress', {'current': 0, 'total': total, 'item': '正在准备...'})

        # 阶段 1：读取参考图（独立工作区，与标签编辑的 uploads/ 无关）
        # 带上工作区总数：勾了 0 张时显示「未勾选（工作区 8 张）」，
        # 而不是「读取参考图（0 张）」——后者看着像是图丢了
        if image_paths:
            _img_brief = f'{len(image_paths)} 张'
        elif workspace_count:
            _img_brief = f'未勾选（工作区 {workspace_count} 张）'
        else:
            _img_brief = '无'
        yield sse_event('progress', {'current': 1, 'total': total,
                                     'item': f'读取参考图：{_img_brief}'})
        if _cancelled():
            yield sse_event('cancelled', {'message': '已取消'})
            return
        images = []          # [{'name','b64','mime'}, ...]，顺序即「图1/图2」
        for nm, path in image_paths:
            try:
                b64, mime = _encode_image(path, cfg, warnings)
                images.append({'name': nm, 'b64': b64, 'mime': mime})
            except Exception as e:
                # 单张读失败不该毁掉整轮：丢掉这张并在 warnings 里点名，
                # 否则模型看到的编号会与用户说的「图2」错位（静默错位比报错更糟）
                warnings.append(f'参考图 {nm} 读取失败（{e}），本次未送模型')
                log.error('[PromptTool] 参考图读取失败 %s: %s', nm, e)
        # 三种「没有图」必须给三种文案。现在工作区可以有几十张而勾选为空，
        # 若一律说「本次没有参考图」，用户眼前摆着一屏缩略图却读到这句话，
        # 只会认为功能坏了 —— 文案与眼前画面不一致比行为本身更伤人。
        if not images and image_paths:
            warnings.append('所有参考图都读取失败，本次改为纯文本模式')
        elif not images and workspace_count:
            warnings.append(f'本次未勾选任何参考图（工作区里有 {workspace_count} 张），'
                            f'模型看不到图，只依据提示词与文字要求调整')
        elif not images:
            # 写进共享的 warnings 列表：模型与前端结果页看到的是同一条（别改回 _call_vlm_json 内部 copy）
            warnings.append('本次没有参考图，只依据提示词与文字要求调整')

        # 实际送模型的清单（编号 + 文件名）。规划轮、改写轮、complete 事件三处共用，
        # 各拼一遍的话编号口径迟早会漂 —— 而编号错位是静默的（模型改得看着正常，
        # 人物与动作却张冠李戴）。**注意保持与 _build_image_content 同一顺序。**
        model_images = [{'index': i + 1, 'name': im['name']}
                        for i, im in enumerate(images)]

        # 勾选制带来的新错法：用户把「用图3 的人物」写进了优化要求，之后却取消了
        # 图3 的勾选（或那时工作区还没第 3 张）。编号是**连续重排**的，所以模型眼里
        # 的「图2」可能是另一张图 —— 这个检查抓不到重排，但「提到的编号超出了本次
        # 送出的张数」是确定性的错，能抓的就必须响亮报出来。
        mentioned = {int(m) for m in re.findall(r'图\s*(\d+)', user_request)}
        missing = sorted(n for n in mentioned if n > len(images))
        if missing:
            sent = '、'.join('图%d' % im['index'] for im in model_images) or '无'
            warnings.append(
                '优化要求里提到了「%s」，但本次只送出 %d 张（%s）—— 那个编号没有对应'
                '的图，模型看不到它，结论可能对不上'
                % ('、'.join('图%d' % n for n in missing), len(images), sent))

        # 阶段 2：解析输入提示词
        parsed = _split_prompt_entries(prompt_raw)
        yield sse_event('progress', {
            'current': 2, 'total': total,
            'item': f"解析输入提示词：标签 {len(parsed['tags'])} 条，描述 {len(parsed['prose'])} 字"})

        conn = None
        if options.get('use_db', True):
            from tageditor.translate.translation import _get_tag_db_conn
            conn = _get_tag_db_conn()
        if conn is None:
            warnings.append('标签库不可用，本次未做检索与校验（新增标签无法保证真实）')
            use_db = False
        else:
            use_db = True

        entries_knowledge, raw_knowledge = ([], {})
        if use_db:
            entries_knowledge, raw_knowledge = build_input_knowledge(conn, parsed['tags'], cfg)
        else:
            entries_knowledge = [{'raw': e['raw'], 'tag': e['tag'], 'weight': e['weight']}
                                 for e in parsed['tags']]
        in_db_count = sum(1 for k in raw_knowledge.values() if k.get('status') == 'in_db')
        yield sse_event('progress', {
            'current': 2, 'total': total,
            'item': f"解析输入提示词：标签 {len(parsed['tags'])} 条（库内命中 {in_db_count} 条）"
                    f"，描述 {len(parsed['prose'])} 字"})

        # 阶段 3：让模型判断优化意图与检索计划（带参考图，见 _call_planner 的 docstring）
        yield sse_event('progress', {'current': 3, 'total': total,
                                     'item': '让模型判断优化意图与检索计划（2~5 秒）'})
        if _cancelled():
            yield sse_event('cancelled', {'message': '已取消'})
            return
        exclude = set()
        for e in parsed['tags']:
            exclude.add(e['tag'].strip().lower().replace(' ', '_'))
        # 本次开放哪些工具，由前端两个开关决定（关掉的工具不进规划器清单，模型自然不会点）
        allowed = {'tag_groups'}
        if use_db:
            allowed |= {'search_tags', 'tag_detail'}
        if use_db and options.get('use_cooc', True):
            allowed.add('cooc')

        plan, planner_ok = _normalize_plan(None), True
        try:
            plan = _normalize_plan(_call_planner({
                'user_request': user_request,
                'reference_images': model_images,
                'input_mode': parsed['mode'],
                'input_prompt': entries_knowledge,
                'input_prose': parsed['prose'],
                'available_tools': _available_tools(allowed),
                'warnings': warnings,
            }, cfg, images=images))
        except Exception as e:
            # 规划器是**增强**不是必需：失败就降级继续（没有工具结果仍可改写），绝不 fatal
            planner_ok = False
            log.error(f"[PromptTool] 规划轮失败，降级为关键词直检: {e}")
            warnings.append(f'意图规划失败（{e}），已改用关键词直接检索兜底')

        # 阶段 4：本地执行检索计划（零 LLM）
        yield sse_event('progress', {'current': 4, 'total': total, 'item': '执行检索计划'})
        if _cancelled():
            yield sse_event('cancelled', {'message': '已取消'})
            return
        tool_results = execute_tool_calls(conn, plan['tools'], cfg, warnings, exclude, allowed)
        if not planner_ok and 'search_tags' in allowed:
            # 兜底：规划失败时用规则抽词直检（_extract_terms 现在只剩这个用途），
            # 至少给改写阶段一份真实词表，否则它一个新标签都加不了
            fallback_terms = _extract_terms(user_request, limit=12)
            fallback_terms += [t for t in _extract_terms(parsed['prose'], limit=6)
                               if t not in fallback_terms]
            if fallback_terms:
                got = _tool_search_tags(conn, fallback_terms[:16], exclude, cfg)
                if got:
                    tool_results['search_tags'] = got
        _trim_tool_results(tool_results, warnings)
        yield sse_event('progress', {
            'current': 4, 'total': total,
            'item': f"执行检索计划：{_tool_brief(tool_results)}"})

        if _cancelled():
            yield sse_event('cancelled', {'message': '已取消'})
            return

        # 阶段 5：调用视觉模型
        yield sse_event('progress', {
            'current': 5, 'total': total,
            'item': (f'调用视觉模型（{len(images)} 张参考图，10~60 秒）' if images
                     else '调用视觉模型（未勾选参考图，10~60 秒）' if workspace_count
                     else '调用视觉模型（无参考图，10~60 秒）')})
        payload = {
            'input_mode': parsed['mode'],
            'input_prompt': entries_knowledge,
            'input_prose': parsed['prose'],
            'user_request': user_request,
            'planner_intent': plan['intent'],
            'planner_plan': plan['plan'],
            # 参考图清单（编号 + 文件名）。图片本体按同样顺序随消息送出，
            # 这里给一份文字副本，让模型能把「图N」与具体文件对上。
            'reference_images': model_images,
            'tool_results': tool_results,
            'warnings': warnings,
        }
        parsed_model = _call_vlm_json(images, payload, cfg)
        summary = (parsed_model.get('summary') or '').strip()
        caption = (parsed_model.get('caption') or '').strip()
        caption_note = (parsed_model.get('caption_note') or '').strip()

        if not caption:
            # 不静默给空串：能回落就回落（用户原来的描述），否则明确警告
            caption = parsed['prose']
            caption_note = caption_note or ('模型未返回描述，已保留原描述'
                                            if caption else '模型未返回描述')
            warnings.append('模型未返回自然语言描述' + ('，已沿用原描述' if caption else '，请手动补全'))

        if _cancelled():
            yield sse_event('cancelled', {'message': '已取消'})
            return

        diff, uncollected = ([], [])
        if use_db:
            diff, uncollected = _normalize_diff(parsed_model, parsed['tags'], conn, cfg, warnings)
        else:
            for e in parsed['tags']:
                diff.append({'op': 'keep', 'tag': e['tag'], 'raw': e['raw'],
                             'weight': e['weight'], 'reason': '标签库不可用，未做校验'})
            for item in (parsed_model.get('diff') or []):
                if isinstance(item, dict) and (item.get('op') or '').lower() == 'add' and item.get('tag'):
                    diff.append({'op': 'add', 'tag': item['tag'],
                                 'weight': _sanitize_weight(item.get('weight')),
                                 'cn_name': item.get('cn_name') or '',
                                 'reason': item.get('reason') or '', 'status': 'uncollected'})

        # 阶段 6：未收录标签修补（仅当存在未收录项）
        repaired = False
        if uncollected and use_db:
            yield sse_event('progress', {
                'current': 6, 'total': total,
                'item': f'修补未收录标签（{len(uncollected)} 条）'})
            if not _cancelled():
                try:
                    repair_parsed = _call_llm_repair({
                        'uncollected': uncollected,
                        'input_prompt': entries_knowledge,
                        'input_prose': parsed['prose'],
                        'user_request': user_request,
                        'planner_intent': plan['intent'],
                        'planner_plan': plan['plan'],
                        'caption': caption,
                        'diff': diff,
                        'tool_results': tool_results,
                    }, cfg)
                    diff = _apply_repair(diff, repair_parsed, uncollected)
                    new_caption = (repair_parsed.get('caption') or '').strip()
                    if new_caption:
                        caption = new_caption
                    if (repair_parsed.get('caption_note') or '').strip():
                        caption_note = repair_parsed['caption_note'].strip()
                    # 修补后重新校验一遍，仍未收录的留在 diff 里标红，由用户决定
                    targets = [d['tag'] for d in diff if d['op'] in ('add', 'modify')]
                    knowledge = validate_tags(conn, targets, cfg) if targets else {}
                    from tageditor.db.build_tag_db import normalize_tag_key
                    for d in diff:
                        if d['op'] in ('add', 'modify'):
                            info = knowledge.get(normalize_tag_key(d['tag']))
                            if info:
                                d.pop('suggestions', None)   # 换过名字后旧建议已失效
                                d.update(info)
                    repaired = True
                except _PromptFatal as e:
                    # 修补轮失败不该毁掉整轮结果：保留第 1 轮 diff，标记未收录即可
                    warnings.append(f'未收录标签自动修补失败：{e}')
                except Exception as e:
                    warnings.append(f'未收录标签自动修补失败：{e}')

        still_uncollected = [d['tag'] for d in diff
                             if d['op'] in ('add', 'modify') and d.get('status') == 'uncollected']
        stats = {
            'input_tags': len(parsed['tags']),
            'in_db': in_db_count,
            'keep': sum(1 for d in diff if d['op'] == 'keep'),
            'add': sum(1 for d in diff if d['op'] == 'add'),
            'remove': sum(1 for d in diff if d['op'] == 'remove'),
            'modify': sum(1 for d in diff if d['op'] == 'modify'),
            'uncollected': len(still_uncollected),
        }
        result = {
            'summary': summary,
            'caption': caption,
            'caption_note': caption_note,
            'input_mode': parsed['mode'],
            'diff': diff,
            'stats': stats,
            'warnings': warnings,
            'parsed_input': entries_knowledge,
            'plan': plan,
            'tool_results': tool_results,
            'repaired': repaired,
            'uncollected': still_uncollected,
            # 实际送入模型的参考图清单：编号 + 文件名。
            # 只回传清单不回传图片字节 —— 前端已经有缩略图，回传 base64 白占带宽。
            'reference_images': model_images,
        }

        # 落盘到会话：这是「会话是整体」的落点 —— 图在会话目录里，结果也写回它，
        # 关掉页面/换个会话再回来，这套东西仍原样在。失败只警告不打断：
        # 结果已经 yield 出去了，此时抛错会让用户拿到一个「明明算完了却报错」的界面。
        try:
            _save_result_to_session(sid, prompt_raw, user_request, result)
        except Exception as e:
            log.error('[PromptTool] 会话落盘失败 %s: %s', sid, e)
            result['warnings'] = warnings + [f'结果未能保存到会话（{e}），仅本次页面可见']

        yield sse_event('complete', result)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

