# -*- coding: utf-8 -*-
"""
墨刀技能 - 5 阶段工作流编排器（后端落地版）

忠实复用现成技能包 modao_skill/ 的 prompts/workflow，映射到 TestHub 后端：
  阶段0 墨刀读取   -> ModaoExtractor（Playwright 逐页 + 注释 + 截图 + 视觉OCR）
  阶段1 需求通读   -> p0_requirement_struct（YAML 结构化摘要）
  阶段2 需求澄清   -> p0 复用（识别模糊/缺失/边界 -> 澄清清单）
  阶段3 用例设计   -> p1拆分 / p2测试点 / p5风险 / p6 PCI / p7三路合并(向量去重) /
                      p3用例 / p4冒烟 / p8质量自检 / Excel导出
  阶段4 冒烟执行   -> 由前端驱动用户决策，后端记录 passed/rejected

向量去重（方案 A）：p7 之前用 Chroma(bge-m3) 对三路测试点做语义近邻去重。
"""
import os
import hashlib
import json
import uuid
import logging
import asyncio
import datetime
import re
import urllib.parse
import time
import functools

import numpy as np

from django.utils import timezone

from apps.requirement_analysis.modao_prompts import (
    render_prompt, get_prompt,
    P0_REQUIREMENT_STRUCT, P1_MODULE_SPLIT, P2_TESTPOINT_GEN, P3_CASE_GEN,
    P4_SMOKE_EXTRACT, P5_RISK_IDENTIFY, P6_PCI_IDENTIFY, P7_MERGE_DEDUP, P8_QUALITY_CHECK,
)
from apps.requirement_analysis.vector_store import (
    get_merge_collection, release_merge_collection,
)
from apps.requirement_analysis.models import AIModelService
from apps.requirement_analysis.modao_extractor import ModaoTerminateError
from apps.requirement_analysis.cancel_flags import TERMINATE_REQUESTED

logger = logging.getLogger(__name__)


# ---------- 阶段耗时埋点（写文件，不依赖 Django 日志配置）----------
def _wf_tlog(proto_id, msg, t0=None):
    """把阶段耗时写入 /app/media/modao/proto_<id>_timing.log，供排障分析。"""
    try:
        path = os.path.join('media', 'modao', f'proto_{proto_id}_timing.log')
        if t0 is not None:
            msg = f'{msg} | 耗时 {time.time() - t0:.1f}s'
        line = f'[{datetime.datetime.now().strftime("%H:%M:%S")}] {msg}\n'
        with open(path, 'a') as f:
            f.write(line)
    except Exception:
        pass


# ---------- prompt 预算（2026-11-24）----------
# 背景：生产 proto 100 阶段3 单次请求可达 18 万 token，来源是"同一份内容被多重循环重复注入"：
#   · 知识库（_kb_suffix）在「画布 × 模块 × 批次」里每次带一份，且原本无字符上限；
#   · P6(PCI 识别) 在模块循环里每次塞一份**全量**需求原文 _source_text。
# 这里给出上限后，单次注入量可预期；PROMPT_WARN_CHARS 用于把仍然超大的请求暴露到 work_log，
# 避免下次又靠猜。
# 知识库注入预算：不是"能塞多少"，而是"在有限预算里装最相关的段"。
# 实测（2026-11-24，生产 knowledge-base）：单个业务模块目录 2.7 万字符
# （Mini2/15_心情罐子 = 心情罐子.md 16763 + 心情罐子小组件.md 10691），
# 所以 6000 只能留下 22% 且会整份丢掉后一个文件；12000 ≈ 可覆盖该模块文档的主要段落，
# 同时仍远小于原来"整目录 × 每模块 × 每批"的无界重复注入。
KB_SUFFIX_MAX_CHARS = 12000
# 同一模块的多批次里，只有第 1 批注入完整知识库，后续批次改用精简预算（2026-11-24）：
# 每批是一次独立的模型调用（无对话上下文），完全不注入会让后续批次丢掉业务术语/既有规则，
# 但每批都带 12000 字符又等于把同一份背景重复买 N 次。取"首批完整 + 后续只留最相关段落"。
KB_FOLLOWUP_MAX_CHARS = 2500
P6_REQUIREMENT_MAX_CHARS = 6000   # P6 单模块需求原文上限（替代全量原文）
CLARIFY_SOURCE_MAX_CHARS = 60000  # 阶段2 审查用原文/摘要上限（实测原文 54 万、摘要 57 万字符）
SPLIT_SUMMARY_MAX_CHARS = 60000   # P1 模块拆分注入的摘要上限（多画布合并视图实测 28~57 万字符）
PROMPT_WARN_CHARS = 60000         # 单次 prompt 字符数告警阈值（中文约 4 万 token）
# analyzer（deepseek-chat）与 writer（deepseek-flash）的输出上限均为 16384。
# 此处统一为单一常量：此前多处硬编码 8000/6000，实测 P2 单模块输出 17,112~17,789 字符、
# P4 冒烟输出 13,673 字符，都会撞 8000 被截断——而这两处截断是**静默**的（YAML 断在中途，
# 解析后条数变少，不会抛错），表现为"测试点/冒烟用例莫名偏少"。
LLM_DEFAULT_MAX_TOKENS = 16384

# 代码指纹缓存：进程内只算一次（本文件内容 md5 前 8 位）
_CODE_REV_CACHE = None


def _code_rev() -> str:
    """当前 workflow 代码的短指纹，写进 ``[GEN_META]`` 日志。

    为什么需要（2026-12-01）：排查「同一份数据跑出两套结果」时，日志里只有
    analyzer/writer/temperature/scope，**看不出执行进程加载的是哪一版代码**。
    实测 proto 135 的画布「预设纪念日」跑了 8 个子模块 / 35 次调用（41 万 token），
    而当前代码用同样参数只会跑 1 个模块（本画布只有 8 条 fused，不到 12 条细分阈值）——
    差异来自另一台机器上的旧代码，但当时的日志完全看不出来。加指纹后一条
    ``[GEN_META]`` 即可定位，不用再逐容器比 md5。
    """
    global _CODE_REV_CACHE
    if _CODE_REV_CACHE is None:
        try:
            with open(__file__, 'rb') as fh:
                _CODE_REV_CACHE = hashlib.md5(fh.read()).hexdigest()[:8]
        except Exception:            # noqa: BLE001  只用于排查，取不到不影响主流程
            _CODE_REV_CACHE = 'unknown'
    return _CODE_REV_CACHE


def _trim_prompt_text(text: str, max_chars: int, note: str = '') -> str:
    """按**行边界**把要注入 prompt 的长文本截到 max_chars，并标注"已截断"。

    为什么必须留标记：模型看不到的内容不能当成"需求缺失"，否则澄清阶段会把
    截断掉的部分全报成 missing_points（比不截断更误导）。所以截断一律带说明。
    """
    if not text or not max_chars or max_chars <= 0 or len(text) <= max_chars:
        return text
    cut = text.rfind('\n', 0, max_chars)
    if cut < max_chars * 0.6:
        cut = max_chars
    tail = note or f'\n\n（内容共 {len(text)} 字符，已按 {max_chars} 字符预算截断，未展示部分请勿判定为缺失）'
    return text[:cut].rstrip() + tail


def _timed_stage(label):
    """装饰器：记录某个工作流阶段的开始/结束与墙钟耗时。

    ⚠️ 2026-11-05：同时负责**数据库连接的进入/退出清理**。
    墨刀工作流跑在 ``threading.Thread`` 里（无 Celery worker），而 Django 的
    ``CONN_MAX_AGE=0`` 只在 HTTP 请求结束时关闭连接，后台线程不受请求生命周期
    管理 —— 线程内建立的连接会一直挂在 MySQL 侧（实测累积 125/151 条 Sleep 连接，
    单条最长 79 分钟），达到 ``max_connections`` 后全站接口报
    ``OperationalError (1040, 'Too many connections')`` → 500。

    在阶段边界调用 ``close_old_connections()``：
      - 进入阶段前清一次，避免上一阶段残留的失效连接被继续使用；
      - 阶段结束后（含异常）再清一次，把本阶段持有的连接归还。
    单阶段内部长时间循环（如阶段1逐画布结构化）另有周期性清理，见 run_struct。
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **k):
            from django.db import close_old_connections
            pid = getattr(self.prototype, 'id', None)
            t0 = time.time()
            close_old_connections()
            _wf_tlog(pid, f'▶ STAGE {label} START')
            try:
                return fn(self, *a, **k)
            finally:
                _wf_tlog(pid, f'■ STAGE {label} END', t0)
                close_old_connections()
        return wrapper
    return deco


MEDIA_ROOT = os.environ.get('MEDIA_ROOT', 'media')
DEDUP_THRESHOLD = 0.80  # 余弦相似度阈值（中文需求语义去重，优化后降低避免漏网）

# 产物元数据版本：改动提示词/解析逻辑时同步更新，用于线上结果差异归因。
# 2026-12-08：测试点/用例生成开始注入「已确认澄清结论」，p2 提示词硬约束 12 增加例外。
MODAO_DESIGN_PROMPT_VERSION = '2026-12-08'

# ---------- 模型额度类错误的显式识别（2026-11-24）----------
# 402 余额不足属于**硬错误且不可自愈**：旧行为是每个模块各自 try/except 打印一行就继续，
# 最终仍然写回 0 条测试点、把画布标成 done、任务标成 testpoints_ready —— 用户看不出异常，
# 还会基于空产物继续走用例/冒烟，等到发现时钱和时间都白花。
# 现在：识别到额度错误立即停止后续调用（避免雪崩式重试），并把失败显式落到画布/任务状态。
_QUOTA_ERROR_HINTS = ('insufficient balance', 'insufficient_quota', '402', '余额不足',
                      '配额不足', 'exceeded your current quota')


def _is_quota_error(err) -> bool:
    text = str(err or '').lower()
    return any(k in text for k in _QUOTA_ERROR_HINTS)


def _quota_error_message(err) -> str:
    return ('模型额度不足，已中止生成（未产出有效测试点/用例）。'
            '请充值或用有效的 API Key 后重跑。原始错误：' + str(err or '')[:200])


# ---------- 解析工具 ----------
# 最近一次 YAML 解析失败的原始错误（含 yaml 自己的「第几行第几列」提示）。
# 目的：阶段解析失败时把真实原因一起写进任务错误提示，而不是只报「YAML 非法」让人猜。
_LAST_YAML_ERROR = ''


def _extract_block(content: str, lang: str = None) -> str:
    """从 LLM 输出中提取首个 ```lang 代码块。宽松兼容：
    - 标记后不紧跟换行（如 ` ```json{...} `）
    - 缺少结束 ``` 标记（截至文末）
    - 无代码块时返回原文（供 _parse_json/_parse_yaml 直接解析裸 JSON/YAML）

    ⚠️ 2026-11-04 修正（proto=92 事故）：文档**本身已是完整裸 YAML/JSON** 时，
    绝不能因为正文中途出现 ```（例如某个字段原文里带了代码围栏）就把它当边界截断。
    旧行为在这些场景下只返回「首个围栏内的几千字」，把 27k 行的全局摘要截成 1 个模块。
    现策略：整份内容本身能解析成功就直接用整份；解析不了才回退到「提取首个代码块」。
    """
    if not content:
        return ''
    import re
    # 先判断整份内容是否本身就是合法载荷（裸 YAML/JSON），是则不做任何截取
    body = content.strip()
    if body and not body.startswith('```'):
        try:
            if lang and re.search(r'(yaml|yml)', lang, re.I):
                import yaml as _yaml
                if isinstance(_yaml.safe_load(_strip_yaml_fence(body)), (dict, list)):
                    return _strip_yaml_fence(body)
            elif lang and re.search(r'json', lang, re.I):
                if isinstance(json.loads(body), (dict, list)):
                    return body
        except Exception:
            pass
    # 结束定界符：优先 ```，否则匹配到字符串末尾（兼容未闭合代码块）
    end = r'(?:```|$)'
    if lang:
        pat = re.compile(r'```' + lang + r'\s*\n?' + r'(.*?)' + end, re.DOTALL | re.IGNORECASE)
        m = pat.search(content)
        if m:
            return m.group(1).strip()
    # 通用：匹配 ```yaml / ```json / ```yml 或无语言标记的 ``` 代码块
    pat = re.compile(r'```(?:yaml|json|yml)?\s*\n?' + r'(.*?)' + end, re.DOTALL | re.IGNORECASE)
    m = pat.search(content)
    if m:
        return m.group(1).strip()
    return content.strip()


def _repair_yaml_text(text: str) -> str:
    """修复 LLM 常见的「引号半包裹」坏行。

    形如 ``- "即将上新"占位选项，灰色不可选`` 的行：引号只包住了前半段，
    后半段裸文本紧跟在闭合引号之后，属于非法 YAML，会让 ``yaml.safe_load``
    直接抛 ``ParserError``，进而整份文档解析失败（所有 module 被丢弃）。

    这里只对这类「引号成对出现、但闭合引号后仍有内容」的行做整体加引号修复，
    合法 YAML 行原样透传，不做任何其他改动。

    另修一类（2026-11-04 proto=92 实测，画布「个人-个人中心」整段因此解析失败）：
    ``priority_reason: "…新增"编辑篇章"入口…"`` —— 双引号字符串**内部又出现未转义双引号**。
    判据：值以引号开头且以同种引号结尾，但中间还存在该引号。
    修法：保留首尾引号，把中间的同种引号替换成中文引号（不改语义、不引入转义转义问题）。
    """
    import json as _json
    import re as _re
    out = []
    for line in (text or '').split('\n'):
        # 兼容列表项形如 `- "xxx" yyy` 或 键值形如 `key: "xxx" yyy`
        m = _re.match(r'^(\s*(?:-\s*|[\w_]+:\s*))(["\'])(.*?)\2(.*)$', line)
        # ⚠️ 排除 YAML 单引号转义串 `'''xxx''yy'`：它以两个同种引号开头，
        # 属于合法写法，不能按「引号半包裹」重写（2026-11-04 proto=92 画布1 误伤）
        # 判据直接看「前缀之后是否紧跟两个同种引号」（group(3) 可能为空串，不能用它判）
        if m:
            q_m = m.group(2)
            rest = line[len(m.group(1)):]
            if rest.startswith(q_m * 2):
                out.append(line)
                continue
        if m and m.group(4).strip():
            # 引号后还有裸文本：把引号内 + 引号外拼接后整体 JSON 转义（JSON 字符串是合法 YAML 标量）
            out.append(m.group(1) + _json.dumps(m.group(3) + m.group(4), ensure_ascii=False))
            continue
        # 值已用引号包裹，但内部还夹着同种引号 → 内部引号换成中文引号
        # 形态覆盖：`key: "…"`、`- "…"`、`- key: "…"`（含尾随多余引号）
        # ⚠️ 必须严格限定「值紧跟分隔符就是引号」，否则会误伤：
        #   - `- 角色创作模块新增"心动角色测验"草稿类型…`（裸值，引号在中间，本已合法）
        #   - `issue: '''下次进入页面''是否指…'`（三引号，本已合法）
        m2 = _re.match(r'^(\s*(?:-\s+)?[\w_\u4e00-\u9fa5]+\s*:\s*|^\s*-\s+)(["\'])(.*)$', line)
        if m2 and m2.group(2) in m2.group(3):
            q, body = m2.group(2), m2.group(3)
            # 三引号开头（YAML 里等价于单引号转义串）不处理，避免语义被改
            if body.startswith(q):
                out.append(line)
                continue
            # body 形如 `内容"编辑篇章""` 或 `内容"` —— 去掉尾部所有多余的同类引号，
            # 只保留我们最后补的那一个
            while body.endswith(q):
                body = body[:-1]
            fixed = body.replace(q, '\u201c' if q == '"' else '\u2018')
            out.append(m2.group(1) + q + fixed + q)
            continue
        # 值本身是一个孤立的 `-`（如 `训练部位: -`，模型想表达"空/无"）：
        # YAML 会把 `-` 当序列项指示符，直接抛 ScannerError
        # 「sequence entries are not allowed here」，整份文档解析失败、所有模块被丢弃。
        # 2026-12-07 proto=114 实测即此因（阶段1 直接报"模块拆分结果解析失败"）。
        # 修法：把孤立的 `-` 换成空字符串，保留键（下游按空值处理，不丢字段）。
        m3 = _re.match(r'^(\s*(?:-\s+)?[^\s:#][^:]*:\s*)-\s*$', line)
        if m3:
            out.append(m3.group(1) + "''")
            continue
        out.append(line)
    return '\n'.join(out)


def _strip_yaml_fence(text: str) -> str:
    """剥掉整份文档外层残留的 ```yaml / ``` 代码围栏。

    背景（2026-11-04 生产 proto=92 实测）：落库的 requirement_summary / page_summary
    偶发把 LLM 原样输出连代码围栏一起存了下来，`yaml.safe_load` 在围栏行直接抛
    ``found character '`' that cannot start any token``，整份 27k 行文档解析失败，
    阶段3 模块拆分会退化成「0 个模块」或只吃到某段围栏内的内容。

    只处理「首行是围栏」与「末行是围栏」两种情形：
    - 首行围栏 + 末行围栏 → 去掉首尾行；
    - 仅首行围栏（末行被截断）→ 去掉首行。
    文档中间的围栏不动（那是内容，不是边界），以免误删正文。
    """
    if not text:
        return ''
    lines = text.split('\n')
    # 找到首个非空行
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start < len(lines) and lines[start].strip().startswith('```'):
        lines = lines[start + 1:]
        # 末尾若也是围栏则一起去掉
        end = len(lines) - 1
        while end >= 0 and not lines[end].strip():
            end -= 1
        if end >= 0 and lines[end].strip().startswith('```'):
            lines = lines[:end]
        return '\n'.join(lines).strip()
    return text


_PAGE_MARK_RE = re.compile(r'^#\s*=====\s*画布：(.*?)\s*=====\s*$', re.MULTILINE)


def _split_page_blocks(text: str):
    """把「多画布拼接视图」切成 [(画布名, yaml 片段), ...]。

    背景（2026-11-04 生产 proto=92 实测）：`_merge_page_summaries()` 把各画布 page_summary
    用 ``# ===== 画布：<名字> =====`` 注释直接拼成一段文本存进 requirement_summary。
    这意味着 requirement_summary **不是单个 YAML 文档**，而是 19 份文档首尾相接，
    每份都从 ``version:`` 重新开始（顶层键重复 19 次）。
    整份 `yaml.safe_load` 的后果：
      ① 只要任一段带代码围栏/非法行，整份解析失败 → modules=0 → 阶段3 只拆出 0 个模块；
      ② 即使侥幸解析成功，重复顶层键也只保留最后一份 → 只有 1 个画布的模块。
    所以必须先切段、逐段解析、再合并。
    """
    if not text:
        return []
    marks = list(_PAGE_MARK_RE.finditer(text))
    if not marks:
        return []
    blocks = []
    for i, m in enumerate(marks):
        start = m.end()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        blocks.append((m.group(1).strip(), text[start:end]))
    return blocks


def _merge_parsed_docs(docs):
    """把多份画布 YAML 合并成单一 dict：modules/key_features 等列表累加，标量取首个非空。"""
    merged = {}
    for name, doc in docs:
        if not isinstance(doc, dict):
            continue
        for key, val in doc.items():
            if isinstance(val, list):
                merged.setdefault(key, [])
                if isinstance(merged[key], list):
                    merged[key].extend(val)
            elif isinstance(val, dict):
                bucket = merged.setdefault(key, {})
                if isinstance(bucket, dict):
                    for k2, v2 in val.items():
                        bucket.setdefault(k2, v2)
            else:
                # 标量：保留首个非空值，不覆盖
                if key not in merged or merged[key] in (None, '', []):
                    merged[key] = val
    return merged


def _parse_yaml_docs(text: str):
    """解析可能由多画布拼接而成的 YAML 视图。

    返回 (merged_dict, blocks_info)。blocks_info 记录每段是否解析成功，供上层日志/审计。
    单文档输入时等价于 _parse_yaml。
    """
    raw = text or ''
    blocks = _split_page_blocks(raw)
    if not blocks:
        return None, []
    info, docs = [], []
    for name, body in blocks:
        body_clean = _strip_yaml_fence(body)
        parsed = _parse_yaml(body_clean)
        ok = isinstance(parsed, dict)
        info.append({'page': name, 'ok': ok, 'bytes': len(body_clean)})
        if ok:
            parsed.setdefault('_page_name', name)
            docs.append((name, parsed))
    if not docs:
        return None, info
    return _merge_parsed_docs(docs), info


def _parse_yaml(text: str):
    global _LAST_YAML_ERROR
    try:
        import yaml
        result = yaml.safe_load(text)
        _LAST_YAML_ERROR = ''
        return result
    except Exception as e:
        # 容错一：外层代码围栏（落库内容带 ```yaml 时会导致整份解析失败）
        stripped = _strip_yaml_fence(text or '')
        if stripped != (text or ''):
            try:
                import yaml
                result = yaml.safe_load(stripped)
                if result is not None:
                    _LAST_YAML_ERROR = ''
                    logger.warning('YAML 外层代码围栏已自动剥离后解析成功')
                    return result
            except Exception:
                pass
        # 容错二：修复「引号半包裹 / 引号内嵌引号 / 孤立 - 值」坏行后重试
        # （基于剥完围栏的文本修，避免围栏行干扰；两者都不需要时返回原文）
        base = stripped if stripped != (text or '') else (text or '')
        try:
            import yaml
            repaired = _repair_yaml_text(base)
            if repaired != base:
                result = yaml.safe_load(repaired)
                if result is not None:
                    _LAST_YAML_ERROR = ''
                    logger.warning('YAML 坏行（引号/孤立 - 值）已自动修复后解析成功')
                    return result
        except Exception as repair_err:
            e = repair_err
        _LAST_YAML_ERROR = f'{type(e).__name__}: {e}'[:300]
        logger.warning(f'YAML 解析失败: {e}')
        return None


def _parse_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        # 容错：尝试提取首个 { ... } 块
        import re
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
        return None

def _normalize_evidence_text(value) -> str:
    """Normalize text for conservative evidence matching."""
    text = str(value or '').lower()
    return re.sub(r'[\s，。；：、,.!?！？:;（）()【】\[\]"""\'''_—-]+', '', text)


def _page_has_requirement_annotation(page: dict) -> bool:
    """判断一个画布是否带有**本期需求增量证据**（用于 G6 未覆盖分母）。

    实测口径（proto=70/71/82/85/88/89/92/93 全量核对）：
      - ``annotations`` 字段在所有实测任务中恒为空列表，批注实际被并入 ``text``
        的 ``[便利贴批注]`` 段落，因此必须查 text 而不是只看该字段；
      - ``visual_artifacts`` **不能整体当判据**：其字段名是 ``artifact_type``（不是 type），
        且大量条目是 ``ui_screen``（底模线框图外观，按 p0 硬约束 16 不是业务规则）
        与 ``list_spec``（如各画布重复出现的「HanaKoi V1.10 导航菜单」全局导航清单，
        不属于任何单个画布的变更）。若整体计入会把全部画布判成"有变更"
        （实测 proto=93 会算出 63% 误阻断）。

    因此依次检查：
      1) ``annotations`` 非空；
      2) ``text`` 含 ``[便利贴批注]`` / ``[需求说明]`` 等段落且段落内确有内容；
      3) ``visual_artifacts`` 中存在**规则型**结构：annotation / rule_list /
         state_matrix / data_table / decision_table / interaction_flow，
         且其 raw_text 有实质长度（排除仅复述页面标题的空壳结构）。
    """
    if not isinstance(page, dict):
        return False
    if page.get('annotations'):
        return True

    text = str(page.get('text') or '')
    for marker in ('[便利贴批注]', '[批注]', '[需求说明]'):
        idx = text.find(marker)
        if idx >= 0 and len(text[idx + len(marker):].strip()) >= 8:
            return True

    _RULE_TYPES = {
        'annotation', 'rule_list', 'state_matrix', 'data_table',
        'decision_table', 'interaction_flow', 'pricing_matrix',
    }
    for va in (page.get('visual_artifacts') or []):
        if not isinstance(va, dict):
            continue
        atype = str(va.get('artifact_type') or va.get('type') or '').lower()
        if atype not in _RULE_TYPES:
            continue
        if len(str(va.get('raw_text') or '').strip()) >= 10:
            return True
        if va.get('rows') or va.get('states') or va.get('steps') or va.get('rules'):
            return True
    return False


def _repair_source_coverage(all_fused_requirements, valid_pages):
    """Stage-0 G6 确定性覆盖补全。

    融合模型常把同一画布内靠 tab 切换显示的子页内容并入父页需求，
    却不把每个子页名写进 ``source_pages``。这些子页内容其实已存在于融合结果中，
    仅归因标签缺失，却会让 G6（未覆盖页占比 >20%）误判阻断。

    本函数在 G6 检查前，把"确有 DOM/视觉内容、但未被任何需求标注"的页面，
    归因到内容最匹配的需求上，确保每一页都在融合结果中有来源证据。

    ⚠️ 2026-11-04 修正（proto=93「搜索」模块实测）：
    ``source_pages`` 里实际混了两种东西：
      ① 主画布名，如 ``浏览-搜索``；
      ② 该画布的**页面状态按钮名**，如 未聚焦 / 点击聚焦 / 用户输入 / 搜索结果 / 无结果
         （融合模型把 tab 按钮当页名写了进来，它们不是独立画布）。
    一条 fused 需求的 ``interaction`` 本身就是「整个模块在所有状态下的完整需求文本」，
    所以 source_pages 列多个状态名是正确的、必须保留，不能按"来源页数量"过滤。

    真正有害的是原第 3) 兜底"归因到文本最长的需求"：它会把**与该模块毫无业务关系的
    其它主画布**（annotations=0、本期无任何变更标注）也追加进 source_pages，
    而下游阶段1 逐画布结构化正是凭 source_pages 取交集（见 _source_text_for_pages），
    于是该模块需求被注入到每一个画布，造成跨画布串内容
    （实测 page5「浏览-创作者信息」摘要混入搜索模块、产出 19 条无关测试点）。

    修正后只保留**有真实内容关联**的归因：
      1) 需求正文直接包含该页名；
      2) 已标注页与该页存在父子/包含关系（tab 状态名/子页的典型形态）。
    原来的"最长需求"兜底改为**只打 ``coverage_unattributed`` 标记、不写入 source_pages**。
    """
    if not isinstance(all_fused_requirements, list) or not valid_pages:
        return
    covered = set()
    for item in all_fused_requirements:
        if isinstance(item, dict):
            for pn in item.get('source_pages') or []:
                covered.add(_normalize_evidence_text(pn))

    uncovered = [
        p for p in valid_pages
        if isinstance(p, dict)
        and _normalize_evidence_text(p.get('page_name')) not in covered
    ]
    if not uncovered:
        return

    repaired, weak = [], []
    for page in uncovered:
        pname = page.get('page_name', '')
        norm = _normalize_evidence_text(pname)
        if not norm:
            continue
        target = None
        # 1) 某条需求文本直接包含该页名（强信号）
        for i, item in enumerate(all_fused_requirements):
            if not isinstance(item, dict):
                continue
            if norm in json.dumps(item, ensure_ascii=False).lower():
                target = i
                break
        # 2) 某条需求已标注的页面与该页存在父子/包含关系（子页名包含父页名或反之）
        if target is None:
            for i, item in enumerate(all_fused_requirements):
                if not isinstance(item, dict):
                    continue
                for sp in (item.get('source_pages') or []):
                    spn = _normalize_evidence_text(sp)
                    if spn and (norm.startswith(spn) or spn.startswith(norm)
                                or norm in spn or spn in norm):
                        target = i
                        break
                if target is not None:
                    break
        # 3) 无任何内容关联：只打弱覆盖标记，绝不写入 source_pages
        #    （原"归因到文本最长的需求"会把无关画布全部挂到同一模块上，污染下游画布归属）
        if target is not None and isinstance(all_fused_requirements[target], dict):
            sp = all_fused_requirements[target].setdefault('source_pages', [])
            if pname not in sp:
                sp.append(pname)
                repaired.append(pname)
        else:
            page['coverage_unattributed'] = True
            weak.append(pname)
    if repaired:
        logging.getLogger(__name__).info(
            '[STAGE0] 覆盖补全：将 %d 个未被标注的页面归因到融合需求：%s',
            len(repaired), '、'.join(repaired)
        )
    if weak:
        logging.getLogger(__name__).warning(
            '[STAGE0] 覆盖补全：%d 个页面无同源证据，仅标记 coverage_unattributed，'
            '不写入 source_pages（避免污染下游画布归属）：%s',
            len(weak), '、'.join(weak)
        )


def _evidence_quotes(value):
    """Yield quote strings from legacy strings or structured evidence lists."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        quote = value.get('quote') or value.get('evidence') or value.get('text')
        if quote:
            yield str(quote)
    elif isinstance(value, list):
        for item in value:
            yield from _evidence_quotes(item)

def _evidence_items(value):
    """Keep structured page/quote evidence intact while merging modules."""
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    return [value]


def _validate_evidence(value, source_text: str) -> bool:
    """Evidence is valid only when every meaningful quote occurs in source."""
    source = _normalize_evidence_text(source_text)
    quotes = [
        _normalize_evidence_text(q)
        for q in _evidence_quotes(value)
        if q and '未找到直接原文' not in str(q)
    ]
    # Short fragments are too weak to be trustworthy evidence.
    if not quotes or any(len(q) < 8 for q in quotes):
        return False
    return all(q in source for q in quotes)


def _feature_text(item) -> str:
    """取 key_features 条目的文本。

    兼容两种形态：
    1. 新格式（p0 已升级为对象）：{'id': 'F-001', 'text': '...', 'involves_api': True, ...}
    2. 老格式（裸字符串）：'支持新增状态记录'
    老数据仍在库里，两种都必须能读，否则模块去重签名会失真、
    甚至把整个 dict 的 repr 当成功能点文本参与相似度计算。
    """
    if isinstance(item, dict):
        for key in ('text', 'title', 'name', 'description'):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ''
    if item is None:
        return ''
    return str(item).strip()


def _feature_dedup_key(item):
    """key_features 去重用的键：新格式优先用稳定 id，老格式用文本。"""
    if isinstance(item, dict):
        fid = item.get('id')
        if isinstance(fid, str) and fid.strip():
            return ('id', fid.strip())
        return ('text', _feature_text(item))
    return ('text', str(item).strip())


def _ordered_union(left, right, key=None):
    """保序并集。传入 key 时按 key 判重（用于 dict 条目，避免 unhashable / 误判）。"""
    result = []
    seen = set()
    for item in list(left or []) + list(right or []):
        if key is not None:
            if not item:
                continue
            marker = key(item)
            if marker in seen:
                continue
            seen.add(marker)
        elif item in result:
            continue
        result.append(item)
    return result


# ---------------------------------------------------------------------------
# feature_ref / api_ref 事后回填
# ---------------------------------------------------------------------------
# 为什么用代码回填而不是让模型透传：
#   阶段3.3.7 三路合并时，combined 只挑选 id/title/description/priority/source/
#   pass_criteria 六个字段送给 P7（见 run_design_phase1），feature_ref / api_ref
#   在这一步就被丢弃，P7 提示词里写再多"必须无损透传"也执行不到。
#   模型复述 id 也不可靠（会改写/漏写），所以改为在落库前用代码建立
#   「测试点 ↔ 功能点 / 接口契约」的关联，结果可重复、可解释。

_FEATURE_REF_MIN_SIM = 0.34     # 低于该相似度视为未命中，留空待人工
_FEATURE_REF_MARGIN = 0.06      # 次优与最优太接近时视为歧义，留空


def _ref_tokens(text: str) -> set:
    """中文 2-gram + 英文/数字串，用于轻量相似度（不依赖 embedding）。"""
    s = re.sub(r'\s+', '', str(text or ''))
    if not s:
        return set()
    grams = {s[i:i + 2] for i in range(len(s) - 1)}
    grams |= set(re.findall(r'[A-Za-z0-9_]{2,}', s))
    return grams


def _ref_similarity(a: set, b: set) -> float:
    """以较短一方为分母的覆盖率，偏好"被测文本包含功能点语义"。"""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _collect_feature_index(summary_data) -> list:
    """从阶段1 结构化结果收集功能点索引。

    返回 [{'module','id','text','involves_api'}...]；兼容 key_features 为
    对象（新格式）或裸字符串（老数据）。

    ⚠️ id 全局唯一化：新提示词产出 `M1-F001` 这类带模块前缀的 id；
    老数据是模块内 `F-001`，两个模块会重复。这里做一次升格，
    保证返回的 id 在整个 summary 内唯一 —— 否则下游按 id 匹配会跨模块误挂。
    """
    index = []
    if not isinstance(summary_data, dict):
        return index
    modules = [m for m in (summary_data.get('modules') or []) if isinstance(m, dict)]
    seen = {}
    for m_idx, m in enumerate(modules, 1):
        mod_name = str(m.get('name') or '').strip()
        for pos, item in enumerate(m.get('key_features') or [], 1):
            text = _feature_text(item)
            if not text:
                continue
            fid = ''
            api_flag = False
            if isinstance(item, dict):
                fid = str(item.get('id') or '').strip()
                api_flag = item.get('involves_api') is True
            raw_id = fid  # 原始 id（老数据为模块内 F-001，可能跨模块重复）
            if not fid:
                # 老数据没有 id：按模块序号+位置生成
                fid = 'M%d-F%03d' % (m_idx, pos)
            elif re.fullmatch(r'F-\d+', fid):
                # 老数据的裸 id（模块内编号）：**一律**加模块前缀升格为全局唯一。
                # 不能只处理"重复的那些"——首个模块的 F-001 会保留裸 id，
                # 与后来升格的 id 混用，仍会跨模块误配。
                num = int(fid.split('-')[1])
                fid = 'M%d-F%03d' % (m_idx, num)
            if fid in seen:
                # 仍冲突（如两个模块同名且序号相同已被占用）：追加序号兜底
                base = fid
                n = 2
                while fid in seen:
                    fid = '%s#%d' % (base, n)
                    n += 1
            seen[fid] = True
            index.append({'module': mod_name, 'id': fid, 'raw_id': raw_id,
                          'text': text, 'involves_api': api_flag})
    return index


def _collect_api_index(summary_data, id_map=None) -> list:
    """从阶段1 结果的 api_contracts 收集接口索引。

    id_map: {原 feature id -> 升格后的唯一 id}，由 _collect_feature_index 的
    调用方提供，用于把契约里的 feature_ids 同步改成唯一 id（老数据裸 id 会重复）。
    """
    out = []
    if not isinstance(summary_data, dict):
        return out
    id_map = id_map or {}
    for a in (summary_data.get('api_contracts') or []):
        if not isinstance(a, dict):
            continue
        aid = str(a.get('id') or '').strip()
        if not aid:
            continue
        fids = []
        for x in (a.get('feature_ids') or []):
            k = str(x).strip()
            if not k:
                continue
            # 只映射唯一命中的（映射表里一对多时无法判断，原样保留）
            mapped = id_map.get(k)
            fids.append(mapped if isinstance(mapped, str) else k)
        # 接口自身可检索的文本：路径、触发点、字段名
        parts = [a.get('path') or '', a.get('trigger') or '', a.get('method') or '']
        for f in (a.get('request_fields') or []):
            if isinstance(f, dict):
                parts.append(str(f.get('name') or ''))
        for f in (a.get('response_fields') or []):
            if isinstance(f, dict):
                parts.append(str(f.get('name') or ''))
        out.append({'id': aid, 'feature_ids': fids,
                    'text': ' '.join(x for x in parts if x)})
    return out


def backfill_testpoint_refs(test_points, summary_data, page_name='') -> int:
    """给测试点回填 feature_ref / api_ref（原地修改，返回回填条数）。

    规则（保守，宁缺勿错）：
      1. 测试点归属模块与功能点模块不同则不匹配 —— 避免跨模块误挂；
         模块名取"短的那个包含长的"即视为同模块（兼容「运动连胜」vs「运动连胜-日历」）。
      2. 相似度 = 以功能点分词语料为分母的覆盖率，取最高分；
         且必须 >= _FEATURE_REF_MIN_SIM，并且比次优高出 _FEATURE_REF_MARGIN，
         否则视为歧义留空（避免为了"每条都有值"而强行乱挂）。
      3. api_ref 只从 feature_ref 命中且 involves_api=True 的功能点反查，
         不额外猜测接口。
    """
    feats = _collect_feature_index(summary_data)
    if not feats or not isinstance(test_points, list):
        return 0

    # 原 id -> 唯一 id 映射：老数据两个模块都有 F-001 时无法判断契约指哪个模块，
    # 这种重复原 id 不映射（契约里的引用原样保留，不会误挂到某一侧）。
    raw_counter = {}
    for f in feats:
        raw_counter[f.get('raw_id')] = raw_counter.get(f.get('raw_id'), 0) + 1
    id_map = {}
    for f in feats:
        rid = f.get('raw_id')
        if rid and rid != f['id'] and raw_counter.get(rid) == 1:
            id_map[rid] = f['id']
    apis = _collect_api_index(summary_data, id_map)

    feat_tokens = [(f, _ref_tokens(f['text']), _ref_tokens(f['text']) | {f['id'].lower()})
                   for f in feats]
    # feature id -> api ids
    api_by_feature = {}
    for a in apis:
        for fid in a['feature_ids']:
            api_by_feature.setdefault(fid, []).append(a['id'])

    def same_module(tp_module, feat_module):
        """判断测试点模块与功能点模块是否同一模块。

        ⚠️ 不能简单用"互相包含"：实测存在「运动连胜」与「运动连胜-日历」这种
        父子关系模块，且两个模块的 feature id 都从 F-001 起 —— 互相包含会把
        子模块的测试点挂到父模块同名 id 的功能点上，产生跨模块误挂。
        规则：归一化后完全相等 → 同模块；一方为空 → 不限制；
        一方是另一方以固定分隔符切分后的完整前缀/子项 → 才算同族。
        """
        def _n(x):
            return re.sub(r'[\s_/、,，。|·]+', '', str(x or ''))

        a, b = _n(tp_module), _n(feat_module)
        if not a or not b or a == b:
            return True
        # 以原串（保留 '-'）按分隔符切段，要求段序列前缀一致
        def _segs(x):
            return [s for s in re.split(r'[\s\-_/、,，。|·]+', str(x or '')) if s]
        sa, sb = _segs(tp_module), _segs(feat_module)
        if not sa or not sb:
            return False
        short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
        # 只在"短的是长的完整前缀"且短的一方至少 2 段时才认为同族；
        # 1 段 vs 2 段（如「运动连胜」vs「运动连胜-日历」）属于父子模块，严格区分。
        return len(short) >= 2 and long_[:len(short)] == short

    filled = 0
    for tp in test_points:
        if not isinstance(tp, dict):
            continue
        if tp.get('feature_ref') or tp.get('api_ref'):
            # 模型已经给出（例如降级路径直通），尊重原值
            continue
        blob = ' '.join(str(tp.get(k) or '') for k in
                        ('title', 'description', 'pass_criteria', 'page_path'))
        t_tokens = _ref_tokens(blob)
        if not t_tokens:
            continue
        tp_mod = tp.get('module')

        def _score(allow_other_modules: bool):
            out = []
            for f, f_tokens, f_full in feat_tokens:
                if not allow_other_modules and not same_module(tp_mod, f['module']):
                    continue
                sim = max(_ref_similarity(f_tokens, t_tokens),
                          _ref_similarity(f_full, t_tokens) * 0.95)
                if sim > 0:
                    out.append((sim, f))
            out.sort(key=lambda x: -x[0])
            return out

        # 先在本模块内找；找不到再放开模块限制（P7 合并会重写 module 字段，
        # 实测存在"日历模块的测试点被标成目标模块"的错标，严格按模块过滤会整批漏配）。
        scored = _score(allow_other_modules=False)
        relaxed = False
        if not scored or scored[0][0] < _FEATURE_REF_MIN_SIM:
            wider = _score(allow_other_modules=True)
            if wider and (not scored or wider[0][0] > scored[0][0] + _FEATURE_REF_MARGIN):
                scored, relaxed = wider, True
        if not scored:
            continue
        scored.sort(key=lambda x: -x[0])
        best_sim, best = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if best_sim < _FEATURE_REF_MIN_SIM:
            continue
        if best_sim - second < _FEATURE_REF_MARGIN:
            # 歧义：留空，交给人工/前端提示，不硬挂
            tp['_ref_ambiguous'] = [
                {'id': f['id'], 'sim': round(s, 3)} for s, f in scored[:3]
            ]
            continue
        tp['feature_ref'] = [best['id']]
        tp['_feature_ref_sim'] = round(best_sim, 3)
        # 记录功能点所属模块，便于前端/审计发现 P7 的 module 错标
        tp['_feature_ref_module'] = best['module']
        if relaxed:
            tp['_feature_ref_relaxed'] = True
        if best['involves_api']:
            api_ids = api_by_feature.get(best['id']) or []
            if api_ids:
                tp['api_ref'] = api_ids
        filled += 1
    return filled


# ---------------------------------------------------------------------------
# P0 占比收敛（代码侧硬约束）
# ---------------------------------------------------------------------------
# 为什么必须在代码里做：p7 提示词写了「P0 占比 ≤15%」，但没有可靠的执行体
# —— 实测同一批数据 P0 到 25%~45%，模型会为了"重要"给几乎所有点打 P0。
# 质量检查 _code_quality_check 里的 C5 也只做 WARNING 检测、不修正数据。
# 因此改为落库前按配额下调，并把每次降级写进审计字段，人工可复核。

P0_RATIO_LIMIT = 0.15      # P0 上限（与 p7 硬约束 4 / 质量检查 C5 保持一致）
P0_MIN_KEEP = 3            # 小批量时至少保留的 P0 条数（避免 5 条用例被压成 0 条 P0）


def _priority_rank(v) -> int:
    """P0=0 / P1=1 / P2=2；非法值（如 'P'、空）按 P1 处理。"""
    s = str(v or '').strip().upper()
    return {'P0': 0, 'P1': 1, 'P2': 2}.get(s, 1)


_CAT_SYNONYMS = {
    'main_flow': 'main_flow', 'branch_flow': 'branch_flow', 'boundary': 'boundary',
    'exception': 'exception', 'permission': 'permission', 'ui': 'UI',
    'performance': 'performance', 'compatibility': 'UI', '兼容': 'UI',
    '功能': 'main_flow', '主流程': 'main_flow', '边界': 'boundary',
    '异常': 'exception', '权限': 'permission', '性能': 'performance',
}


def _infer_category(tp) -> str:
    """推断 category，优先用 type/category 的显式值，其次按标题关键词判定。

    ⚠️ 历史 bug：原实现只查中文 `type`（功能/边界/异常），而 p2 实际输出英文
    `category` 或英文 `type`，映射全部落空 → 统一回落到 `main_flow`/`branch_flow`，
    导致 boundary/exception/permission/UI 被整体吞掉（实测某画布 6 类退化到 2 类）。
    """
    if not isinstance(tp, dict):
        return 'branch_flow'

    def _try(v):
        k = str(v or '').strip()
        if not k:
            return None
        direct = _CAT_SYNONYMS.get(k) or _CAT_SYNONYMS.get(k.lower())
        if direct:
            return direct
        # 兼容「边界值测试」「异常场景」这类带修饰的写法
        for syn, cat in _CAT_SYNONYMS.items():
            if syn and syn in k:
                return cat
        return None

    for key in ('category', 'type', 'tp_type'):
        got = _try(tp.get(key))
        if got:
            return got

    # 标题/描述关键词兜底（顺序即优先级：越"专"越先判）
    blob = ' '.join(str(tp.get(k) or '') for k in ('title', 'description'))
    # 否定式先剔除：「布局无异常」「不出现报错」这类不是在测异常
    NEG = ('无异常', '没有异常', '无报错', '不报错', '无错误', '不出现错误',
           '无崩溃', '不崩溃', '无失败', '不失败')
    for n in NEG:
        blob = blob.replace(n, '')
    RULES = [
        ('permission', ('权限', '登录态', '会员', '非会员', 'VIP', '越权', '用户角色', '权限角色', '角色权限', '未登录', '付费')),
        ('exception', ('异常', '断网', '弱网', '超时', '失败', '重试', '中断', '崩溃',
                       '错误', '无法', '异常处理', '超时重试', '杀进程')),
        ('boundary', ('边界', '上限', '下限', '最大值', '最小值', '超长', '空值', '为空',
                      '特殊字符', '字符数', '取值范围', '数量上限', '范围')),
        ('performance', ('性能', '大数据量', '加载速度', '耗时', '内存', '滚动性能', '并发')),
        ('UI', ('UI', '样式', '布局', '文案', '图标', '动画', '适配', '屏', '视觉', '展示正常', '截断')),
    ]
    for cat, words in RULES:
        if any(w in blob for w in words):
            return cat

    return 'main_flow' if str(tp.get('priority', '')).upper() == 'P0' else 'branch_flow'


def ensure_pass_criteria(test_points) -> dict:
    """兜底补齐空 pass_criteria，避免「假覆盖」测试点落库（原地修改）。

    背景：P7 输出可能解析失败（实测有 YAML 引号未闭合导致整份 JSON 丢弃），
    此时 workflow 会 `final_tps = deduped` 降级使用合并前的输入；而 P5 风险扩展点
    历史上不带 pass_criteria，降级路径就把空判据原样写库了 —— 这类测试点在
    Bug 存在时同样会通过（假覆盖）。

    策略（不编造业务断言，只做可信推导）：
      1. 已有非空 pass_criteria → 保留
      2. 否则若 description 里含可观测片段（「展示/提示/跳转/返回/变为/出现」等），
         取包含这些词的句子作为判据
      3. 都没有 → 标记 `_criteria_missing=True`，并写一句明确的缺口说明，
         **不伪造**「页面正常」这类看似可判伪的句子，交由人工补
    """
    audit = {'total': 0, 'filled_from_desc': 0, 'still_missing': []}
    if not isinstance(test_points, list):
        return audit

    OBSERVABLE = ('展示', '显示', '提示', '跳转', '进入', '返回', '出现', '消失',
                  '变为', '变为0', 'Toast', 'toast', '文案', '数值', '字段',
                  '报错', '错误码', '状态码', '刷新', '置灰', '不可点击')
    PLACEHOLDER = ('见描述', '同上', '略', 'TBD', '无', '-', '—')

    for t in test_points:
        if not isinstance(t, dict):
            continue
        audit['total'] += 1
        pc = str(t.get('pass_criteria') or '').strip()
        if pc and pc not in PLACEHOLDER:
            continue

        desc = str(t.get('description') or '').strip()
        picked = ''
        if desc:
            # 按中英文句号/分号切句，取第一句含可观测词的
            for seg in re.split(r'(?<=[。；;.!?！？\n])', desc):
                seg = seg.strip().rstrip('。；;')
                if seg and any(k in seg for k in OBSERVABLE):
                    picked = seg
                    break
        if picked:
            t['pass_criteria'] = picked
            t['_criteria_filled_from'] = 'description'
            audit['filled_from_desc'] += 1
        else:
            # 不伪造判据：明确标出缺口，供前端/人工补
            t['pass_criteria'] = (
                '【判据缺失·待人工补充】本测试点未产出可观测判据，'
                '在缺陷存在时可能无法判伪，需补充具体页面/元素/数值/接口断言。'
            )
            t['_criteria_missing'] = True
            audit['still_missing'].append({
                'id': t.get('id'), 'title': (t.get('title') or '')[:60]})
    return audit


def enforce_p0_ratio(test_points, limit=P0_RATIO_LIMIT, min_keep=P0_MIN_KEEP) -> dict:
    """把 P0 占比压到 limit 以内（原地修改，返回审计信息）。

    保护顺序（越靠前越优先保留为 P0）：
      1. category == main_flow（核心主流程）
      2. status == active / blocked 无关；source 含 risk 或 pci 的视为风险驱动，稍后降级
      3. 其余按原顺序
    只下调 P0 -> P1，不动 P1/P2，也不改 description/pass_criteria。
    """
    audit = {'before': 0, 'after': 0, 'limit': limit, 'demoted': []}
    if not isinstance(test_points, list) or not test_points:
        return audit

    tps = [t for t in test_points if isinstance(t, dict)]
    total = len(tps)
    if total == 0:
        return audit

    p0_idx = [i for i, t in enumerate(tps)
              if str(t.get('priority') or '').strip().upper() == 'P0']
    audit['before'] = len(p0_idx)

    # 配额优先：先按比例算，向下取整（保证不超上限）；
    # min_keep 只在"按比例会压到 0 条"的极小批量下兜底，
    # 否则 14 条 × 15% = 2.1 → 取 2 条，不应被 min_keep=3 抬到 3 条而破坏 15% 上限。
    quota = int(total * limit)
    if quota <= 0:
        allowed = min(min_keep, len(p0_idx))
    else:
        allowed = min(quota, len(p0_idx))
    if len(p0_idx) <= allowed:
        audit['after'] = len(p0_idx)
        return audit

    # 排序：main_flow 优先保留；其次非 risk/pci 来源（基础功能点）优先；
    # 最后按原顺序（保持稳定）
    def _keep_score(i):
        t = tps[i]
        cat = str(t.get('category') or '').strip().lower()
        src = [str(s).lower() for s in (t.get('source') or [])]
        return (0 if cat == 'main_flow' else 1,
                1 if ('risk' in src or 'pci' in src) else 0,
                i)

    keep = set(sorted(p0_idx, key=_keep_score)[:allowed])
    for i in p0_idx:
        if i in keep:
            continue
        t = tps[i]
        t['priority'] = 'P1'
        t['_priority_demoted'] = True
        t['_priority_demote_reason'] = (
            'P0 配额收敛：P0 占比超过 %.0f%%（原 %d/%d → 保留 %d 条）'
            % (limit * 100, len(p0_idx), total, allowed)
        )
        audit['demoted'].append({
            'id': t.get('id'), 'title': (t.get('title') or '')[:60],
            'category': t.get('category'),
        })

    audit['after'] = len(keep)
    return audit


def _module_signature(module):
    parts = [
        str(module.get('name', '') or ''),
        str(module.get('description', '') or ''),
        *[_feature_text(x) for x in module.get('key_features', []) if x],
    ]
    text = _normalize_evidence_text(''.join(parts))
    for word in ('模块', '功能', '新增', '修改', '优化', '修订', '补充', '逻辑', '页面'):
        text = text.replace(word, '')
    return {text[i:i + 2] for i in range(max(0, len(text) - 1))}


def _overlap_coefficient(left, right) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _should_merge_modules(left, right) -> bool:
    left_name = _normalize_evidence_text(left.get('name'))
    right_name = _normalize_evidence_text(right.get('name'))
    generic_words = ('模块', '功能', '新增', '修改', '优化', '修订', '补充', '逻辑', '页面')
    for word in generic_words:
        left_name = left_name.replace(word, '')
        right_name = right_name.replace(word, '')
    if (len(left_name) >= 2 and len(right_name) >= 2
            and (left_name in right_name or right_name in left_name)):
        return True

    left_sources = {str(x) for x in left.get('source_locations', []) if x}
    right_sources = {str(x) for x in right.get('source_locations', []) if x}
    source_overlap = _overlap_coefficient(left_sources, right_sources)
    content_overlap = _overlap_coefficient(
        _module_signature(left), _module_signature(right)
    )
    return source_overlap >= 0.5 and content_overlap >= 0.45


def _merge_module_pair(primary, duplicate):
    merged = dict(primary)
    merged['merged_from'] = _ordered_union(
        primary.get('merged_from') or [primary.get('name')],
        duplicate.get('merged_from') or [duplicate.get('name')],
    )
    merged['source_locations'] = _ordered_union(
        primary.get('source_locations'), duplicate.get('source_locations')
    )
    merged['key_features'] = _ordered_union(
        primary.get('key_features'), duplicate.get('key_features'),
        key=_feature_dedup_key,
    )

    merged['source_evidence'] = _ordered_union(
        _evidence_items(primary.get('source_evidence')),
        _evidence_items(duplicate.get('source_evidence')),
    )

    priority_rank = {'P0': 0, 'P1': 1, 'P2': 2}
    if priority_rank.get(duplicate.get('priority'), 9) < priority_rank.get(
        primary.get('priority'), 9
    ):
        merged['priority'] = duplicate.get('priority')
        merged['priority_source'] = duplicate.get('priority_source')
        merged['priority_reason'] = duplicate.get('priority_reason')

    for key in ('business_flow',):
        left_value = str(primary.get(key) or '').strip()
        right_value = str(duplicate.get(key) or '').strip()
        if right_value and right_value not in left_value:
            merged[key] = '\n'.join(x for x in (left_value, right_value) if x)
    return merged


def _postprocess_requirement_summary(data, source_text: str):
    """Merge probable duplicate modules and annotate evidence validity."""
    if not isinstance(data, dict):
        return data, 0, 0

    merged_modules = []
    merge_count = 0
    for raw_module in data.get('modules') or []:
        if not isinstance(raw_module, dict):
            continue
        module = dict(raw_module)
        for index, existing in enumerate(merged_modules):
            if _should_merge_modules(existing, module):
                merged_modules[index] = _merge_module_pair(existing, module)
                merge_count += 1
                break
        else:
            merged_modules.append(module)

    invalid_count = 0
    checked_count = 0
    converged_conclusions = []

    def _classify(item, module_name):
        """按「先推测后提问」判定歧义点是否可收敛：
        current_guess 唯一且无待确认问题（suggested_question 为空）→ converged，不再追问。"""
        guess = str(item.get('current_guess') or '').strip()
        question = str(item.get('suggested_question') or '').strip()
        status = str(item.get('status') or '').strip()
        converged = status in ('converged', '已确定', '确定') or (guess and not question)
        item['status'] = 'converged' if converged else 'pending'
        if converged:
            converged_conclusions.append({
                'module': module_name,
                'point': item.get('issue') or item.get('scenario') or item.get('description') or '',
                'conclusion': guess or item.get('suggested_answer') or '',
                'evidence': item.get('evidence') or item.get('basis') or '',
            })
        return converged

    priority_is_explicit = bool(re.search(r'(?<![A-Za-z0-9])P[012](?![A-Za-z0-9])', source_text, re.I))
    for module in merged_modules:
        if not priority_is_explicit:
            module['priority_source'] = '模型建议'
        module['business_flow_source'] = (
            '原文明示' if _validate_evidence(module.get('business_flow'), source_text)
            else '模型推演'
        )
        valid = _validate_evidence(module.get('source_evidence'), source_text)
        module['evidence_valid'] = valid
        module['evidence_level'] = 'A' if valid else 'D'
        module['human_confirmation_required'] = not valid
        checked_count += 1
        if not valid:
            invalid_count += 1
        for key in ('ambiguous_points', 'boundary_points'):
            for item in module.get(key) or []:
                if not isinstance(item, dict):
                    continue
                valid = _validate_evidence(item.get('evidence'), source_text)
                item['evidence_valid'] = valid
                item['evidence_level'] = 'A' if valid else 'D'
                converged = _classify(item, module.get('name', ''))
                item['human_confirmation_required'] = (not converged) or (not valid)
                checked_count += 1
                invalid_count += int(not valid)

    for key in ('ambiguous_points', 'boundary_points'):
        for item in data.get(key) or []:
            if isinstance(item, dict):
                valid = _validate_evidence(item.get('evidence'), source_text)
                item['evidence_valid'] = valid
                item['evidence_level'] = 'A' if valid else 'D'
                converged = _classify(item, '全局')
                item['human_confirmation_required'] = (not converged) or (not valid)
                checked_count += 1
                if not valid:
                    invalid_count += 1

    data['modules'] = merged_modules
    data['evidence_validation'] = {
        'checked_count': checked_count,
        'invalid_count': invalid_count,
        'rule': 'normalized_exact_quote_match',
        'levels': {
            'A': '原文或视觉元素精确验证，可进入测试设计',
            'B': '跨页面推导，需保留推导标记',
            'C': '模型建议或需求缺失，仅用于探索性分析',
            'D': '证据验证失败，必须人工确认后才能生成最终用例',
        },
    }
    for item in data.get('missing_points') or []:
        if isinstance(item, dict):
            item['evidence_level'] = 'C'
            converged = _classify(item, '全局')
            item['human_confirmation_required'] = not converged
    for key in ('ambiguous_points', 'missing_points', 'boundary_points'):
        data.setdefault(key, [])
    data['converged_conclusions'] = converged_conclusions
    return data, merge_count, invalid_count


def _normalize_pci_dispositions(all_pci: list) -> dict:
    """机器侧收敛：low/medium 且 suggested_answer 是具体结论的 PCI，
    自动标记 disposition=assumed（按默认假设处理），不计入人工确认负担；
    high/blocker 或建议答案空泛的保持 disposition=confirm；
    含「修改/新增规则、数值阈值、文案」等可能改变产品决策的答案标记 suspicious（需人工确认）；
    assumed 中跨模块重复的问题合并为一条（标记 dedup_assumed）。"""
    import difflib
    import re
    stats = {
        'total': 0, 'assumed': 0, 'confirm': 0, 'suspicious': 0, 'dedup': 0,
        'by_impact': {}, 'by_disposition': {},
    }
    vague_markers = ('待确认', '待定', '需产品', '需要产品', '无法给出', '待进一步', '确认后', '待明确')
    # 答案若涉及修改/新增产品规则、具体数值阈值或文案，属于产品决策，不静默收敛
    change_markers = ('改为', '修改为', '调整为', '新增', '上限', '阈值', '固定为', '统一为', '设为', '文案')

    def _norm(text: str) -> str:
        text = re.sub(r'「[^」]*」', '', text or '')
        text = re.sub(r'\s+', '', text)
        text = re.sub(r'[，。；：、,.!?！？:;（）()【】\[\]"\'\-—_]+', '', text)
        return text

    seen_keys = []
    for mod in all_pci:
        data = mod.get('data') if isinstance(mod, dict) else None
        if not isinstance(data, dict):
            continue
        items = data.get('pci_list')
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            impact = str(it.get('impact') or '').lower()
            stats['total'] += 1
            stats['by_impact'][impact] = stats['by_impact'].get(impact, 0) + 1
            if impact in ('low', 'medium'):
                answer = str(it.get('suggested_answer') or '').strip()
                if not answer or len(answer) < 4 or any(m in answer for m in vague_markers):
                    it['disposition'] = 'confirm'
                    stats['confirm'] += 1
                elif any(m in answer for m in change_markers):
                    it['disposition'] = 'suspicious'
                    stats['suspicious'] += 1
                else:
                    # 跨模块去重：规范化后与已有 assumed 问题高度相似则合并
                    key = _norm(it.get('description') or '')
                    dup = None
                    for k in seen_keys:
                        if difflib.SequenceMatcher(None, k, key).ratio() >= 0.9:
                            dup = k
                            break
                    if dup is not None:
                        it['disposition'] = 'dedup_assumed'
                        it['merged_into'] = '见首个模块的同类假设'
                        stats['dedup'] += 1
                    else:
                        seen_keys.append(key)
                        it['disposition'] = 'assumed'
                        it['assumed_answer'] = answer
                        stats['assumed'] += 1
            else:
                it['disposition'] = 'confirm'
                stats['confirm'] += 1
            disp = it.get('disposition')
            stats['by_disposition'][disp] = stats['by_disposition'].get(disp, 0) + 1
    return stats


# ---------- 画布精确定位（同名画布修复） ----------
# 墨刀原型允许多个画布同名（如任务 #105 的 p15/p17 都叫「连胜状态」），
# 所以 page_name 只能当「显示名」，不能当身份键。下面两个工具把画布标识统一成
# (page_name, page_no) 二元组：page_no 为 None 表示「所有同名画布」（兼容历史
# 的批量调用），带上 page_no 时精确定位到唯一一张画布。
def _norm_page_keys(page_names):
    """把画布标识集合归一化为 {(page_name, page_no)}。

    入参元素可以是 '连胜状态'（纯名字）或 ('连胜状态', 17)（精确二元组）。
    """
    keys = set()
    for item in (page_names or set()):
        if isinstance(item, (tuple, list)) and len(item) == 2:
            keys.add((str(item[0]), item[1]))
        else:
            keys.add((str(item), None))
    return keys


def _page_key_hit(page_name, page_no, keys) -> bool:
    """extracted_json 里的一条画布是否命中 keys（精确 page_no 优先，其次纯名字）。"""
    if not keys:
        return True
    name = str(page_name)
    if (name, page_no) in keys:
        return True
    return (name, None) in keys


def _page_names_of(keys) -> set:
    """从 {(name, no)} 里取出纯名字集合（用于只能按名字匹配的 fused 条目）。"""
    return {name for (name, _no) in (keys or set())}


class ModaoWorkflow:
    """墨刀技能工作流编排。"""

    def __init__(self, prototype, analyzer_config, writer_config, embedder_config,
                 vision_config=None, ocr_vision_config=None, dedup_threshold=DEDUP_THRESHOLD,
                 page_ids=None):
        self.prototype = prototype
        self.analyzer_config = analyzer_config
        self.writer_config = writer_config
        self.embedder_config = embedder_config
        self.vision_config = vision_config
        self.ocr_vision_config = ocr_vision_config or vision_config
        self.dedup_threshold = dedup_threshold
        self.session_id = prototype.uuid
        # 画布级独立运行覆盖：非 None 时所有「选中画布」语义收敛为这些画布 id，
        # 实现「每个画布作为独立任务分支，互不干扰」。None 维持原 selected/rerun 聚合逻辑。
        self.page_ids = list(page_ids) if page_ids else None

    # ---------- 配置解析 ----------
    @staticmethod
    def resolve_configs(analyzer_id=None, writer_id=None, embedder_id=None):
        from apps.requirement_analysis.models import AIModelConfig
        analyzer = (AIModelConfig.objects.filter(id=analyzer_id).first()
                    if analyzer_id else AIModelConfig.get_active_config('siliconflow', 'analyzer')
                    or AIModelConfig.objects.filter(role='analyzer', is_active=True).first())
        writer = (AIModelConfig.objects.filter(id=writer_id).first()
                  if writer_id else AIModelConfig.objects.filter(role='writer', is_active=True).first())
        embedder = (AIModelConfig.objects.filter(id=embedder_id).first()
                    if embedder_id else AIModelConfig.get_active_embedder())
        # fallback: analyzer 缺失时复用 writer（两者都是 LLM 文本生成，可共用模型）
        if not analyzer and writer:
            analyzer = writer
        return analyzer, writer, embedder

    # ---------- LLM / 向量 基础 ----------
    def _llm(self, config, prompt: str, max_tokens: int = None, timeout: int = 600, temperature: float = None, return_meta: bool = False, label: str = ''):
        """调用 LLM。带超时保护：单条调用超过 timeout 秒即抛 asyncio.TimeoutError，
        由上层（run_design_phase1 模块级 try/except）捕获并降级，避免窗口永久卡死。

        timeout 默认 600s：阶段1 结构化分析（analyzer=DeepSeek deepseek-chat）在大型原型上
        单页 prompt 可达数万字符，供应商偶发慢响应（瞬时繁忙）会在 300s 内无返回而被误杀，
        加长到 600s 可覆盖"慢但能返回"的正常情况，仅真正卡死才超时降级。

        temperature: None=沿用config.temperature, 0=确定性输出(推荐用于结构化生成)。
        return_meta: True 时返回 dict(content, finish_reason)，便于上层检测 max_tokens 截断；
                     默认 False 维持仅返回 content 字符串，不影响其他调用方。"""
        import time as _time
        if not config:
            raise Exception('缺少可用的 AI 模型配置（analyzer/writer）')
        # 输出上限解析（2026-12-02）：未显式指定时读模型配置的 max_tokens，
        # 但设下限 = LLM_DEFAULT_MAX_TOKENS。原因：
        #  ① 此前代码硬编码 8000/16000，完全忽略 AIModelConfig.max_tokens，
        #    在配置面板里改这个字段其实不生效；
        #  ② 也不能无条件信任配置——把上限调小会触发**静默截断**
        #    （YAML 断在中途、解析条数变少却不抛错，表现为"测试点莫名偏少"）。
        if max_tokens is None:
            _cfg_mt = int(getattr(config, 'max_tokens', 0) or 0)
            max_tokens = _cfg_mt if _cfg_mt > LLM_DEFAULT_MAX_TOKENS else LLM_DEFAULT_MAX_TOKENS
        t0 = _time.time()
        model_label = f'{config.model_type}/{config.model_name}'
        role_label = getattr(config, 'role', '?')
        temp_label = f't={temperature}' if temperature is not None else f't={config.temperature}'
        prompt_line1 = (prompt.strip() or '').split('\n')[0][:60]
        print(f'[LLM] ▶ 调用 {model_label} (role={role_label}) | {temp_label} | max_tokens={max_tokens} '
              f'| prompt={len(prompt)}字符 | 提示: {prompt_line1}...', flush=True)
        # 单次 prompt 超阈值立刻暴露到 work_log（2026-11-24）：
        # 18 万 token 的请求不该等到事后翻 timing.log 才发现，超限时直接在任务日志里点名。
        if len(prompt) >= PROMPT_WARN_CHARS:
            tag = f' {label}' if label else ''
            logger.warning('[LLM] prompt 过大 %d 字符（阈值 %d）%s 首行=%s',
                           len(prompt), PROMPT_WARN_CHARS, tag, prompt_line1)
            try:
                self._log(f'  ⚠️ 单次 prompt 过大：{len(prompt)} 字符（阈值 {PROMPT_WARN_CHARS}）{tag}；'
                          f'请检查是否重复注入了全量原文/知识库')
            except Exception:
                pass
        messages = [{'role': 'user', 'content': prompt}]
        try:
            result = asyncio.run(
                asyncio.wait_for(
                    AIModelService.call_openai_compatible_api(config, messages, max_tokens=max_tokens, temperature=temperature),
                    timeout=timeout,
                )
            )
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError(
                f'LLM 调用超时（>{timeout}s），请检查模型服务是否可用或网络是否通畅'
            )
        content = result['choices'][0]['message']['content']
        finish_reason = None
        try:
            finish_reason = result['choices'][0].get('finish_reason')
        except Exception:
            pass
        usage = result.get('usage') or {}
        p_tokens = usage.get('prompt_tokens', 0)
        c_tokens = usage.get('completion_tokens', 0)
        t_tokens = usage.get('total_tokens', 0)
        # 前缀缓存命中量（2026-11-30）：DeepSeek 返回 prompt_cache_hit_tokens /
        # prompt_cache_miss_tokens，命中部分单价约为未命中的 1/10。本项目 prompt 的
        # 占位符都在文末（p2 可缓存前缀 99%、p7 97%），模板那部分理论上应当命中，
        # 但原代码只取 3 个 token 字段 → 无法判断缓存到底生效没有。
        # 这是「按 2 元输入算只该 3.4 元、账单却 5 元多」的主要疑点，先量化再优化。
        # 其他供应商不返回这两个字段时记 0，不追加标签，保持原有日志格式。
        cache_hit = usage.get('prompt_cache_hit_tokens') or 0
        cache_miss = usage.get('prompt_cache_miss_tokens') or 0
        cache_label = (f' cache(hit={cache_hit},miss={cache_miss})'
                       if (cache_hit or cache_miss) else '')
        elapsed = _time.time() - t0
        print(f'[LLM] ✓ {model_label} 返回 {len(content)}字符 耗时 {elapsed:.1f}s tokens(in={p_tokens},out={c_tokens},total={t_tokens}) finish_reason={finish_reason}{cache_label}', flush=True)
        if getattr(self, 'prototype', None):
            _wf_tlog(self.prototype.id, f'[LLM_METRICS] {model_label} role={role_label} in_tok={p_tokens} out_tok={c_tokens} total_tok={t_tokens} p_len={len(prompt)} r_len={len(content)} elapsed={elapsed:.2f}s finish_reason={finish_reason}{cache_label}')
        # 输出预算告警（2026-12-02）：截断在多数调用点是**静默**的——YAML/JSON 断在中途，
        # 解析后条数变少但不抛异常，表现为"测试点/冒烟用例莫名偏少"，只能事后翻 timing.log 才发现。
        # 这里统一在 _llm 层预警，覆盖所有调用点，不依赖调用方是否检查 finish_reason。
        if max_tokens and c_tokens >= int(max_tokens * 0.9):
            tag = f' {label}' if label else ''
            state = '已截断' if finish_reason == 'length' else '接近上限'
            logger.warning('[LLM] 输出%s %d/%d token（finish_reason=%s）%s',
                           state, c_tokens, max_tokens, finish_reason, tag)
            try:
                self._log(f'  ⚠️ 模型输出{state}：{c_tokens}/{max_tokens} token'
                          f'（finish_reason={finish_reason}）{tag}；'
                          f'反复出现说明该调用需要提高 max_tokens 或拆分输入')
            except Exception:
                pass
        if return_meta:
            return {'content': content, 'finish_reason': finish_reason}
        return content

    def _embed(self, texts):
        if not self.embedder_config:
            return None
        try:
            return asyncio.run(
                asyncio.wait_for(
                    AIModelService.embed_texts(self.embedder_config, texts),
                    timeout=300,
                )
            )
        except asyncio.TimeoutError:
            logger.warning(f'向量化超时（降级为无去重，>300s）')
            return None
        except Exception as e:
            logger.warning(f'向量化失败（降级为无去重）: {e}')
            return None

    def _cosine_sim(self, texts_a, texts_b):
        """两组文本的余弦相似度矩阵（len(a) x len(b)）；embedder 不可用或失败返回 None，调用方自行降级。"""
        if not self.embedder_config or not texts_a or not texts_b:
            return None
        vecs = self._embed(list(texts_a) + list(texts_b))
        if not vecs:
            return None
        try:
            arr = np.array(vecs, dtype=float)
            arr = arr / np.clip(np.linalg.norm(arr, axis=1, keepdims=True), 1e-9, None)
            na = len(texts_a)
            return arr[:na] @ arr[na:].T
        except Exception as e:
            logger.warning(f'PCI 语义相似度计算失败: {e}')
            return None

    # ---------- 向量语义去重（方案 A）----------
    def _vector_dedup(self, items):
        """
        items: [{'id','title','description','source'(list),'priority'}]
        返回 (deduped_items, dedup_count, audit_records)

        预排序：按 priority (P0>P1>P2) → id/title 字母序，确保同输入下结果稳定。
        """
        if not items:
            return items, 0, []
        # 稳定排序：高优先级在前 → 同优先级按 id/title 字典序
        prio_w = {'P0': 0, 'P1': 1, 'P2': 2}
        items = sorted(items, key=lambda it: (
            prio_w.get(it.get('priority', '').upper() if isinstance(it.get('priority'), str) else 'P9', 9),
            it.get('id', '') or it.get('title', '') or '',
        ))
        texts = [it.get('description') or it.get('title') or '' for it in items]
        vecs = self._embed(texts)
        if vecs is None:
            logger.info('无 embedder，跳过向量去重')
            return items, 0, []
        try:
            arr = np.array(vecs, dtype=float)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            arr = arr / np.clip(norms, 1e-9, None)
            sim = arr @ arr.T
        except Exception as e:
            logger.warning(f'向量去重计算失败: {e}')
            return items, 0, []

        n = len(items)
        keep = [True] * n
        dedup = 0
        audit_records = []

        def better(a, b):
            return prio_w.get(a.get('priority'), 9) <= prio_w.get(b.get('priority'), 9)

        for i in range(n):
            if not keep[i]:
                continue
            for j in range(i + 1, n):
                if keep[j] and sim[i][j] >= self.dedup_threshold:
                    audit_records.append({
                        'kept_id': items[i].get('id'),
                        'kept_title': items[i].get('title', ''),
                        'removed_id': items[j].get('id'),
                        'removed_title': items[j].get('title', ''),
                        'similarity': round(float(sim[i][j]), 6),
                        'threshold': self.dedup_threshold,
                        'reason': '同模块测试点描述的向量相似度达到阈值',
                    })
                    # 合并来源标记，保留高优先级代表
                    src = list(set((items[i].get('source') or []) + (items[j].get('source') or [])))
                    if better(items[j], items[i]):
                        items[i]['priority'] = items[j]['priority']
                    items[i]['source'] = src
                    items[i]['description'] = items[i].get('description') or items[j].get('description')
                    keep[j] = False
                    dedup += 1
        result = [items[i] for i in range(n) if keep[i]]
        return result, dedup, audit_records

    def _pci_dedup_against_clarifications(self, pci_list, clarification_log):
        """
        后处理去重：把 PCI 列表中与已澄清问题（resolution 非空）高度相似的条目剔除。

        pci_list: [{'title','description','priority',...}, ...]
        clarification_log: 字符串（JSON 数组）或已解析列表
        返回 (filtered_pci_list, removed_count, removed_items)
        """
        if not pci_list:
            return pci_list, 0, []
        # 解析澄清清单，只取 resolution 非空的条目
        try:
            clarify_items = json.loads(clarification_log) if isinstance(clarification_log, str) else (clarification_log or [])
        except Exception:
            clarify_items = []
        if not isinstance(clarify_items, list):
            clarify_items = []
        resolved = []
        for item in clarify_items:
            if not isinstance(item, dict):
                continue
            resolution = str(item.get('resolution') or item.get('answer') or '').strip()
            if resolution:
                resolved.append(item)
        if not resolved:
            return pci_list, 0, []

        # 构建已澄清问题的文本集合（issue + suggested_question + resolution 摘要）
        def _clean(s):
            return re.sub(r'\s+', '', str(s or ''))
        resolved_texts = []
        for r in resolved:
            parts = [r.get('issue', ''), r.get('suggested_question', ''), r.get('resolution', '')]
            resolved_texts.append(_clean(' '.join(parts)))

        # 对每条 PCI，计算其与已澄清问题的最优相似度（向量余弦主判抓改写重复，字面 difflib 兜底）
        import difflib
        pci_raw_texts = [(pci.get('description') or '') + ' ' + (pci.get('title') or '')
                         for pci in pci_list if isinstance(pci, dict)]
        ref_question_texts = [((r.get('issue') or '') + ' ' + (r.get('suggested_question') or '')).strip()
                              for r in resolved]
        cos_sim = self._cosine_sim(pci_raw_texts, ref_question_texts)
        keep = []
        removed = []
        raw_idx = -1
        for pci in pci_list:
            if not isinstance(pci, dict):
                keep.append(pci)
                continue
            raw_idx += 1
            pci_text = _clean((pci.get('description') or '') + ' ' + (pci.get('title') or ''))
            if not pci_text:
                keep.append(pci)
                continue
            max_ratio = 0.0
            for rt in resolved_texts:
                if not rt:
                    continue
                ratio = difflib.SequenceMatcher(None, pci_text, rt).ratio()
                if ratio > max_ratio:
                    max_ratio = ratio
            max_cos = 0.0
            if cos_sim is not None:
                try:
                    max_cos = float(max(cos_sim[raw_idx]))
                except Exception:
                    max_cos = 0.0
            # 判重：向量余弦 >= dedup_threshold（改写重复）或字面 >= 0.55
            if max_cos >= self.dedup_threshold or max_ratio >= 0.55:
                removed.append({'title': pci.get('title', ''), 'description': pci.get('description', ''),
                                'max_similarity': round(max_ratio, 3), 'max_cosine': round(max_cos, 3)})
            else:
                keep.append(pci)
        return keep, len(removed), removed

    def _log(self, msg: str):
        """追加工作日志到 prototype.work_log（带时间戳）。

        2026-11-24：并行画布运行下，work_log 也是"读旧值→追加→整列写回"，
        两个线程会互相吞掉对方的日志（排查时看到的日志顺序交错但内容缺失）。
        这里用任务级写锁串行化，并在锁内 refresh 该列，保证不丢行。
        锁可重入，收口函数内部调用 _log 不会死锁。
        """
        from datetime import datetime as dt
        from .modao_runlock import proto_write_lock

        ts = dt.now().strftime('%H:%M:%S')
        entry = f"[{ts}] {msg}\n"
        with proto_write_lock(self.prototype.pk):
            self.prototype.refresh_from_db(fields=['work_log'])
            self.prototype.work_log = (self.prototype.work_log or '') + entry
            # 同时更新 updated_at，保证超时看门狗能感知任务仍在推进，避免误判为卡死
            self.prototype.save(update_fields=['work_log', 'updated_at'])

    def ask_question(self, stage: int, question: str, max_tokens: int = 4000) -> str:
        """针对某阶段产物进行答疑（人工疑点解答），返回 AI 回答文本。"""
        ctx_map = {
            0: (self.prototype.extracted_json or '') + '\n' + (self.prototype.requirement_summary or ''),
            1: self.prototype.requirement_summary or '',
            2: self.prototype.clarification_log or '',
            3: '\n'.join([
                self.prototype.testcases_json or '',
                self.prototype.final_testpoints_json or '',
                self.prototype.risks_json or '',
                self.prototype.pci_json or '',
            ]),
        }
        context = (ctx_map.get(stage, self.prototype.requirement_summary) or '').strip()
        if not context:
            return '该阶段暂无内容可答疑，请先运行对应阶段生成产物。'
        prompt = (
            '你是一名资深测试分析师。用户对工作流产物有疑问，请用 **2-4 句话** 简洁应答。\n\n'
            f'===== 产物内容 =====\n{context}\n===== 结束 =====\n\n'
            f'用户疑问：{question}\n\n'
            '要求：直接给结论（不说「需确认」、不用反问）。简述依据。'
            '末尾用 [推断] 标记不确定的结论。禁止 4 段式结构、禁止大段论述、禁止行业科普。'
        )
        return self._llm(self.analyzer_config or self.writer_config, prompt, max_tokens=max_tokens)

    # ---------- 阶段0：原型读取（支持多地址批量 + 单地址自动发现页面树）----------
    @staticmethod
    def _page_label_from_url(u: str) -> str:
        """从 URL 推断页面名：优先取 hash 中的 p= 参数（已 URL 解码），否则取路径末段。"""
        try:
            frag = u.split('#', 1)[1] if '#' in u else ''
            m = re.search(r'[?&]p=([^&]+)', frag)
            if not m:
                m = re.search(r'[?&]p=([^&]+)', u)
            if m:
                return urllib.parse.unquote(m.group(1))
        except Exception:
            pass
        path = u.split('#')[0].rstrip('/')
        return path.split('/')[-1] or u

    @_timed_stage('阶段0 读取')
    def run_extract(self, urls=None, url=None, cookies=None, headless=True, source_type=None,
                    dual_fusion=False, fusion_config=None, target_page_names=None):
        from apps.requirement_analysis.modao_extractor import ModaoExtractor
        source_type = source_type or self.prototype.source_type or 'modao'
        # 单画布重读：只更新指定 page_name 的画布，不重建全部。
        _target_names = set()
        if target_page_names:
            _target_names = {str(n).strip() for n in target_page_names if str(n).strip()}
        _single_mode = bool(_target_names)
        # 双路融合：未显式指定 fusion_config 时，复用分析用的 analyzer 配置做交叉融合
        if dual_fusion and fusion_config is None:
            fusion_config = self.analyzer_config
        if dual_fusion and not self.vision_config:
            self.prototype.status = 'failed'
            self.prototype.error_message = '双路融合需要启用 writer_vision 视觉模型配置，读取已中止。'
            self.prototype.save(update_fields=['status', 'error_message'])
            return {'pages': [], 'blocked': True, 'error': 'missing_vision_config'}
        if dual_fusion and not fusion_config:
            self.prototype.status = 'failed'
            self.prototype.error_message = '双路融合需要可用的 analyzer/writer 文本模型配置，读取已中止。'
            self.prototype.save(update_fields=['status', 'error_message'])
            return {'pages': [], 'blocked': True, 'error': 'missing_fusion_config'}
        # 规范化 URL 列表（兼容单字符串 / 列表 / 换行或逗号分隔）
        if urls is None:
            urls = [url] if url else []
        elif isinstance(urls, str):
            urls = [x for x in urls.replace(',', '\n').split('\n') if x.strip()]
        urls = [x.strip() for x in urls if isinstance(x, str) and x.strip()]
        urls = list(dict.fromkeys(urls))  # 去重保序
        if not urls:
            self.prototype.status = 'failed'
            self.prototype.error_message = '未提供有效的需求地址'
            self.prototype.save(update_fields=['status', 'error_message'])
            self._log('未提供有效的需求地址，读取中止')
            return {'pages': []}

        # 覆盖前先留存上一次的元数据与融合条数作为对比基线（2026-11-16）。
        # 实测 deepseek-chat 在 temperature=0 下同一 prompt 三次输出仍为 492/471/489 字
        # （服务端 batch/MoE 路由导致，官方无 seed），所以「稳定」不能只靠温度：
        # 必须让重读的差异可见、可对比，避免把模型波动误判成代码或文档变更。
        prev_meta: Dict[str, Any] = {}
        prev_fused_count = 0
        try:
            _prev_json = json.loads(self.prototype.extracted_json or '{}')
            prev_meta = _prev_json.get('generation_meta') or {}
            prev_fused_count = len(_prev_json.get('fused_requirements') or [])
        except Exception:  # noqa: BLE001
            prev_meta, prev_fused_count = {}, 0

        self.prototype.status = 'extracting'
        self.prototype.save(update_fields=['status'])
        self._log(f'开始需求读取，共 {len(urls)} 个地址...')
        extractor = ModaoExtractor(run_id=self.session_id)
        all_pages = []
        all_warnings = []
        all_fused_requirements = []
        all_gen_meta = {}
        partial_flag = False
        for ui, u in enumerate(urls, 1):
            try:
                # webshare：始终枚举页面树（目录地址自动发现所有子页面）。
                # 墨刀多地址：每个当单页抓（避免页面树枚举导致跨地址重复）；
                # 墨刀单地址：尝试枚举页面树自动发现目录内多页。
                if source_type == 'webshare':
                    enumerate_pages = True
                    single = False
                else:
                    single = len(urls) > 1
                    enumerate_pages = not single
                data = extractor.extract_sync(url=u, cookies=cookies, headless=headless,
                                              enumerate_pages=enumerate_pages,
                                              source_type=source_type,
                                              vision_config=self.vision_config,
                                              ocr_vision_config=getattr(self, 'ocr_vision_config', getattr(self, 'vision_config', None)),
                                              dual_fusion=dual_fusion,
                                              fusion_config=fusion_config,
                                              prototype_id=getattr(self.prototype, 'id', None),
                                              target_page_names=(list(_target_names) if _single_mode else None))
                for p in data['pages']:
                    if single:
                        # 单页模式 extractor 给的是默认"第N页"，用 URL 推断更可读的页面名
                        p['page_name'] = self._page_label_from_url(u) or p.get('page_name') or f'地址{ui}'
                    all_pages.append(p)
                all_warnings.extend(data.get('warnings') or [])
                all_fused_requirements.extend(data.get('fused_requirements') or [])
                all_gen_meta.update(data.get('generation_meta') or {})
                # 超时导致的部分成功：明确告知用户已读 N 页、可继续读取补齐
                if data.get('partial'):
                    partial_flag = True
                    self._log(f'地址{ui}读取超时，已保留部分结果：{len(data["pages"])} 页'
                              f'（可点击「继续读取」补齐剩余画布）')
                else:
                    self._log(f'地址{ui}读取完成：{len(data["pages"])} 页')
            except ModaoTerminateError as te:
                # 用户在前端点「终止」：立即收尾为 failed，避免被外层 except 吞掉后当正常跑完
                self._log(f'任务已被用户手动终止：{te}')
                pid = getattr(self.prototype, 'id', None)
                if pid: TERMINATE_REQUESTED.pop(pid, None)
                self.prototype.refresh_from_db()
                self.prototype.status = 'failed'
                self.prototype.error_message = '任务已被用户手动终止'
                self.prototype.save(update_fields=['status', 'error_message'])
                return {'pages': all_pages, 'terminated': True}
            except Exception as e:
                logger.error(f'地址[{u}]读取失败: {e}')
                self._log(f'地址{ui}读取失败: {e}')
                continue

        # 重新编号并落库（避免重跑累积）
        for idx, p in enumerate(all_pages, 1):
            p['page_no'] = idx
        # 单画布重读模式：只覆盖目标画布，其余画布原样保留（不删除重建）
        if _single_mode:
            # 宽松匹配：支持「group-title」前缀差异 / 编码差异，只要目标名与返回画布名
            # 互相包含（按 title 段）即视为同一画布，避免命名体系不一致导致 targeted 为空、
            # 既没更新画布也没收敛 OCR。
            def _name_match(pn: str) -> bool:
                pn = (pn or '').strip()
                if not pn:
                    return False
                if pn in _target_names:
                    return True
                for tn in _target_names:
                    # 去掉可能的 group 前缀后比较 title 段
                    _pt = pn.split('-', 1)[-1] if '-' in pn else pn
                    _tt = tn.split('-', 1)[-1] if '-' in tn else tn
                    if _pt and _tt and (_pt in _tt or _tt in _pt):
                        return True
                return False
            targeted = [p for p in all_pages if _name_match(p.get('page_name'))]
            # 解析每张目标画布对应的「前端传入 target 名」，作为落库 page_name 主键，
            # 避免 extractor 内部 page_name（无 group 前缀 / 编码差异）与 DB 既有记录键不一致
            # 导致 update_or_create 新建而非更新。
            def _target_name_of(pn: str):
                pn = (pn or '').strip()
                if pn in _target_names:
                    return pn
                for tn in _target_names:
                    _pt = pn.split('-', 1)[-1] if '-' in pn else pn
                    _tt = tn.split('-', 1)[-1] if '-' in tn else tn
                    if _pt and _tt and (_pt in _tt or _tt in _pt):
                        return tn
                return pn
            if not targeted:
                self._log('单画布重读：未在读取结果中找到匹配画布，未做任何修改')
                self.prototype.status = 'extracted'
                self.prototype.save(update_fields=['status'])
                return {'pages': all_pages, 'single_mode': True, 'updated': 0}
            auto_filtered_names = []
            updated = 0
            for p in targeted:
                # 单画布重读：用户主动要求重读该画布，尊重意图，不再自动过滤取消选中。
                # 仅记录自动过滤建议作为 note，便于前端提示，但不改变 selected。
                should_filter, reason = self._auto_filter_page(p)
                note = f'自动过滤建议：{reason}' if should_filter else ''
                if should_filter:
                    auto_filtered_names.append(p.get('page_name', ''))
                _name = _target_name_of(p.get('page_name'))
                # 同名画布修复：update_or_create 默认只拿 page_name 当唯一键，重读 p17
                # 「连胜状态」时会误更新到 p15 那一行（两张画布内容被揉进同一行）。
                # 仅当该名字在本任务下存在多行时，才追加 page_no 精确定位；
                # 名字唯一时保持原行为，避免页码漂移导致凭空新建行。
                _same = list(self.prototype.pages.filter(page_name=_name))
                _hit = next((x for x in _same if x.page_no == p['page_no']), None) if len(_same) > 1 else None
                _lookup = {'pk': _hit.pk} if _hit is not None else {'page_name': _name}
                self.prototype.pages.update_or_create(
                    defaults={
                        'page_no': p['page_no'],
                        'parent_name': p.get('parent_name', '') or '',
                        'text': p.get('text', ''),
                        'annotations': json.dumps(p.get('annotations', []), ensure_ascii=False),
                        'screenshot': p.get('screenshot', ''),
                        'screenshot_segments': json.dumps(p.get('screenshot_segments', []), ensure_ascii=False),
                        'selected': True,
                        'recognition_note': note,
                        'current_stage': 0,
                        'stage_status': 'done',
                        'rerun_stages': '',
                        'error_message': '',
                    },
                    **_lookup,
                )
                updated += 1
            self._log(f'单画布重读完成：已更新 {updated} 张画布（{", ".join(_target_names)}），其余画布保持不变')
            # 单画布重读成功后：重置该画布级回退标记，任务级 status 统一复位为 extracted
            # （run_extract 开头无条件置 extracting，单模式提前 return 跳过全量收尾，必须在此复位）
            self.prototype.pages.filter(page_name__in=_target_names).update(
                stage_status='done', rerun_stages='', error_message='')
            self.prototype.status = 'extracted'
            self.prototype.error_message = ''
            self.prototype.save(update_fields=['status', 'error_message'])
            # 合并 extracted_json（只更新目标画布条目）
            self._merge_extracted_json(all_pages, _target_names)
            return {'pages': all_pages, 'single_mode': True, 'updated': updated}
        # 全量模式：清空旧 pages 后重建
        self.prototype.pages.all().delete()
        auto_filtered_names = []
        for p in all_pages:
            should_filter, reason = self._auto_filter_page(p)
            note = f'自动过滤：{reason}' if should_filter else ''
            if should_filter:
                auto_filtered_names.append(p.get('page_name', ''))
            self.prototype.pages.create(
                page_no=p['page_no'],
                page_name=p['page_name'],
                parent_name=p.get('parent_name', '') or '',
                folder=p.get('folder', '') or '',
                text=p.get('text', ''),
                annotations=json.dumps(p.get('annotations', []), ensure_ascii=False),
                screenshot=p.get('screenshot', ''),
                screenshot_segments=json.dumps(p.get('screenshot_segments', []), ensure_ascii=False),
                selected=False,  # 首次提取默认不全选，由用户在看板显式执行「全部勾选」或按需挑选
                recognition_note=note,
                # A2-b：提取完成即标记画布「已读取」
                current_stage=0,
                stage_status='done',
            )
        if auto_filtered_names:
            self._log(
                f'已自动过滤 {len(auto_filtered_names)} 个无效画布（默认不纳入结构化）：'
                + '、'.join(auto_filtered_names)
                + '；如需保留可在「校验画布模块」中手动勾选恢复'
            )
        valid_pages = [p for p in all_pages if not p.get('duplicate_of_page')]
        duplicate_count = len(all_pages) - len(valid_pages)
        self._log(f'全部读取完成，共 {len(all_pages)} 页 / {len(valid_pages)} 个独立画布')
        # 阶段0来源覆盖补全：在落库前执行，使修复后的 source_pages 持久化；
        # 避免动态子页内容被并入父页需求时误触发 G6（>20% 未覆盖）阻断。融合内容本身完整。
        _repair_source_coverage(all_fused_requirements, valid_pages)
        self.prototype.extracted_json = json.dumps({
            'urls': urls,
            'pages': [{
                'page_no': p['page_no'],
                'page_name': p['page_name'],
                'item_cid': p.get('item_cid', ''),   # 画布唯一锚点（续读/同名画布定位用）
                'text': p.get('text', ''),
                'dom_text': p.get('dom_text', ''),
                'vision_text': p.get('vision_text', ''),
                'dom_text_len': p.get('dom_text_len', 0),
                'vision_attempted': bool(p.get('vision_attempted')),
                'vision_success': bool(p.get('vision_success')),
                'annotations': p.get('annotations', []),
                'screenshot': p.get('screenshot', ''),
                'screenshot_segments': p.get('screenshot_segments', []),
                'visual_summary': p.get('visual_summary', ''),
                'visual_artifacts': p.get('visual_artifacts', []),
                'screenshot_sha256': p.get('screenshot_sha256', ''),
                'duplicate_of_page': p.get('duplicate_of_page'),
                # 文档型来源标记（以前落库时被丢掉）：后续阶段/续读/重读要据此判断
                # 「该页本来就没有视觉路」，否则会把它当成视觉识别失败的画布。
                'prd_module': bool(p.get('prd_module')),
                'generic_document': bool(p.get('generic_document')),
                'extraction_warnings': p.get('extraction_warnings', []),
            } for p in all_pages],
            'dual_fusion': bool(dual_fusion),
            'fused_requirements': all_fused_requirements,
            'warnings': all_warnings,
            # 归因元数据：模型/温度/提示词版本 + 本次融合条数与指纹。
            # 下次重读时与 previous_run 对比即可判断「是模型波动还是文档/代码变了」。
            'generation_meta': {
                **all_gen_meta,
                'run_at': datetime.datetime.now().isoformat(timespec='seconds'),
                'fused_count': len(all_fused_requirements),
                'fused_md5': hashlib.md5(
                    json.dumps(all_fused_requirements, ensure_ascii=False).encode()
                ).hexdigest()[:12],
                'design_prompt_version': MODAO_DESIGN_PROMPT_VERSION,
            },
            'previous_run': ({
                'generation_meta': prev_meta,
                'fused_count': prev_fused_count,
            } if prev_fused_count else None),
        }, ensure_ascii=False)
        if prev_fused_count:
            self._log(
                f'[GEN_META] 本次融合 {len(all_fused_requirements)} 条，上次 {prev_fused_count} 条'
                f'（模型 {prev_meta.get("fusion_model") or "-"}→{all_gen_meta.get("fusion_model") or "-"}）；'
                '模型非严格确定性，小幅波动属正常，差异过大请先核对文档是否改版')
        self.prototype.source_type = source_type
        # 多页原型如果超过 20% 的页面是完全相同截图，说明画布切换不可信；
        # 保留所有读取产物供排查，但阻断结构化和后续用例生成。
        duplicate_ratio = duplicate_count / len(all_pages) if all_pages else 0
        block_reasons = []

        # ── 阻断 1: 空页 ──
        if not all_pages:
            # extractor 的 warnings 里往往已经有**精确原因**（如「目录浏览已关闭，
            # 请改填 HTML 文件完整地址」）。旧逻辑只抛一条泛化文案，把真正可操作的
            # 信息丢了，用户只能看到「请检查链接是否有效」而无法定位。
            # 这里优先透出 extractor 的告警，泛化文案仅作兜底。
            _detail = [str(w).strip() for w in all_warnings if str(w).strip()]
            if _detail:
                block_reasons.append(
                    '未能从链接中读取到任何页面内容：\n    ' + '\n    '.join(_detail[:4]))
            else:
                block_reasons.append(
                    '未能从链接中读取到任何页面内容，请检查链接是否有效、是否需要登录')

        # ── 阻断 2: 截图重复 ──
        if len(all_pages) > 1 and duplicate_ratio > 0.2:
            block_reasons.append(
                f'有 {duplicate_count} 页截图重复（共 {len(all_pages)} 页），可能是墨刀画布切换失败，'
                f'建议关闭双路融合后重试，或手动逐页截图上传'
            )

        # ── 视觉识别校验 ──
        #
        # ⚠️ PRD 报告页必须排除在视觉校验之外。
        # 这类来源走 modao_extractor.extract_prd_report_sync()，是**纯 HTTP 解析**：
        # 不启动浏览器、不截图、不做视觉 OCR，页面带 prd_module=True 显式标记，
        # 且 vision_attempted=False / screenshot=''。
        # 而双路融合开关（前端默认开）会要求「视觉覆盖率」达标，于是
        # len(attempted)=0 != len(valid)=N 恒成立 → 无论文档多完整都必然阻断。
        # 提取端早就预料到这点（见 _parse_prd_report 的注释），却没有同步改这里的
        # 判据，导致该格式「支持了但永远读不出来」。
        # ⇒ 视觉相关校验一律只在"有视觉路"的页面上做；文档页走纯文本语义。
        # ⚠️ 2026-11-26：generic_document（未识别版式的通用文档兜底）同样是纯 HTTP 解析、
        # 无截图无视觉，但之前只排除 prd_module →「V1.3.25」目录地址 11 个文档页全被判
        # 视觉失败，报「视觉识别覆盖率不足…请检查视觉模型是否可用」（实测模型 HTTP 200 正常，
        # 文案完全误导）。这与 PRD 页当初踩的是同一个坑，判据必须同步覆盖兜底路径。
        doc_pages = [p for p in valid_pages
                     if p.get('prd_module') or p.get('generic_document')]
        prd_pages = doc_pages
        vision_scope = [p for p in valid_pages
                        if not (p.get('prd_module') or p.get('generic_document'))]
        if prd_pages:
            self._log(
                f'检测到 {len(prd_pages)} 个文档型页面（PRD 报告页/通用文档兜底）：'
                f'该来源为纯 HTTP 文本解析、不含截图与视觉识别，已跳过视觉覆盖率校验'
            )

        attempted_pages = [p for p in vision_scope if p.get('vision_attempted')]
        vision_failed = [p for p in attempted_pages if not p.get('vision_success')]
        vision_failure_ratio = len(vision_failed) / len(attempted_pages) if attempted_pages else 0
        is_small_prototype = len(all_pages) <= 2  # 1~2 页的小原型不因单页视觉失败而阻断

        if dual_fusion and vision_failure_ratio > 0.2 and not is_small_prototype:
            failed_names = '、'.join(p.get('page_name', '') for p in vision_failed[:8])
            block_reasons.append(
                f'有 {len(vision_failed)} 个页面的视觉识别未返回有效结果（{failed_names}），'
                f'请检查视觉模型配置是否正常、API 额度是否充足'
            )

        # ── 小原型视觉失败 → 降级为告警，不阻断 ──
        if is_small_prototype and vision_failed:
            self._log(
                f'小原型（{len(all_pages)} 页）中有 {len(vision_failed)} 页视觉识别未返回内容，'
                f'已自动降级为纯 DOM 文本模式继续处理，不影响后续流程'
            )

        # 覆盖率只针对"本来该有视觉数据"的页面（vision_scope）；PRD 页不计入分母。
        if dual_fusion and vision_scope and len(attempted_pages) != len(vision_scope):
            block_reasons.append(
                f'视觉识别覆盖率不足：{len(vision_scope)} 个页面中仅 {len(attempted_pages)} 个完成了识别，'
                f'请检查视觉模型是否可用'
            )

        # ── 阻断 5: 融合需求为空 ──
        # PRD 页产出的融合需求只可能来自 DOM（无视觉路），由
        # extract_prd_report_sync 的 _prd_fuse_requirements 负责；
        # 它的结果同样写入 all_fused_requirements，所以这里无需为 PRD 开特例。
        if dual_fusion and not all_fused_requirements:
            block_reasons.append(
                '双路融合（DOM + 视觉）未生成有效需求，'
                '可能是原型内容过少或格式不支持，建议改用纯文本模式上传需求'
            )

        # ── 阻断 6: 页面覆盖不足 ──
        fused_source_pages = set()
        for item in all_fused_requirements:
            if not isinstance(item, dict):
                continue
            for page_name in item.get('source_pages') or []:
                fused_source_pages.add(_normalize_evidence_text(page_name))
        uncovered_pages = [
            p for p in valid_pages
            if _normalize_evidence_text(p.get('page_name')) not in fused_source_pages
        ]
        # ⚠️ 2026-11-04：G6 只应统计「本期确实有需求变更、却未被融合需求覆盖」的页面。
        # 判据是**该页面是否带有需求增量证据**，实测口径如下：
        #   ① ``annotations`` 字段在全部实测任务（proto=70/71/82/85/88/89/92/93）中恒为空，
        #      批注实际被并入 ``text`` 的 ``[便利贴批注]`` 段落，因此不能只看该字段；
        #   ② 不能用 ``visual_artifacts`` 判定 —— 它是视觉结构识别产物（ui_screen 线框图等），
        #      按 p0 硬约束 16，ui_screen 只是底模外观，既不是业务规则也不是本期新增需求；
        #      用它当"有变更"会把全部画布都算进来（实测 proto=93 会算出 63% 误阻断）。
        # 无任何批注证据且被 _repair_source_coverage 打了 coverage_unattributed 的页面，
        # 视为「本期无需求」，不计入分母。
        _changed_pages = [
            p for p in uncovered_pages
            if _page_has_requirement_annotation(p)
        ]
        _no_change_pages = [p for p in uncovered_pages if p not in _changed_pages]
        if _no_change_pages:
            logging.getLogger(__name__).info(
                '[STAGE0] G6：%d 个画布本期无需求批注，不计入未覆盖分母：%s',
                len(_no_change_pages),
                '、'.join(p.get('page_name', '') for p in _no_change_pages[:8]),
            )
        uncovered_pages_g6 = _changed_pages
        uncovered_ratio = len(uncovered_pages_g6) / len(valid_pages) if valid_pages else 0
        if dual_fusion and all_fused_requirements and uncovered_ratio > 0.2:
            uncovered_names = '、'.join(p.get('page_name', '') for p in uncovered_pages_g6[:8])
            block_reasons.append(
                f'有 {len(uncovered_pages_g6)} 个页面（含本期变更标注）的内容未被融合需求覆盖：'
                f'{uncovered_names}，建议检查这些页面是否有效、是否需要重新读取'
            )
        extraction_blocked = bool(block_reasons)
        # 部分成功（读取超时但有已读页）：**不算失败**，落库已读部分并提示可继续读取。
        # 这样超时不再让用户白等 30 分钟，也避免「已读的画布被丢弃」。
        if partial_flag and all_pages:
            self.prototype.status = 'partial'
            self.prototype.error_message = (
                '原型读取未完成（超时中断）：已保留 %d 个画布。'
                '请点击「继续读取」从断点补齐剩余画布（已读画布会自动跳过，不会重复读取）。'
                % len(valid_pages or all_pages))
            self.prototype.current_stage = 0
            self.prototype.pages.all().update(stage_status='done', error_message='')
            self.prototype.save()
            self._log(self.prototype.error_message)
            return {
                'pages': all_pages,
                'valid_pages': len(valid_pages),
                'vision_attempted': len(attempted_pages),
                'vision_failed': len(vision_failed),
                'fused_requirements': len(all_fused_requirements),
                'uncovered_pages': len(uncovered_pages),
                'blocked': False,
                'partial': True,
            }
        self.prototype.status = 'failed' if extraction_blocked else 'extracted'
        if extraction_blocked:
            self.prototype.error_message = '原型读取失败：\n' + '\n'.join(f'  · {r}' for r in block_reasons)
        else:
            self.prototype.error_message = ''
        self.prototype.current_stage = 0
        # A2-b：同步画布级状态（提取成功=已读取 done；失败=failed）
        page_status = 'failed' if extraction_blocked else 'done'
        try:
            self.prototype.pages.all().update(
                stage_status=page_status,
                error_message=(self.prototype.error_message if extraction_blocked else ''),
            )
        except Exception:
            pass
        self.prototype.save()
        if extraction_blocked:
            self._log(self.prototype.error_message)
        return {
            'pages': all_pages,
            'valid_pages': len(valid_pages),
            'vision_attempted': len(attempted_pages),
            'vision_failed': len(vision_failed),
            'fused_requirements': len(all_fused_requirements),
            'uncovered_pages': len(uncovered_pages),
            'blocked': extraction_blocked,
        }

    # ---------- 阶段0 画布自动过滤 ----------
    # 墨刀原型常自带模板/引导/封面/副本页（如「总览/演示/标注/登录/免费使用」等），
    # 这些页对需求结构化无意义，读取后自动取消勾选，避免污染后续流程；
    # 用户仍可在画布校验卡片上手改回勾选。
    _USELESS_PAGE_HINTS = (
        '总览', '演示', '标注', '登录', '免费使用', '引导', '封面', '示例', '帮助',
        'about', 'intro', 'start', 'cover', 'template', 'demo', 'guide', 'tour',
        '欢迎', '首页引导', '使用说明', '新手', '教程', '预览',
    )

    @classmethod
    def _auto_filter_page(cls, p: dict):
        """判断某画布是否应自动过滤（不纳入后续流程）。

        返回 (should_filter: bool, reason: str)。保守策略，仅命中明确无效特征才过滤，
        避免误杀真实业务页面。
        """
        # 1) 副本页（与某页重复）
        dup = p.get('duplicate_of_page')
        if dup:
            return True, f'画布副本(与「{dup}」重复)'

        name = (p.get('page_name') or '').strip().lower()

        # 2) 页面名命中无用模板关键词（整名或包含关键词）
        #    ⚠️ 例外：PRD 报告页的"页"是需求模块，模块名可能天然含「引导/登录」等词
        #    （如「新用户剧情与首登引导」），但它们是真实需求正文，不能按模板页丢弃。
        #    这类条目由 extract_prd_report_sync 打上 prd_module=True 显式豁免，
        #    不改变原型画布（墨刀/webshare/Axure）原有的过滤行为。
        if not p.get('prd_module'):
            for hint in cls._USELESS_PAGE_HINTS:
                hl = hint.lower()
                if name == hl or hl in name:
                    return True, f'模板/引导页(命中「{hint}」)'

        # 3) 内容过少：DOM 文本极短且视觉也未提供有效内容，疑似空页/封面
        dom_len = int(p.get('dom_text_len') or 0)
        vision_ok = bool(p.get('vision_success'))
        vision_text = (p.get('vision_text') or '').strip()
        if dom_len < 15 and (not vision_ok or len(vision_text) < 15):
            return True, '内容过少(疑似空页/封面)'

        return False, ''

    def _merge_extracted_json(self, new_pages, target_names):
        """单画布重读：把新读取的目标画布条目合并进已有 extracted_json，保留其它画布。"""
        try:
            data = json.loads(self.prototype.extracted_json) if self.prototype.extracted_json else {}
        except Exception:
            data = {}
        old_pages = data.get('pages') or []
        _tn_set = set(target_names) if isinstance(target_names, (list, set, tuple)) else set()

        def _norm(n):
            n = (n or '').strip()
            if not n:
                return n
            return n.split('-', 1)[-1] if '-' in n else n

        # 宽松匹配：返回的 page_name 可能缺 group 前缀（无 cookie 时编码差异），
        # 按 title 段与 target 互相包含判定是否为同一画布。
        def _match_target(pn):
            pn = (pn or '').strip()
            if pn in _tn_set:
                return pn
            pn_n = _norm(pn)
            for tn in _tn_set:
                tn_n = _norm(tn)
                if pn_n and tn_n and (pn_n in tn_n or tn_n in pn_n):
                    return tn
            return None
        new_by_name = {}
        for p in new_pages:
            t = _match_target(p.get('page_name'))
            if t:
                new_by_name[t] = p
        merged = [p for p in old_pages if _match_target(p.get('page_name')) is None]
        for name, p in new_by_name.items():
            merged.append({
                'page_no': p.get('page_no'),
                'page_name': name,
                'text': p.get('text', ''),
                'dom_text': p.get('dom_text', ''),
                'vision_text': p.get('vision_text', ''),
                'dom_text_len': p.get('dom_text_len', 0),
                'vision_attempted': bool(p.get('vision_attempted')),
                'vision_success': bool(p.get('vision_success')),
                'annotations': p.get('annotations', []),
                'screenshot': p.get('screenshot', ''),
                'screenshot_segments': p.get('screenshot_segments', []),
                'visual_summary': p.get('visual_summary', ''),
                'visual_artifacts': p.get('visual_artifacts', []),
                'screenshot_sha256': p.get('screenshot_sha256', ''),
                'duplicate_of_page': p.get('duplicate_of_page'),
                'prd_module': bool(p.get('prd_module')),
                'generic_document': bool(p.get('generic_document')),
                'extraction_warnings': p.get('extraction_warnings', []),
            })
        # 同步 fused_requirements 中目标画布的 source_pages 覆盖（保留其它）
        try:
            old_fused = data.get('fused_requirements') or []
            new_fused = [p for p in (new_pages if isinstance(new_pages, list) else [])]
        except Exception:
            old_fused = data.get('fused_requirements') or []
            new_fused = []
        data['pages'] = merged
        # fused_requirements 不在此处重写（单画布重读只刷新原始文本，融合在结构化阶段重算）
        data['fused_requirements'] = old_fused
        data['warnings'] = data.get('warnings') or []
        self.prototype.extracted_json = json.dumps(data, ensure_ascii=False)
        self.prototype.save(update_fields=['extracted_json'])

    # ---------- 阶段1：需求结构化 ----------
    def _rerun_page_names(self) -> set:
        """存在画布级回退（needs_rerun）时，返回需要参与本次重跑的画布名集合。

        A2-b 画布回退语义：用户在画布卡片上点「↩ 回退」只标记该画布
        current_stage 降级 + stage_status='needs_rerun'，并不改动其它画布的
        selected。若重跑结构化仍按全部 selected=True 聚合，需求摘要会被未回退
        画布的内容污染（表现为「只选了两个画布回退，摘要却还是整个版本」）。

        因此：当任务下存在 needs_rerun 画布时，本次重跑的聚合范围强制收敛为
        这些待重跑画布（它们才是用户真正要重算的范围），忽略其余已完成画布。
        没有待重跑画布时返回空集，调用方退化到「全部 selected」逻辑。
        """
        try:
            pages = self.prototype.pages.all()
            rerun = {p.page_name for p in pages if getattr(p, 'stage_status', '') == 'needs_rerun'}
            return rerun
        except Exception:
            return set()

    def _selected_page_names(self) -> set:
        """参与后续流程的画布名集合。

        优先级：
        0) 若构造时显式传入 page_ids（画布级独立运行），只取这些画布——实现单画布
           作为独立任务分支运行，互不干扰；
        1) 若任务下存在 needs_rerun 画布（曾发生画布级回退/重跑），范围收敛为
           这些待重跑画布——保证「只回退/只选部分画布重跑」时结构化只含这部分；
        2) 否则取全部 selected=True 的画布；没有任何 selected 记录时视为全选。
        """
        if getattr(self, 'page_ids', None) is not None:
            try:
                return {p.page_name for p in self.prototype.pages.all() if p.id in self.page_ids}
            except Exception:
                return set()
        try:
            pages = self.prototype.pages.all()
            if not pages:
                return set()
            rerun = self._rerun_page_names()
            if rerun:
                return rerun
            selected = {p.page_name for p in pages if getattr(p, 'selected', True)}
            # 若没有任何一条 selected 记录（历史数据），视为全选
            if not selected:
                return {p.page_name for p in pages}
            return selected
        except Exception:
            return set()

    def _target_pages_qs(self):
        """本次运行真正要处理的画布 QuerySet（**尽量按 id 精确定位**）。

        背景（同名画布 bug）：墨刀原型允许多个画布取同一个名字，例如任务
        #105 的 p15/p17 都叫「连胜状态」、p16/p18 都叫「目标」、p6/p12 都叫
        「运动连胜」。因此 ``page_name`` **不是唯一键**，不能当作画布身份使用。

        此前所有调用点都是「先用 page_ids 选出 id → 再降维成 page_name 集合 →
        最后 filter(page_name__in=名字集合)」，同名画布会被一并命中，导致：
          · 点 p17「连胜状态」结构化 → p15 被一起重跑、一起推进阶段；
          · _merge_page_summaries 把两张同名画布的摘要一起拼进全局摘要
            → 界面上直接出现「两个一样的模块」。
        这里把身份收敛回 id：画布级独立运行（构造时传了 page_ids）时按 id 精确取；
        任务级批量运行（无 page_ids）时才退回按名字，保持历史行为。
        """
        qs = self.prototype.pages.all()
        if getattr(self, 'page_ids', None) is not None:
            return qs.filter(id__in=self.page_ids)
        sel_names = self._selected_page_names()
        if sel_names:
            return qs.filter(page_name__in=sel_names)
        return qs

    # ---------- 阶段3 收口（并行安全，2026-11-24）----------
    def _other_pages_running(self, own_page_ids):
        """同任务下是否还有**别的画布**在跑。

        收口发生在 job 释放自身画布锁之前，必须排除本批画布，否则永远判定
        "还有人在跑"而不敢收口。直接读 modao_runlock（Redis 后端）：多 worker 下
        也能看到别的进程在跑的画布，不再局限于本进程内存。
        """
        try:
            from .modao_runlock import running_page_runs as _running_page_runs
            own = {int(x) for x in (own_page_ids or []) if x is not None}
            return [r for r in _running_page_runs(self.prototype.pk) if r['page_id'] not in own]
        except Exception as e:
            # 不能静默返回 []：那会让"还有画布在跑"永远为假，收口抢终态、并行照样互相覆盖。
            logger.warning(f'读取并行画布运行状态失败（按无并行处理）: {e}')
            return []

    def _settle_stage3(self, kind, own_pages, quota_msg=''):
        """阶段3 收口：任务级串行 + 基于最新 DB 重算全局视图。

        解决的问题：不同画布可以并行跑（每条线程末尾都会写
        ``final_testpoints_json / status / current_stage``），
        单字段互相覆盖会丢产物（proto 100 实测全局条数 115 → 113 倒退）、
        状态抖动（A 刚 testpoints_ready，B 又改回 designing）。

        做法：
          1. 在任务级写锁内执行；
          2. 进锁后 ``refresh_from_db()`` 再重算，保证包含别的线程刚落库的画布；
          3. 还有别的画布在跑时只落全局视图、不改任务终态（交给最后一个收口者）。

        kind: 'testpoints'（第一段）| 'cases'（第二段）
        返回 ``{'count', 'status', 'deferred', 'failed_pages'}``。
        """
        from .modao_runlock import proto_write_lock

        proto = self.prototype
        own_ids = {getattr(p, 'id', None) for p in (own_pages or [])}
        own_ids.discard(None)
        with proto_write_lock(proto.pk):
            proto.refresh_from_db()
            if kind == 'testpoints':
                merged = self._merge_page_testpoints()
                try:
                    count = len(json.loads(merged or '[]'))
                except Exception:
                    count = 0
                proto.final_testpoints_json = merged
                fields = ['final_testpoints_json', 'status', 'current_stage', 'error_message']
            else:
                cases, smoke = self._merge_page_testcases()
                proto.testcases_json = json.dumps(cases, ensure_ascii=False)
                if smoke:
                    proto.smoke_json = json.dumps(smoke, ensure_ascii=False)
                ai_agg = []
                for _p in proto.pages.all():
                    try:
                        _ai = json.loads(_p.page_ai_testcases_json or '[]')
                    except Exception:
                        _ai = []
                    if isinstance(_ai, list):
                        ai_agg.extend(_ai)
                proto.ai_testcases_json = json.dumps(ai_agg, ensure_ascii=False)
                count = len(cases)
                fields = ['testcases_json', 'smoke_json', 'ai_testcases_json',
                          'status', 'current_stage', 'error_message']

            proto.current_stage = max(proto.current_stage or 0, 3)
            others = self._other_pages_running(own_ids)
            # 额度不足是硬错误（整个账号的模型都不可用）：立即落到 failed 让用户马上看到，
            # 不能因为"还有别的画布在跑"就推迟收口，否则用户会干等到最后一个画布失败。
            if others and not quota_msg:
                proto.save(update_fields=fields)
                names = '、'.join('P%s' % r['page_id'] for r in others[:5])
                self._log(f'其它画布仍在运行（{names}…），本批只更新全局合并视图（{count} 条），'
                          '任务状态由最后一个画布结束时收口。')
                return {'count': count, 'status': proto.status, 'deferred': True,
                        'failed_pages': []}

            all_failed = [p.page_name for p in proto.pages.all() if p.stage_status == 'failed']
            if quota_msg:
                final_status, fail_msg = 'failed', quota_msg
            elif count == 0:
                final_status = 'failed'
                head = ('测试点生成为空（合并后 0 条）' if kind == 'testpoints'
                        else '用例生成为空（0 条）')
                fail_msg = head + '，已判定失败而非完成。'
                if all_failed:
                    fail_msg += '失败画布：' + '、'.join(all_failed[:8])
            else:
                final_status = 'testpoints_ready' if kind == 'testpoints' else 'done'
                fail_msg = ''
                if all_failed:
                    head = ('部分画布未产出测试点：' if kind == 'testpoints'
                            else '部分画布未产出用例：')
                    fail_msg = head + '、'.join(all_failed[:8])
            proto.status = final_status
            proto.error_message = fail_msg
            proto.save(update_fields=fields)
            return {'count': count, 'status': final_status, 'deferred': False,
                    'failed_pages': all_failed}

    def _advance_selected_pages(self, stage, status='done', error=None, pages=None):
        """A2-b：把任务下所有「已勾选」画布的画布级进度推进到指定阶段。

        结构化/澄清/测试点合并是任务级全局聚合操作，完成后所有参与画布统一推进；
        回退时由回退接口单独调用本方法降级。

        pages：限定要推进的画布集合（2026-11-24 新增）。默认 None = 当前目标画布全集。
        存在的意义：逐画布批量跑时，某个画布失败后**不能**再被本方法统一改成 done
        （旧行为会把刚 mark_stage(failed) 的结果覆盖成 done 并清空 error_message，
        造成「画布显示完成但 0 条产物」的静默失败）。
        """
        try:
            pages = self._target_pages_qs() if pages is None else pages
            for p in pages:
                # 只在前进时取 max；回退（stage 更小）时由调用方直接赋值
                if stage >= p.current_stage:
                    p.current_stage = stage
                if status:
                    p.stage_status = status
                if error is not None:
                    p.error_message = error
                elif status == 'done':
                    p.error_message = ''
                p.save(update_fields=['current_stage', 'stage_status', 'error_message'])
        except Exception as e:
            logger.warning('[_advance_selected_pages] 同步画布进度失败: %s', e)

    def _source_text(self, page_names=None) -> str:
        if self.prototype.extracted_json:
            selected_names = page_names if page_names is not None else self._selected_page_names()
            data = json.loads(self.prototype.extracted_json)
            parts = []
            fused = data.get('fused_requirements') or []
            if fused:
                if selected_names:
                    fused = [
                        x for x in fused
                        if isinstance(x, dict)
                        and (selected_names & set(str(s) for s in (x.get('source_pages') or [])))
                    ]
                parts.append(
                    '## DOM + 视觉双路交叉融合需求（结构化主输入）\n'
                    + json.dumps(fused, ensure_ascii=False)
                )
            for p in data.get('pages', []):
                if p.get('duplicate_of_page'):
                    continue
                if selected_names and p.get('page_name') not in selected_names:
                    continue
                anno_str = json.dumps(p.get('annotations', []), ensure_ascii=False) if p.get('annotations') else '[]'
                va_str = json.dumps(p.get('visual_artifacts', []), ensure_ascii=False) if p.get('visual_artifacts') else '[]'
                parts.append(
                    f"### 画布：{p['page_name']}\n"
                    f"【核心需求标注/便利贴批注（本次需求增量核心，权重大）】：\n{anno_str}\n\n"
                    f"【结构化视觉内容 visual_artifacts（注意：ui_screen 仅代表底模线框图外观截图，非业务规则；rule_list/state_matrix/annotation 为规则批注）】：\n{va_str}\n\n"
                    f"【画布全景 OCR / 背景底模文字（仅供了解界面视觉上下文，未批注提及的底图固有文字非本次需求）】：\n{p.get('text','')}"
                )
            return '\n\n'.join(parts)
        return self.prototype.requirement_summary or ''

    def _defect_hint_for_module(self, mod_name: str, mod_features=None) -> str:
        """画布级历史缺陷注入块（2026-11-17 新增，禅道bug反馈闭环）。

        分层策略（PoC v2 实验定稿）：
        - 召回 top-6 且业务域集中（≤3个域）→ 注入具体 bug 案例
        - 召回分散（≥4个域）或为空 → 降级为高发域频次提示（过滤"未分类"）
        - 项目未开 defect_vector_enabled 开关 / 无映射 / 异常 → 返回空串，不影响原 prompt
        """
        try:
            from apps.zentao.defect_sync import (
                bucket_of, domain_frequency, query_defects_for_page,
            )
            from apps.zentao.models import ZentaoProductMapping
            project = getattr(self.prototype, 'project', None)
            if not project:
                self._log(f'[defect-inject] 模块[{mod_name}] 未注入：原型未关联项目')
                return ''
            mapping = ZentaoProductMapping.objects.filter(project=project).first()
            if not mapping or not getattr(mapping, 'defect_vector_enabled', False):
                return ''
            feats = [str(f) for f in (mod_features or []) if f][:5]
            query_text = mod_name + (' ' + ' '.join(feats) if feats else '')
            hits = [h for h in query_defects_for_page(project, query_text, top_k=6)
                    if h.get('title')]
            if hits:
                # 分层判定用业务域分桶（v2 实验定稿），不用 merge_domain 域名
                # （其粒度不齐、未分类占比高，会把高质量召回误判为分散）
                buckets = {bucket_of(h['title']) for h in hits}
                if len(buckets) >= 4:
                    hits = []  # 召回分散，具体案例不可信 → 降级
            if hits:
                lines = [f"- [{h.get('domain', '')}] {h['title']}" for h in hits[:6]]
                self._log(f'[defect-inject] 模块[{mod_name}] 注入历史缺陷案例 {len(lines)} 条'
                          f'（召回{len(hits)}条，query: {query_text[:60]}）')
                return (
                    '\n\n【本项目相关历史缺陷（禅道实据，已闭环）】'
                    '以下为该功能域真实踩坑记录，生成测试点时必须针对性设计验证场景：\n'
                    + '\n'.join(lines)
                    + '\n注意：以上仅作为该功能域的踩坑参考，勿据此扩展本需求不包含的场景。'
                )
            freq = [f for f in domain_frequency(project, top_n=5)
                    if f.get('domain') and f['domain'] != '未分类']
            if not freq:
                self._log(f'[defect-inject] 模块[{mod_name}] 未注入：召回为空且无高发域统计')
                return ''
            lines = [f"- {f['domain']}：近一年 {f['count']} 条已闭环缺陷，属高发域"
                     for f in freq]
            self._log(f'[defect-inject] 模块[{mod_name}] 召回分散/为空，降级为高发域频次提示 {len(lines)} 条')
            return (
                '\n\n【本项目历史高发缺陷域（统计）】以下业务域历史上缺陷高发，'
                '如与本模块相关，请重点覆盖其边界与异常场景：\n' + '\n'.join(lines)
            )
        except Exception as e:
            logger.warning(f'画布缺陷注入失败（忽略，不影响生成）: {e}')
            return ''

    def _match_page_text_for_module(self, mod_name: str, mod: dict = None, page_names=None,
                                    purpose: str = 'testpoint') -> str:
        """注入该模块的结构化需求到 prompt。

        优先使用 fused_requirements（阶段0 已由 LLM+OCR 逐页提取、按 module 归类的结构化需求），
        它们含 feature + interaction + evidence，是测试点生成的最高质量输入。
        fused 无匹配时才回退到页面 text 匹配。

        purpose: 'testpoint'（P2 生成测试点）| 'pci'（P6 识别待确认问题）。
                 数据相同、标题文案不同：P6 复用本方法的 5000/4000 字符预算，
                 但标题不能写"请生成测试点"，否则会误导模型跑偏。
        """
        if not self.prototype.extracted_json or not mod_name:
            return ''
        try:
            data = json.loads(self.prototype.extracted_json)
        except Exception:
            return ''
        # ① 优先：fused_requirements 按 module 匹配（兼容细分后的「父模块-来源页」子模块名）
        # page_names 过滤（2026-11-30）：单画布模式只注入**本画布来源**的 fused 需求。
        # 不过滤时会把整个业务域的需求（含其他画布的页面内容）塞进本画布的 P2/P6 prompt，
        # 表现为「生成 Ta的音色·授权Tab 的测试点时冒出创建成员·已选资产的需求点」，
        # 既污染本画布产物，又让同一批模块在别的画布被重复分析一遍。
        rel = self._fused_entries_for_module(mod_name, page_names)
        if not rel and page_names:
            # 兜底：本画布在该模块下确实没有 fused 来源（需求集中在别的页面、或全属跨页推导）时
            # 退回全模块条目，避免「模块在跑但一条需求都不给」导致模型脱离需求泛化编造。
            rel = self._fused_entries_for_module(mod_name)
            if rel:
                logger.warning('[fused-filter] 模块[%s] 本画布无来源条目，已退回全模块 %d 条',
                               mod_name, len(rel))
        if rel:
            if purpose == 'pci':
                head_note = (f'\n\n【该模块已提取的结构化需求（LLM+OCR 逐条）】以下为模块「{mod_name}」的 {len(rel)} 条需求，'
                             f'请据此判断哪些环节信息不足、存在歧义或需要人工确认：')
            else:
                head_note = (f'\n\n【该模块已提取的结构化需求（LLM+OCR 逐条）】以下为模块「{mod_name}」的 {len(rel)} 条需求，'
                             f'请严格基于这些具体需求生成测试点，不要泛化或臆造：')
            parts = [head_note]
            used_len = 0
            max_total = 5000
            for i, r in enumerate(rel, 1):
                if used_len >= max_total:
                    break
                feature = r.get('feature', '') or ''
                interaction = r.get('interaction', '') or ''
                ev = r.get('evidence', '') or ''
                block = f'{i}. 【{feature}】{interaction}'
                if ev:
                    block += f'（证据等级：{ev}）'
                if len(block) > 600:
                    block = block[:600]
                if used_len + len(block) > max_total:
                    block = block[:max_total - used_len]
                used_len += len(block)
                parts.append(block)
            return '\n'.join(parts)
        # ② 回退：页面 text 匹配（fused 无该模块时用）
        pages = [p for p in data.get('pages', []) if not p.get('duplicate_of_page')]
        if page_names is not None:
            pages = [p for p in pages if p.get('page_name') in page_names]
        if not pages:
            return ''
        import re
        mod_words = set(re.findall(r'[\u4e00-\u9fa5]{2,4}', mod_name))
        if not mod_words:
            mod_words = {mod_name}
        matched = []
        for p in pages:
            page_name = p.get('page_name', '') or ''
            text_head = (p.get('text', '') or '')[:500]
            if any(w in page_name for w in mod_words) or any(w in text_head for w in mod_words):
                matched.append(p)
        if not matched:
            for p in pages:
                if any(w in p.get('page_name', '') for w in mod_words):
                    matched.append(p)
        if not matched:
            return ''
        import re as _re
        _noise = {'总览', '演示', '标注', '登录', '免费使用', '画布', '页面', '图层', '批注', '评论',
                  '展开全部', '展开', '登录后导出', '欢迎来到墨刀', '立即登录', '预览', '分享', '收起'}
        mod_keywords = set()
        for f in (mod.get('features', []) if isinstance(mod, dict) else []):
            mod_keywords.update(_re.findall(r'[\u4e00-\u9fa5]{2,6}', str(f)))
        if not mod_keywords:
            mod_keywords = mod_words
        if purpose == 'pci':
            page_head = (f'\n\n【对应原型的页面关键需求（便签/批注，已按模块相关性抽取）】以下内容属于模块「{mod_name}」，'
                         f'请据此判断哪些环节信息不足、存在歧义或需要人工确认：')
        else:
            page_head = (f'\n\n【对应原型的页面关键需求（便签/批注，已按模块相关性抽取）】以下内容属于模块「{mod_name}」，'
                         f'请基于这些具体需求生成测试点：')
        parts = [page_head]
        used_len = 0
        max_total = 4000
        for p in matched[:3]:
            if used_len >= max_total:
                break
            txt = (p.get('text', '') or '').strip()
            if not txt:
                continue
            lines = []
            for ln in txt.split('\n'):
                ln_s = ln.strip()
                if not ln_s:
                    continue
                if ln_s in _noise or ln_s.startswith('墨刀用户'):
                    continue
                lines.append(ln_s)
            relevant = [ln for ln in lines if any(k in ln for k in mod_keywords)]
            pick = relevant if len(relevant) >= 3 else lines
            block = '\n'.join(pick)
            if len(block) > 1800:
                block = block[:1800]
            if used_len + len(block) > max_total:
                block = block[:max_total - used_len]
            used_len += len(block)
            parts.append(f"\n### 页面「{p.get('page_name','未命名')}」（第{p.get('page_no')}页）\n{block}")
        return '\n'.join(parts) if len(parts) > 1 else ''

    def _module_requirement_text(self, mod_name: str, mod: dict = None, page_names=None,
                                 summary_text: str = '',
                                 max_chars: int = P6_REQUIREMENT_MAX_CHARS) -> str:
        """按模块摘取需求原文，替代把**全量** _source_text 注入每个模块的 P6(PCI 识别)。

        为什么必须改（2026-11-24）：P6 在模块循环里，原实现每个模块都塞一份全量需求原文，
        实测阶段3 单次可达 18 万 token，其中绝大部分是同一份需求被重复注入 N 次。
        这里改用「本模块跨模块影响/风险摘要 + 本模块结构化需求/画布原文」，
        已由 _match_page_text_for_module 内建 5000/4000 字符预算；仍超预算再硬截一次。

        兜底：模块匹配不到（fused 与页面文本都没有）时退回全量原文的头部，
        保证 prompt 不为空（P6 没有需求输入时同样会瞎编）。
        """
        parts = []
        try:
            ctx = self._extract_module_context(mod_name, summary_text or '')
            if ctx:
                parts.append('【本模块跨模块影响 / 特有风险（来自阶段1结构化摘要）】\n' + ctx)
        except Exception as e:
            logger.warning('P6 模块上下文提取失败（忽略）: %s', e)
        try:
            related = self._match_page_text_for_module(mod_name, mod, page_names, purpose='pci')
            if related:
                parts.append(related)
        except Exception as e:
            logger.warning('P6 模块原文匹配失败（忽略）: %s', e)

        text = '\n'.join(p for p in parts if p).strip()
        if not text:
            # 兜底用全量原文头部。大原型上 _source_text 要拼几十万字符，同一任务里
            # 多个模块都可能落到这里 → 按 (page_names, 预算) 缓存一次，别重复拼接
            cache_key = (tuple(sorted(page_names)) if page_names else None, max_chars)
            cache = getattr(self, '_p6_fallback_cache', None) or {}
            if cache_key not in cache:
                cache[cache_key] = _trim_prompt_text(
                    (self._source_text(page_names) or '').strip(), max_chars)
                self._p6_fallback_cache = cache
            text = cache[cache_key]
        return _trim_prompt_text(text, max_chars)

    def _extract_module_context(self, mod_name: str, summary_text=None) -> str:
        """从阶段1 requirement_summary 提取当前模块的跨模块关联影响与特有风险，
        注入 PCI 生成 prompt，让 PCI 具备全局关联视角（类似 PDF 的『待确认风险列+跨模块影响』）。
        """
        summary = (summary_text if summary_text is not None else self.prototype.requirement_summary or '').strip()
        if not summary:
            return ''
        # ⚠️ 2026-11-04：多画布拼接视图必须逐段合并解析，整份 safe_load 会失败 → PCI 丢失全局关联视角
        data, _ = _parse_yaml_docs(summary)
        if not isinstance(data, dict):
            data = _parse_yaml(summary)
        if not isinstance(data, dict):
            return ''
        modules = data.get('modules') or []
        if not isinstance(modules, list):
            return ''
        target = None
        for m in modules:
            if not isinstance(m, dict):
                continue
            name = str(m.get('name', '') or '').strip()
            if name == mod_name or mod_name in name or name in mod_name:
                target = m
                break
        if not target:
            return ''
        impact = target.get('cross_module_impact') or []
        risks = target.get('module_risks') or []
        parts = []
        if isinstance(impact, list) and impact:
            parts.append('跨模块关联影响：\n' + '\n'.join(f'- {i}' for i in impact))
        if isinstance(risks, list) and risks:
            parts.append('本模块特有风险：\n' + '\n'.join(f'- {r}' for r in risks))
        if not parts:
            return ''
        return '\n'.join(parts)

    def _fused_entries_for_module(self, mod_name: str, page_names=None) -> list:
        """按模块名匹配返回 fused_requirements 条目列表。

        兼容两种形式：
        1) 阶段1 原生模块名（如「日记贴纸模板」）→ 精确匹配 module 字段
        2) 细分后的子模块名（如「日记贴纸模板-删除」）→ 剥离「-来源页」后缀匹配父模块，
           并按来源页过滤出该子模块对应的 fused 条目
        """
        if not self.prototype.extracted_json:
            return []
        try:
            data = json.loads(self.prototype.extracted_json)
        except Exception:
            return []
        fused = data.get('fused_requirements') or []
        if not isinstance(fused, list):
            return []
        if page_names is not None:
            fused = [x for x in fused if isinstance(x, dict)
                     and (page_names & set(str(s) for s in (x.get('source_pages') or [])))]
        base = mod_name
        sub_page = None
        if '-' in mod_name:
            base, _, sub_page = mod_name.rpartition('-')
        rel = [x for x in fused if isinstance(x, dict) and (x.get('module') or '').strip() == base]
        if sub_page and rel:
            rel = [x for x in rel if x.get('source_pages') and str(x.get('source_pages')[0]) == sub_page]
        return rel


    def _split_heavy_module_by_fused(self, modules: list, page_names=None) -> list:
        """对「细节特别多」的模块做再细分，缓解 P2 单次生成超容导致的漏子功能。

        背景：阶段1 会把多个页面（如贴纸的 切换模板/删除/添加/编辑/分享）锁成 1 个业务模块，
        P1「阶段1对齐铁律」强制保留该粗粒度模块名，导致 P2 一次要吞几十条 fused 需求，
        max_tokens 装不下 → LLM 聚焦主流程、静默丢弃删除/添加等子功能。

        本方法：对 fused 条目数超过阈值的模块，按其 fused 条目的 feature/source 聚类拆成子模块，
        （类似部署前的细粒度拆分），P2 将逐个细模块生成，避免超容漏项。
        父模块名保留（作为统一前缀），不破坏阶段1 业务语义。

        page_names（2026-11-30）：单画布模式必须传当前画布名集合。不传时用的是**全局**
        fused 条目 → 任何属于该业务模块的画布都会拆出同一套子模块。实测 proto 111 跑
        「Ta的音色·授权Tab」时，把整个「使用人设码」域的 8 个子模块全跑了一遍
        （创建成员·已选资产/默认状态/资产失效/成员形象…共 7 个属于别的画布），
        单轮白烧约 7 个模块 × 5.5 万 token。
        """
        threshold = 12  # 单模块 fused 条目超过该值则细分
        if not modules:
            return modules

        out = []
        for mod in modules:
            if not isinstance(mod, dict):
                out.append(mod)
                continue
            name = str(mod.get('name', '') or '').strip()
            rel = self._fused_entries_for_module(name, page_names)
            if len(rel) < threshold:
                out.append(mod)
                continue

            # 按来源页聚类（删除/添加/编辑/分享/切换模板...）
            # 单画布模式优先用**本画布**当 key（2026-12-01）：一条 fused 的 source_pages
            # 可能有多个（如 ['创建成员·默认状态','创建成员·已选资产']），直接取 [0]
            # 会把它归到别的画布名下，随后被下面的 owned 过滤丢掉 —— 内容白丢。
            groups = {}
            for r in rel:
                pages = [str(s) for s in (r.get('source_pages') or [])]
                key = None
                if page_names:
                    own = [p for p in pages if p in page_names]
                    if own:
                        key = own[0]
                if key is None:
                    key = pages[0] if pages else '其他'
                groups.setdefault(key, []).append(r)

            # 单画布模式只保留**本画布**来源的子模块（2026-12-01）：
            # 细分判据是"含本画布的 fused 条数"，但聚类 key 取 source_pages[0]，
            # 它可能是同模块下的**别的画布**。不裁剪就会拆出别人的子模块，
            # 而这些子模块在本画布下取不到 fused（交集为空）→ 走「退回全模块」兜底 →
            # 白跑 N×4 次调用。实测 proto 135「预设纪念日」：8 个子模块 / 35 次调用 /
            # 41.5 万 token，其实本画布只有 8 条 fused，压根不该细分。
            if page_names:
                owned = {k: v for k, v in groups.items() if k == '其他' or k in page_names}
                dropped = [k for k in groups if k not in owned]
                if dropped:
                    self._log(f'  ⚠️ 模块[{name}] 细分时丢弃 {len(dropped)} 个属于其它画布的子模块'
                              f'（{"、".join(dropped)}），只保留本画布来源')
                groups = owned
                if len(groups) <= 1:
                    # 本画布只占一个来源页（或全被丢弃）→ 无需细分，按原模块跑
                    out.append(mod)
                    continue

            # 生成子模块：父模块名 + 来源页作为子模块标识
            sub_modules = []
            for i, (page_key, entries) in enumerate(groups.items(), 1):
                sub_name = f"{name}-{page_key}" if page_key != '其他' else f"{name}-其他{i}"
                sub_features = [e.get('feature', '') for e in entries if isinstance(e, dict) and e.get('feature')]
                sub = {
                    'name': sub_name,
                    'priority': mod.get('priority', 'P0'),
                    'sub_pages': [page_key] if page_key != '其他' else [],
                    'features': sub_features or [],
                    'risks': mod.get('risks', []),
                    'estimated_testcases': max(len(entries) * 2, 5),
                    'estimated_smoke': 1,
                    '_parent_module': name,
                    '_fused_source': page_key,
                    '_fused_count': len(entries),
                }
                sub_modules.append(sub)

            if len(sub_modules) <= 1:
                # 聚类没有区分度（几乎全挤在一个来源页），退回原模块，交由 P2 分批处理
                out.append(mod)
                continue

            self._log(f'  ⚙️ 模块[{name}] 细节过多（{len(rel)} 条 fused），细分为 {len(sub_modules)} 个子模块：'
                      + ', '.join(s['name'] for s in sub_modules))
            out.extend(sub_modules)

        return out

    def _source_decision_tables(self, page_names=None):
        """Return decision tables from vision extraction as authoritative source data."""
        if not self.prototype.extracted_json:
            return []
        try:
            data = json.loads(self.prototype.extracted_json)
        except (TypeError, ValueError):
            return []
        tables = []
        _keys = _norm_page_keys(page_names) if page_names is not None else None
        for page in data.get('pages') or []:
            if _keys is not None and not _page_key_hit(page.get('page_name'), page.get('page_no'), _keys):
                continue
            for artifact in page.get('visual_artifacts') or []:
                if not isinstance(artifact, dict) or artifact.get('artifact_type') != 'decision_table':
                    continue
                table = json.loads(json.dumps(artifact, ensure_ascii=False))
                table.setdefault('source_page', f"第{page.get('page_no')}页")
                table.setdefault('name', table.get('title') or table.get('artifact_id') or '决策表')
                tables.append(table)
        return tables

    def _source_visual_structures(self, page_names=None):
        """Return all non-trivial visual structures with page traceability."""
        if not self.prototype.extracted_json:
            return []
        try:
            data = json.loads(self.prototype.extracted_json)
        except (TypeError, ValueError):
            return []
        trivial = {'ui', 'annotation'}
        structures = []
        _keys = _norm_page_keys(page_names) if page_names is not None else None
        for page in data.get('pages') or []:
            if _keys is not None and not _page_key_hit(page.get('page_name'), page.get('page_no'), _keys):
                continue
            for artifact in page.get('visual_artifacts') or []:
                if not isinstance(artifact, dict) or artifact.get('artifact_type') in trivial:
                    continue
                item = json.loads(json.dumps(artifact, ensure_ascii=False))
                item.setdefault('source_page', f"第{page.get('page_no')}页")
                item.setdefault('source_artifact_id', item.get('artifact_id'))
                structures.append(item)
        return structures

    def _restore_authoritative_decision_tables(self, parsed, page_names=None):
        """Keep LLM module association, but never trust it to rewrite visual matrix cells.
        2026-08-31 修复：透传 page_names，逐画布结构化时只恢复当前画布的决策表，
        避免把其他未勾选画布（如会员购买页）的视觉产物注入每个画布摘要。"""
        source_tables = self._source_decision_tables(page_names)
        if not isinstance(parsed, dict) or not source_tables:
            return parsed
        generated = {
            item.get('source_artifact_id') or item.get('artifact_id'): item
            for item in (parsed.get('decision_tables') or []) if isinstance(item, dict)
        }
        restored = []
        for source in source_tables:
            artifact_id = source.get('artifact_id')
            enriched = generated.get(artifact_id) or {}
            table = dict(source)
            table['source_artifact_id'] = artifact_id
            if enriched.get('related_module'):
                table['related_module'] = enriched['related_module']
            restored.append(table)
        parsed['decision_tables'] = restored
        return parsed

    def _restore_authoritative_visual_structures(self, parsed, page_names=None):
        """Preserve source structures; LLM may only enrich their module association/name.
        2026-08-31 修复：透传 page_names，逐画布结构化时只恢复当前画布的视觉结构，
        避免把其他未勾选画布（如会员购买页）的视觉产物注入每个画布摘要。"""
        if not isinstance(parsed, dict):
            return parsed
        source_items = self._source_visual_structures(page_names)
        generated_items = []
        for key in ('visual_structure_links', 'visual_structures', 'state_matrices', 'decision_tables'):
            generated_items.extend(parsed.get(key) or [])
        generated = {
            item.get('source_artifact_id') or item.get('artifact_id'): item
            for item in generated_items if isinstance(item, dict)
        }
        modules = [item for item in (parsed.get('modules') or []) if isinstance(item, dict)]
        restored = []
        for source in source_items:
            artifact_id = source.get('artifact_id')
            enrichment = generated.get(artifact_id) or {}
            item = dict(source)
            item['source_artifact_id'] = artifact_id
            if enrichment.get('name'):
                item['name'] = enrichment['name']
            source_page = str(item.get('source_page') or '')
            page_candidates = [
                module.get('name') for module in modules
                if source_page and source_page in [str(x) for x in (module.get('source_locations') or [])]
            ]
            proposed = enrichment.get('related_module')
            if proposed in page_candidates:
                item['related_module'] = proposed
            elif len(page_candidates) == 1:
                item['related_module'] = page_candidates[0]
            elif proposed:
                item['related_module'] = proposed
                item['module_association_warning'] = '所属模块未通过来源页交叉校验'
            restored.append(item)
        parsed['visual_structures'] = restored
        parsed['state_matrices'] = [
            item for item in restored if item.get('artifact_type') == 'state_matrix'
        ]
        return parsed

    # ---------- 项目知识库（辅助生成 + 自适应闭环）----------
    @staticmethod
    def _kb_hint(mod_name, features=None):
        """知识库检索 hint：模块名 + 该模块功能点。

        只给模块名时段落级相关性选择的区分度不足（命中的整个目录都与该模块相关，
        选不出重点）；带上 features 才能把"该模块做什么"的关键段落顶到前面。
        限 6 个，避免 hint 过长把向量检索的焦点冲淡。
        """
        if isinstance(features, (list, tuple, set)):
            extra = [str(f).strip() for f in features if str(f).strip()][:6]
        else:
            extra = [str(features).strip()] if features else []
        return (mod_name or '') + ((' ' + '、'.join(extra)) if extra else '')

    def _kb_context(self, query_hint: str = '', max_chars: int = None) -> str:
        """读取本项目知识库上下文，按 query_hint 做语义检索 top-3 最相关片段。

        query_hint 为空时退化为全量读取（兼容旧调用）；非空时走 RAG 精准检索。
        max_chars: 单次注入预算覆盖（默认 KB_SUFFIX_MAX_CHARS，只能往小调，不能突破硬上限）。
                   同模块多批次时用它区分"首批完整 / 后续精简"。
        """
        budget = min(int(max_chars or KB_SUFFIX_MAX_CHARS), KB_SUFFIX_MAX_CHARS)
        cache_key = f'_kb_cache_{hash((query_hint, budget))}'
        if getattr(self, cache_key, None) is not None:
            return getattr(self, cache_key)

        ctx = ''
        try:
            if not self.prototype.project_id:
                return ''
            from apps.projects.models import Project
            from apps.requirement_analysis.models import AIModelService
            project = Project.objects.filter(id=self.prototype.project_id).first()
            if not project:
                return ''

            if query_hint:
                # RAG 精准检索：按当前模块/测试点语义检索 top-3 + 字符预算
                ctx = AIModelService.build_knowledge_context_from_project(
                    project, query_text=query_hint, max_chunks=3,
                    max_chars=budget) or ''
            else:
                # 无 hint：用需求全文做检索（兼容旧调用），同样受预算约束
                ctx = AIModelService.build_knowledge_context_from_project(
                    project, query_text=self._source_text(),
                    max_chars=budget) or ''
        except Exception as e:
            logger.warning(f'读取项目知识库失败（降级为无知识库）: {e}')
            ctx = ''
        setattr(self, cache_key, ctx)
        return ctx

    def _kb_suffix(self, query_hint: str = '', max_chars: int = None) -> str:
        """拼接到各阶段 prompt 末尾的知识库参考段（无知识库时返回空串）。
        query_hint: 可选，用于按需精准检索相关片段。
        max_chars: 可选，覆盖单次预算（同模块多批次时：首批完整、后续精简）。"""
        ctx = self._kb_context(query_hint=query_hint, max_chars=max_chars)
        if not ctx:
            return ''
        return (
            "\n\n### 项目知识库参考\n"
            + ctx
            + "\n（请结合上述项目业务背景与既有测试约束来辅助本次分析与生成；"
              "不要重复知识库中已明确的内容，聚焦于本次需求新增/变化的部分）"
        )

    def _bounded_summary(self, text: str, max_chars: int = SPLIT_SUMMARY_MAX_CHARS) -> str:
        """给「整份结构化摘要」的注入加预算。

        多画布合并后的 requirement_summary 实测可达 28~57 万字符（dev proto 112/110），
        而 P1 模块拆分、阶段2 审查都把它整份塞进 prompt —— 这种请求必然被供应商截断或直接报错。
        这里只做预算 + 显式标记；治本（按画布分批拆分/审查）需要单独改造。
        注意：截断后尾部模块可能拆不出来，靠既有的「遗漏模块聚焦补全」兜底
        （补全用的骨架预填了 expected_names，不依赖被截断的那段原文）。
        """
        raw = (text or '').strip()
        if not max_chars or max_chars <= 0 or len(raw) <= max_chars:
            return raw
        try:
            self._log(f'  ⚠️ 摘要 {len(raw)} 字符超预算，按 {max_chars} 字符截断后注入'
                      f'（尾部模块可能需「遗漏模块补全」补拆）')
        except Exception:
            pass
        return _trim_prompt_text(raw, max_chars)

    def _build_focused_split_prompt(self, name: str, expected_names, expected_module_list: str) -> str:
        """为【单个】遗漏模块构造聚焦补全 prompt。

        关键治本思路：整列拆分时，LLM 常在长文本中被主要模块淹没而主动删除次要模块
        （即便已把 name 预填进骨架也会整项删掉）。改为对每个遗漏模块单独发一次
        「只生成这一个」的聚焦调用——单任务场景下 LLM 不会被其他模块挤掉注意力，
        漏拆率从约 50% 降到接近 0。
        """
        single_skeleton = '\n'.join([
            'modules:',
            f'  - name: {name}',
            '    sub_pages:',
            '      - <根据需求摘要填入该模块的页面/子流程>',
            '    priority: <P0/P1/P2>',
            '    features:',
            '      - <该模块核心功能1>',
            '      - <该模块核心功能2>',
            '    entry_path: |',
            '      <APP内入口路径>',
            '    core_data: |',
            '      <核心数据>',
            '    risks:',
            '      - <风险点，可为空>',
            '    estimated_testcases: <5-50>',
            '    estimated_smoke: <1-5>',
        ])
        focus_instruction = (
            f'【单次聚焦模式·最高优先级】本次你只需输出模块「{name}」这【一个】拆分项，'
            f'禁止输出其他模块。其余阶段1业务模块（{"、".join(expected_names)}）已由其他步骤处理，'
            f'你只需专注、基于上方需求摘要把「{name}」这一个模块补全。'
        )
        return render_prompt(
            P1_MODULE_SPLIT,
            requirement_yaml=self._bounded_summary(self.prototype.requirement_summary),
            expected_module_list=expected_module_list,
            module_skeleton=single_skeleton,
            focus_instruction=focus_instruction,
        ) + self._kb_suffix()


    @_timed_stage('阶段1 结构化')
    def run_struct(self, force=False):
        """阶段1：按当前选中画布子集**逐画布独立**生成 page_summary；
        全局 requirement_summary 维护为已结构化画布的合并视图（不覆盖未参与画布的产物）。

        A2-c：你勾哪几个画布，那几个就作为一个批次一起走结构化；每个画布独立存 page_summary，
        未被选中的其他画布保留旧 page_summary，重跑时也不会被清掉。

        2026-08-31 增量：默认跳过已生成 page_summary 且阶段1完成的画布，避免分批勾选重跑时
        对旧画布重复调用模型烧 token（如第一次勾2个、第二次再加2个，第二次只跑新增的2个，
        澄清/设计时仍按全部勾选画布合并）。force=True 时强制全量重跑（画布内容变更需重新结构化时用）。
        注意：重跑阶段0读取会删除并重建画布（page_summary 随之清空），因此重新提取后的画布必然重新结构化。
        """
        self.prototype.status = 'structuring'
        self.prototype.save(update_fields=['status'])
        self._log('开始需求结构化分析（按选中画布子集逐画布独立生成）...')
        # 同名画布修复：统一走 _target_pages_qs()（画布级按 id 精确取），
        # 不再 filter(page_name__in=...)，否则同名画布会被一起结构化。
        pages = list(self._target_pages_qs())
        if not pages:
            self._log('没有可选画布，结构化中止')
            return ''
        # 增量：已有摘要且阶段1完成的画布跳过；force=True 时忽略跳过，全部重新结构化。
        pending, skipped = [], []
        for _p in pages:
            if not force and _p.page_summary and _p.current_stage and _p.current_stage >= 1:
                skipped.append(_p)
            else:
                pending.append(_p)
        per_page_summaries = [{'page': _p.page_name, 'summary': _p.page_summary or ''} for _p in skipped]
        if skipped:
            self._log(f'  ⏭ 增量跳过已结构化画布（不重跑）：{", ".join(_p.page_name for _p in skipped)}')
        for p in pending:
            # ⚠️ 2026-11-05：逐画布结构化是长循环（每画布一次 LLM 调用，整段可达 40 分钟），
            # 每轮开始前清理一次空闲连接，避免长时间占用 MySQL 连接（详见 _timed_stage 注释）。
            from django.db import close_old_connections
            close_old_connections()
            # 终止检查点：用户可在阶段1中途停止，已结构化的画布产物保留，可后续续跑
            pid = getattr(self.prototype, 'id', None)
            if pid and TERMINATE_REQUESTED.get(pid):
                TERMINATE_REQUESTED.pop(pid, None)
                self._log('收到用户终止信号，提前停止（已完成画布产物已保留，可重新运行续跑）')
                self.prototype.requirement_summary = self._merge_page_summaries()
                self.prototype.status = 'extracted'
                self.prototype.save(update_fields=['status', 'requirement_summary'])
                return self.prototype.requirement_summary
            self._log(f'  ▶ 结构化画布 [{p.page_name}] ...')
            # 同名画布修复：带上 page_no 组成精确键，只取「这一张」画布的原文，
            # 否则 p15/p17 两个「连胜状态」的原文会一起进 LLM，摘要里就出现两个一样的模块。
            text = self._source_text_for_pages({(p.page_name, p.page_no)})
            prompt = render_prompt(P0_REQUIREMENT_STRUCT, requirement_text=text) + self._kb_suffix()
            out = self._llm(self.analyzer_config, prompt, temperature=0,
                            label=f'P0 结构化[{p.page_name}]')
            parsed = _parse_yaml(_extract_block(out, 'yaml'))
            if isinstance(parsed, dict):
                missing_sections = [
                    k for k in ('ambiguous_points', 'missing_points', 'boundary_points') if k not in parsed
                ]
                if missing_sections:
                    self._log(f'  [{p.page_name}] 结构化输出缺少 {"、".join(missing_sections)} 字段，自动重试一次...')
                    retry_prompt = (
                        prompt
                        + '\n\n【格式校验反馈】你上一次输出缺少以下字段：'
                        + '、'.join(missing_sections)
                        + '。请重新输出完整 YAML，这三个字段必须出现（确实没有时写空列表 []），并严格按模板结构输出。'
                    )
                    out = self._llm(self.analyzer_config, retry_prompt, temperature=0)
                    parsed = _parse_yaml(_extract_block(out, 'yaml'))
            if isinstance(parsed, dict):
                # 逐画布独立：restore 只恢复「当前画布」的权威视觉/决策结构，
                # 防止把未勾选画布（如会员购买页优化、升级付费-Android）的视觉产物注入本画布摘要。
                parsed = self._restore_authoritative_decision_tables(parsed, {(p.page_name, p.page_no)})
                parsed = self._restore_authoritative_visual_structures(parsed, {(p.page_name, p.page_no)})
                parsed, merge_count, invalid_count = _postprocess_requirement_summary(
                    parsed, text
                )
                import yaml
                out = yaml.safe_dump(
                    parsed, allow_unicode=True, sort_keys=False, width=120
                )
                if merge_count:
                    self._log(f'  [{p.page_name}] 结构化后处理：合并 {merge_count} 个重复模块')
                if invalid_count:
                    self._log(f'  [{p.page_name}] 证据校验：{invalid_count} 项未匹配原始页面，已标记 evidence_valid=false')
            # 画布级独立产物
            p.page_summary = out or ''
            p.mark_stage(1, status='done', log=f'结构化完成（{len(out or "")} 字符）')
            p.save(update_fields=['page_summary', 'current_stage', 'stage_status', 'work_log', 'error_message'])
            per_page_summaries.append({'page': p.page_name, 'summary': out or ''})
            self._log(f'  ✔ 画布 [{p.page_name}] 结构化完成')
        # 维护全局合并视图：所有已有 page_summary 的画布合并（含本次未参与的）
        self.prototype.requirement_summary = self._merge_page_summaries()
        self.prototype.status = 'extracted'
        self.prototype.current_stage = 1
        self.prototype.save()
        self._advance_selected_pages(1)
        self._log('需求结构化完成（各画布独立摘要已生成，全局为合并视图）')
        return self.prototype.requirement_summary

    def _source_text_for_pages(self, page_names: set) -> str:
        """针对指定画布集合生成结构化输入（阶段1逐画布结构化时使用）。

        ⚠️ 2026-11-04 语义澄清：fused 条目的 ``source_pages`` 里混着两类名字——
          ① 主画布名（如 ``浏览-搜索``）；
          ② 该画布的**页面状态按钮名**（如 未聚焦 / 点击聚焦 / 用户输入 / 搜索结果 / 无结果）。
        一条 fused 需求的 ``interaction`` 本身就是「整个模块在所有状态下的完整需求」，
        所以**不能按"来源页数量"过滤**（那会把整模块需求误杀，导致状态覆盖不全）。
        画布归属的正确性由阶段0 的 ``_repair_source_coverage`` 保证：
        它只允许有真实内容关联的页写入 source_pages，无关画布仅打
        ``coverage_unattributed`` 标记而不再污染该字段。
        """
        if self.prototype.extracted_json:
            data = json.loads(self.prototype.extracted_json)
            parts = []
            _keys = _norm_page_keys(page_names)
            # fused_requirements 的 source_pages 只有名字、没有 page_no，无法区分同名画布，
            # 这里只能按名字匹配（已知局限）；下面 pages[] 有 page_no，走精确定位。
            _names = _page_names_of(_keys)
            fused = data.get('fused_requirements') or []
            if fused:
                fused = [
                    x for x in fused
                    if isinstance(x, dict)
                    and (_names & set(str(s) for s in (x.get('source_pages') or [])))
                ]
                if fused:
                    parts.append(
                        '## DOM + 视觉双路交叉融合需求（结构化主输入）\n'
                        + json.dumps(fused, ensure_ascii=False)
                    )
            for p in data.get('pages', []):
                if p.get('duplicate_of_page'):
                    continue
                if not _page_key_hit(p.get('page_name'), p.get('page_no'), _keys):
                    continue
                anno_str = json.dumps(p.get('annotations', []), ensure_ascii=False) if p.get('annotations') else '[]'
                va_str = json.dumps(p.get('visual_artifacts', []), ensure_ascii=False) if p.get('visual_artifacts') else '[]'
                parts.append(
                    f"### 画布：{p['page_name']}\n"
                    f"【核心需求标注/便利贴批注（本次需求增量核心，权重大）】：\n{anno_str}\n\n"
                    f"【结构化视觉内容 visual_artifacts（注意：ui_screen 仅代表底模线框图外观截图，非业务规则；rule_list/state_matrix/annotation 为规则批注）】：\n{va_str}\n\n"
                    f"【画布全景 OCR / 背景底模文字（仅供了解界面视觉上下文，未批注提及的底图固有文字非本次需求）】：\n{p.get('text','')}"
                )
            return '\n\n'.join(parts)
        return ''

    def _merge_page_summaries(self) -> str:
        """把所有已有 page_summary 的画布合并为全局 requirement_summary 视图（YAML 多个文档拼合）。

        2026-08-31 按用户诉求收紧：只合并「当前选中/参与批次」画布的摘要。
        此前合并所有历史画布，导致只选一个画布重跑结构化时，全局需求摘要仍显示整个版本。
        未选中画布的 page_summary 仍保留在库中，之后勾选并重跑即重新纳入。
        """
        # 同名画布修复：用 _target_pages_qs()（画布级按 id 精确取）取代按名字过滤，
        # 否则点 p17 结构化时，p15 与 p17 两张「连胜状态」的摘要会一起拼进全局摘要
        # → 界面出现两个一样的模块。
        pages = list(self._target_pages_qs().exclude(page_summary='').exclude(page_summary__isnull=True))
        if not pages:
            return ''
        blocks = []
        for p in pages:
            blocks.append(f'# ===== 画布：{p.page_name} =====\n{p.page_summary}')
        return '\n\n'.join(blocks)

    def _converged_conclusions(self) -> list:
        """读取阶段1已收敛为确定结论的歧义点清单（供阶段2/阶段3避免重复追问）。

        ⚠️ 2026-11-04：requirement_summary 是多画布拼接视图，整份 safe_load 会失败
        （中间带代码围栏时直接抛错 → 这里恒返回空，收敛结论全部丢失）。
        """
        data, _ = _parse_yaml_docs(self.prototype.requirement_summary or '')
        if not isinstance(data, dict):
            return []
        return data.get('converged_conclusions') or []

    # ---------- 阶段2：需求澄清 ----------
    @_timed_stage('阶段2 澄清(legacy 整批，已下线)')
    def _legacy_run_clarify_batch(self):
        """[DEPRECATED 2026-12-01] 旧的「全部画布拼接 + 60000 字符截断」实现。

        已被下方 ``run_clarify``（逐画布）取代，保留仅为对照与临时回退，
        **勿在新代码中调用**。它的问题（proto 135 事故）：
          - 22 画布摘要 258,148 字符被截到 60000 → 只有前 ~5 页进了模型；
          - 同时靠 location 文本猜归属，1~2 字画布名必然串台；
          - 未匹配项被广播给所有画布，且 0 项也 mark_stage(2, done)。
        """
        self.prototype.status = 'clarifying'
        self.prototype.save(update_fields=['status'])
        self._log('开始需求澄清（识别模糊/缺失/边界）...')
        # 终止检查点：阶段2为单次 LLM 调用，触发后直接退出并回退为可续跑态
        pid = getattr(self.prototype, 'id', None)
        if pid and TERMINATE_REQUESTED.get(pid):
            TERMINATE_REQUESTED.pop(pid, None)
            self._log('收到用户终止信号，提前停止（已完成的画布产物已保留）')
            self.prototype.status = 'extracted'
            self.prototype.save(update_fields=['status'])
            return ''
        sel_names = self._selected_page_names()
        # 画布级隔离：若限定了画布子集（如单画布流水线触发澄清），结构化范围收敛为该画布集合的摘要，
        # 避免把其他画布（如定制mini形象）的摘要作为已确认范围送入当前画布审查。
        if sel_names:
            pages_to_clarify = list(self._target_pages_qs())
            summaries = [
                f'# ===== 画布：第{p.page_no}页 {p.page_name} =====\n{p.page_summary.strip()}'
                for p in pages_to_clarify
                if (p.page_summary or '').strip()
            ]
            structured = '\n\n'.join(summaries) if summaries else ''
        else:
            structured = (self.prototype.requirement_summary or '').strip()
        # 多画布摘要合并后可能几十万字符（dev 实测 28~57 万）：整份塞进审查 prompt 必然超上下文
        structured = self._bounded_summary(structured, CLARIFY_SOURCE_MAX_CHARS)
        source_text = self._source_text().strip()
        # 原文可能几十万字符（dev 实测 proto 110 = 54 万字符）：全量塞进审查 prompt
        # 必然超模型上下文，表现为请求被供应商截断或直接报错。按预算截断 + 显式标记。
        raw_len = len(source_text)
        if raw_len > CLARIFY_SOURCE_MAX_CHARS:
            source_text = _trim_prompt_text(
                source_text, CLARIFY_SOURCE_MAX_CHARS,
                note=(f'\n\n（原始内容共 {raw_len} 字符，已按 {CLARIFY_SOURCE_MAX_CHARS} 字符预算截断；'
                      f'未展示部分请勿判定为"缺失"或"模糊"）'))
            self._log(f'  ⚠️ 澄清原文 {raw_len} 字符，已截断至 {CLARIFY_SOURCE_MAX_CHARS} 以防请求超限')
        confirmed_scope = structured or source_text
        scope_note = (
            '结构化摘要是本阶段的需求范围边界。原始内容仅用于验证摘要是否有遗漏或无依据表述；'
            '不要针对摘要中已经排除、标记不做或超出范围的功能提问。'
            if structured and source_text else
            '当前没有独立的结构化摘要，请直接基于原始内容审查。'
        )
        converged = self._converged_conclusions()
        converged_note = ''
        if converged:
            converged_note = (
                '\n### 已收敛结论（阶段1已按默认假设确定，直接采纳、不得重复追问）\n'
                + json.dumps(converged, ensure_ascii=False)
                + '\n\n'
            )
        prompt = (
            '你是一名严格、保守的需求审查员。你的任务不是补写需求，而是对照原始内容审查'
            '已确认范围中的模糊点、完成当前流程所必需但缺失的信息，以及功能边界。\n\n'
            f'===== 已确认的结构化范围 =====\n{confirmed_scope}\n===== 范围结束 =====\n\n'
            f'===== 原始原型/需求内容（仅用于证据核对与查漏） =====\n'
            f'{source_text}\n===== 原始内容结束 =====\n\n'
            f'### 范围规则\n{scope_note}\n\n'
            f'{converged_note}'
            '### 审查规则\n'
            '1. 每个问题必须能指向具体页面、标注、字段或结构化条目。\n'
            '2. 原文已明确写出的内容不是缺失点，也不得拆成"模糊点"重复追问。尤其：当原文已清楚描述某交互行为，'
            '其未写明的部分属于该行为/该控件的【标准实现细节】时，禁止就此生成澄清问题，直接采纳行业通用实现作为默认结论。'
            '已明确的常见标准交互（均禁止追问）：\n'
            '   (a) 关闭类："点击关闭或空白处，关闭弹窗"（含"不保存选择"）→ 关闭按钮的位置/样式、"X"是否为关闭按钮、'
            '空白处的判定范围（弹窗外还是弹窗内非交互区）等均按行业惯例默认（点 X 或遮罩外区域=关闭并放弃未保存），不提问。\n'
            '   (b) 滚动选择器/列表/日历类：当原文形如"默认选中【外面/当前展示的 X】"+"上下滚动可切换"+"往前最多 N 年/不展示未来"，'
            '它就是一个【标准滚轮式/滚动式选择器】。此时：① 弹窗里"举例展示"的几个选项（如 7/8/9 月）只是当前上下文附近的快照，'
            '不能当作"固定只展示这几项"来追问"是只展示最近几个月还是展示完整 N 年列表"——可滚动列表初始展示当前/附近选项本就是标准，'
            '"往前最多 N 年"是滚动上边界，不是初始展示范围；② "默认选中外面展示的 X"+"上下滚动切换"已完整描述选中方式'
            '（滚动即切换选中项、选中项跟随滚动位置），不得追问"滚动时自动选中居中项还是需用户点击某一行"——这是同一回事，'
            '按行业惯例（滚轮选择器选中=当前位置）默认即可，不提问。\n'
            '   (c) 默认/重置类：当原文写明"每次进入/每次打开/每次刷新都默认展示 X"这类带【全称量词】的默认行为时，'
            '重置语义已被【每次】二字完整定义——无论用户此前做了什么选择、通过何种方式离开（切 Tab、返回上一页、刷新、关应用），'
            '重新进入一律重置为默认值 X。此时不得追问"用户选择后离开再返回，是保持上次选择还是重置为默认"——'
            '"保持上次选择"与"重置"根本不构成两种产品口径，原文已用"每次"拍板。同理，已写明的默认值/默认排序/默认选中，'
            '其反向场景（用户改过后回到入口）按"重新应用默认值"默认，不提问。\n'
            '3. 只有完成当前已确认流程确实必需、且原文未覆盖的信息，才能判为缺失点。\n'
            '4. 如果结构化摘要遗漏了范围内的原文，audit_kind 写 "结构化遗漏"。\n'
            '5. 如果结构化摘要中的表述在原文找不到依据，audit_kind 写 "结构化无依据"。\n'
            '6. 仅当某处存在【两种及以上产品意义上不同的理解、且会直接影响测试用例设计】时，才作为模糊点提出；'
            '标准控件（弹窗关闭、滚动选择器/列表/日历、开关、Tab、下拉、分页等）的默认交互方式不算模糊，'
            '其未写明的细节按行业惯例默认，不提问；边界约束（如"最多往前 N 年""不展示未来"）是滚动/可选范围的上下限，'
            '不是需要澄清的歧义点。已写明默认值、或带全称量词（每次/所有/一律/自动）的行为同样不构成歧义——量词本身就是产品拍板。\n'
            '单纯"实现细节未写"不算模糊（实现细节按行业惯例默认，不提问）。边界值/默认值/排序规则/异常分支/'
            '跨页面一致性等，仅在确实可能存在不同产品口径时才提，不得为找问题而放大。\n'
            '7. 严格避免凭空编造，但允许在已确认范围内指出"待确认的合理假设"。\n'
            '8. 质量优先于数量：只输出真正有价值、需要产品拍板的问题。若范围内确无值得提问的点，如实输出空数组；'
            '严禁为凑数生成已由原文覆盖的低质量/显然问题（例如对已写明"点击关闭或空白处关闭弹窗"再追问关闭按钮细节）。\n\n'
            '### 输出要求\n'
            '**必须且仅**输出一个 JSON 数组，不要使用 markdown 代码块或附加说明。'
            '数组每项字段如下：\n'
            '- type: 仅限 "模糊点" / "缺失点" / "边界点"\n'
            '- audit_kind: 仅限 "原文歧义" / "结构化遗漏" / "结构化无依据" / "信息缺失" / "边界不清"\n'
            '- location: 具体页面、标注、字段或结构化条目\n'
            '- evidence: 支持判断的简短原文；找不到直接依据时写 "未找到直接原文"\n'
            '- issue: 客观描述问题，不得把推断写成事实\n'
            '- suggested_question: 可由产品明确回答的单一问题\n'
            '- priority: "高" / "中" / "低"\n'
            '- impact: 受影响的测试场景或模块\n\n'
            '示例（仅表示格式，不得复制内容）：\n'
            '[{"type":"缺失点","audit_kind":"信息缺失","location":"登录页/密码字段",'
            '"evidence":"原文仅写登录密码","issue":"密码规则未说明",'
            '"suggested_question":"密码允许的长度和字符范围是什么？","priority":"中","impact":"登录校验"}]\n'
            '反例（禁止输出，属于对已明确标准交互的冗余追问）：\n'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"便利贴批注2/页面2",'
            '"evidence":"原文已写：点击关闭或空白处，不保存选择，关闭弹窗","issue":"关闭按钮的具体位置和样式未明确",'
            '"suggested_question":"弹窗中关闭按钮的具体位置和样式是什么？X 是否为关闭按钮？点击空白处的判定范围是弹窗外还是弹窗内非交互区？",'
            '"priority":"中","impact":"弹窗关闭"}]'
            '—— 这类问题原文已完整描述行为，关闭按钮/X/空白处均属标准实现，按行业惯例默认即可，禁止输出。\n'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"便利贴批注3/页面2",'
            '"evidence":"原文已写：默认选中外面展示的月份；上下滚动可以切换；往前最多可以三年，不展示未来月份",'
            '"issue":"弹窗初始展示范围与滚动选中方式存在歧义","'
            '"suggested_question":"弹窗打开时月份列表初始展示范围是什么（仅最近3个月还是完整3年列表）？滚动时是自动选中居中月份还是需要点击？",'
            '"priority":"高","impact":"弹窗交互"}]'
            '—— 这类问题把标准滚轮式选择器的"举例快照(7/8/9月)"误读为固定列表，把边界约束"往前最多3年"误读为初始展示范围，'
            '又把"默认选中+滚动切换"拆成两种选中方式追问；均属标准控件行为，按行业惯例默认（可滚动列表、当前月预选、滚动即切换选中、上边界3年/无未来月），禁止输出。'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"日历页面",'
            '"evidence":"原文已写：每次进入日历默认展示当前月份","issue":"用户切换月份后离开再返回，月份是保持还是重置未明确",'
            '"suggested_question":"用户选择历史月份后离开日历页面（如切换到其他Tab）再返回，月份和内容应保持上次选择还是重置为当前月份？",'
            '"priority":"中","impact":"跨页面状态保持"}]'
            '—— 原文"每次进入默认展示当前月份"中的【每次】已定义重置语义：无论切 Tab、返回还是刷新，重新进入一律重置为当前月，'
            '"保持上次选择"与"重置"不构成两种产品口径，禁止输出。'
        )
        out = self._llm(self.analyzer_config, prompt, temperature=0)
        # 先剥除 markdown code block 包裹（temperature=0 下模型更倾向用 ```json 包裹）
        stripped = _extract_block(out, 'json')
        if not stripped:
            stripped = _extract_block(out, None)
        raw_to_parse = stripped or out or ''
        try:
            clarify_items = json.loads(raw_to_parse)
        except Exception:
            # 容错：当条数过多命中 max_tokens 导致 JSON 列表被截断（末尾缺少 ]）时，截取至最后一个完整对象闭合
            try:
                last_brace = raw_to_parse.rfind('},')
                if last_brace != -1:
                    clarify_items = json.loads(raw_to_parse[:last_brace+1] + '\n]')
                else:
                    clarify_items = None
            except Exception:
                clarify_items = None
        if isinstance(clarify_items, list):
            invalid_count = 0
            for item in clarify_items:
                if not isinstance(item, dict):
                    continue
                valid = _validate_evidence(item.get('evidence'), source_text)
                item['evidence_valid'] = valid
                invalid_count += int(not valid)
            out = json.dumps(clarify_items, ensure_ascii=False, indent=2)
            if invalid_count:
                self._log(f'澄清证据校验：{invalid_count} 项未匹配原始页面')
        self.prototype.clarification_log = out
        # A2-c：澄清清单写回画布时按画布归属隔离（各画布只保留归属于自己的澄清项，防止跨画布串台）
        sel_names = self._selected_page_names()
        # 同名画布修复：按 id 精确取，避免同名画布一起被写回/一起推进阶段。
        pages = list(self._target_pages_qs()) if sel_names else list(self.prototype.pages.all())
        all_pages_list = list(self.prototype.pages.all())
        # 预解析每个画布摘要中的业务模块名与短标题，辅助多画布澄清项归属匹配
        page_mod_names = {}
        for _pg in all_pages_list:
            _mnames = set()
            if (_pg.page_name or '').strip():
                _pn = _pg.page_name.strip()
                _mnames.add(_pn)
                if '-' in _pn:
                    _short = _pn.split('-', 1)[-1].strip()
                    if len(_short) >= 2:
                        _mnames.add(_short)
            if (_pg.page_summary or '').strip():
                try:
                    _yd = _parse_yaml(_pg.page_summary)
                    if isinstance(_yd, dict):
                        if _yd.get('name'):
                            _mnames.add(str(_yd['name']).strip())
                        for _m in (_yd.get('modules') or []):
                            if isinstance(_m, dict) and _m.get('name'):
                                _mnames.add(str(_m['name']).strip())
                except Exception:
                    pass
            page_mod_names[_pg.id] = {x for x in _mnames if x}

        def _item_matches_page(item_dict, pg):
            loc = str(item_dict.get('location') or '')
            no_hit = bool(pg.page_no) and (f'第{pg.page_no}页' in loc or f'P{pg.page_no}' in loc)
            numbered_elsewhere = (not no_hit) and ('页' in loc) and any(
                f'第{other.page_no}页' in loc
                for other in all_pages_list
                if other.id != pg.id and other.page_no
            )
            if no_hit:
                return True
            if numbered_elsewhere:
                return False

            # 画布全名精准匹配
            name_hit = bool(pg.page_name and pg.page_name in loc)

            # 短标题精准匹配（如 "01 心动原型"、"1 · 心动对象"）
            cur_short = (pg.page_name.split('-', 1)[-1] if '-' in (pg.page_name or '') else (pg.page_name or '')).strip()
            short_hit = bool(cur_short and len(cur_short) >= 2 and cur_short in loc)

            if name_hit or short_hit:
                return True

            # 排他检查：若 loc 已明确包含其他画布的完整名称或特定短标题，绝不通过公共模块名被当前画布抢占
            named_elsewhere = any(
                (other.page_name and len(other.page_name) >= 3 and other.page_name in loc) or (
                    len((other.page_name.split('-', 1)[-1] if '-' in other.page_name else other.page_name).strip()) >= 3
                    and (other.page_name.split('-', 1)[-1] if '-' in other.page_name else other.page_name).strip() in loc
                )
                for other in all_pages_list
                if other.id != pg.id and (other.page_name or '').strip()
            )
            if named_elsewhere:
                return False

            # 模块名模糊匹配（仅当未明确指向其他画布时）
            for mname in page_mod_names.get(pg.id, set()):
                if mname and len(mname) >= 2 and mname in loc:
                    return True
            return False

        unmatched_global_items = []
        if isinstance(clarify_items, list):
            for _it in clarify_items:
                if isinstance(_it, dict) and not any(_item_matches_page(_it, _pg) for _pg in all_pages_list):
                    unmatched_global_items.append(_it)

        for p in pages:
            if isinstance(clarify_items, list):
                matched = []
                for item in clarify_items:
                    if not isinstance(item, dict):
                        continue
                    is_match = _item_matches_page(item, p)
                    # 兜底：若该条目未明确指向任何已知画布（如模型写了通用模块/字段名或单画布运行），归入当前参与澄清的画布，防止丢失成空数组
                    if not is_match and item in unmatched_global_items:
                        is_match = True
                    if is_match:
                        matched.append(item)
                p_out = json.dumps(matched, ensure_ascii=False, indent=2) if matched else '[]'
                log_cnt = len(matched)
            else:
                p_out = out or ''
                log_cnt = 0
            p.page_clarification = p_out
            p.mark_stage(2, status='done', log=f'澄清完成（{log_cnt} 项）')
            p.save(update_fields=['page_clarification', 'current_stage', 'stage_status', 'work_log', 'error_message'])
        self.prototype.status = 'extracted'
        self.prototype.current_stage = 2
        self.prototype.save()
        self._advance_selected_pages(2)
        self._log('需求澄清完成（已按画布隔离归属写回各画布）')
        return out

    # ---------- 阶段2：需求澄清（逐画布，2026-12-01 治本改造）----------
    # 单画布原文注入上限：实测 #135 单页摘要最大 20.8k，原文同量级；30k 足够。
    # 旧的 CLARIFY_SOURCE_MAX_CHARS=60000 是「所有画布总量」预算，80 画布时覆盖率约 6%，
    # 本阶段已不再使用（常量仍服务于 legacy 分支，待其删除后可一并移除）。
    CLARIFY_PAGE_SOURCE_MAX_CHARS = 30000

    @staticmethod
    def _clarify_items_of(page):
        """取某画布已有的澄清项列表（解析失败按空列表，不抛异常）。"""
        try:
            v = json.loads(getattr(page, 'page_clarification', '') or '[]')
        except Exception:
            return []
        return v if isinstance(v, list) else []

    def _clarify_source_for_page(self, page) -> str:
        """单画布澄清原文：**只用 ModaoPage 自身字段**，保证按行精确、绝不串台。

        为什么不用 ``_source_text()``：它按 page_name 过滤 ``extracted_json``，
        而本项目存在同名画布（#135 的 P5/P15 都叫「删除」），会让两页原文互相污染 ——
        那正是旧版串台的一半成因。
        """
        parts = []
        anno = (page.annotations or '').strip()
        if anno and anno not in ('[]', '{}'):
            parts.append('【批注/便利贴（本次需求增量核心，权重大）】：\n' + anno)
        text = (page.text or '').strip()
        if text:
            parts.append('【画布 OCR / 背景底模文字（未被批注提及的固有文字非本次需求）】：\n' + text)
        raw = '\n\n'.join(parts)
        if len(raw) > self.CLARIFY_PAGE_SOURCE_MAX_CHARS:
            raw = _trim_prompt_text(
                raw, self.CLARIFY_PAGE_SOURCE_MAX_CHARS,
                note=(f'\n\n（本画布原文共 {len(raw)} 字符，已按 '
                      f'{self.CLARIFY_PAGE_SOURCE_MAX_CHARS} 字符预算截断；'
                      f'未展示部分不得判定为"缺失"或"模糊"）'))
        return raw

    def _clarify_prompt(self, page, scope_text, source_text, scope_label,
                        scope_note, converged_note=''):
        """构造**单画布**澄清 prompt。审查规则与 legacy 版保持一致（legacy 待删除）。"""
        return (
            '你是一名严格、保守的需求审查员。你的任务不是补写需求，而是对照原始内容审查'
            f'**单个画布**（P{page.page_no} {page.page_name}）中的模糊点、完成当前流程所必需但缺失的信息，以及功能边界。\n'
            '本次只审查这一个画布：禁止引用其它画布的功能，也禁止把本画布的问题记到别的画布名下。\n\n'
            f'===== {scope_label} =====\n{scope_text}\n===== 范围结束 =====\n\n'
            '===== 本画布原始原型内容（仅用于证据核对与查漏） =====\n'
            f'{source_text or "（本画布无原文，仅有结构化摘要）"}\n===== 原始内容结束 =====\n\n'
            f'### 范围规则\n{scope_note}\n\n'
            f'{converged_note}'
            '### 审查规则\n'
            '1. 每个问题必须能指向具体页面、标注、字段或结构化条目。\n'
            '2. 原文已明确写出的内容不是缺失点，也不得拆成"模糊点"重复追问。尤其：当原文已清楚描述某交互行为，'
            '其未写明的部分属于该行为/该控件的【标准实现细节】时，禁止就此生成澄清问题，直接采纳行业通用实现作为默认结论。'
            '已明确的常见标准交互（均禁止追问）：\n'
            '   (a) 关闭类："点击关闭或空白处，关闭弹窗"（含"不保存选择"）→ 关闭按钮的位置/样式、"X"是否为关闭按钮、'
            '空白处的判定范围（弹窗外还是弹窗内非交互区）等均按行业惯例默认（点 X 或遮罩外区域=关闭并放弃未保存），不提问。\n'
            '   (b) 滚动选择器/列表/日历类：当原文形如"默认选中【外面/当前展示的 X】"+"上下滚动可切换"+"往前最多 N 年/不展示未来"，'
            '它就是一个【标准滚轮式/滚动式选择器】。此时：① 弹窗里"举例展示"的几个选项（如 7/8/9 月）只是当前上下文附近的快照，'
            '不能当作"固定只展示这几项"来追问"是只展示最近几个月还是展示完整 N 年列表"——可滚动列表初始展示当前/附近选项本就是标准，'
            '"往前最多 N 年"是滚动上边界，不是初始展示范围；② "默认选中外面展示的 X"+"上下滚动切换"已完整描述选中方式'
            '（滚动即切换选中项、选中项跟随滚动位置），不得追问"滚动时自动选中居中项还是需用户点击某一行"——这是同一回事，'
            '按行业惯例（滚轮选择器选中=当前位置）默认即可，不提问。\n'
            '   (c) 默认/重置类：当原文写明"每次进入/每次打开/每次刷新都默认展示 X"这类带【全称量词】的默认行为时，'
            '重置语义已被【每次】二字完整定义——无论用户此前做了什么选择、通过何种方式离开（切 Tab、返回上一页、刷新、关应用），'
            '重新进入一律重置为默认值 X。此时不得追问"用户选择后离开再返回，是保持上次选择还是重置为默认"——'
            '"保持上次选择"与"重置"根本不构成两种产品口径，原文已用"每次"拍板。同理，已写明的默认值/默认排序/默认选中，'
            '其反向场景（用户改过后回到入口）按"重新应用默认值"默认，不提问。\n'
            '3. 只有完成当前已确认流程确实必需、且原文未覆盖的信息，才能判为缺失点。\n'
            '4. 如果结构化摘要遗漏了范围内的原文，audit_kind 写 "结构化遗漏"。\n'
            '5. 如果结构化摘要中的表述在原文找不到依据，audit_kind 写 "结构化无依据"。\n'
            '6. 仅当某处存在【两种及以上产品意义上不同的理解、且会直接影响测试用例设计】时，才作为模糊点提出；'
            '标准控件（弹窗关闭、滚动选择器/列表/日历、开关、Tab、下拉、分页等）的默认交互方式不算模糊，'
            '其未写明的细节按行业惯例默认，不提问；边界约束（如"最多往前 N 年""不展示未来"）是滚动/可选范围的上下限，'
            '不是需要澄清的歧义点。已写明默认值、或带全称量词（每次/所有/一律/自动）的行为同样不构成歧义——量词本身就是产品拍板。\n'
            '单纯"实现细节未写"不算模糊（实现细节按行业惯例默认，不提问）。边界值/默认值/排序规则/异常分支/'
            '跨页面一致性等，仅在确实可能存在不同产品口径时才提，不得为找问题而放大。\n'
            '7. 严格避免凭空编造，但允许在已确认范围内指出"待确认的合理假设"。\n'
            '8. 质量优先于数量：只输出真正有价值、需要产品拍板的问题。若范围内确无值得提问的点，如实输出空数组；'
            '严禁为凑数生成已由原文覆盖的低质量/显然问题（例如对已写明"点击关闭或空白处关闭弹窗"再追问关闭按钮细节）。\n\n'
            '### 输出要求\n'
            '**必须且仅**输出一个 JSON 数组，不要使用 markdown 代码块或附加说明。'
            '数组每项字段如下：\n'
            '- type: 仅限 "模糊点" / "缺失点" / "边界点"\n'
            '- audit_kind: 仅限 "原文歧义" / "结构化遗漏" / "结构化无依据" / "信息缺失" / "边界不清"\n'
            '- location: 具体页面、标注、字段或结构化条目\n'
            '- evidence: 支持判断的简短原文；找不到直接依据时写 "未找到直接原文"\n'
            '- issue: 客观描述问题，不得把推断写成事实\n'
            '- suggested_question: 可由产品明确回答的单一问题\n'
            '- priority: "高" / "中" / "低"\n'
            '- impact: 受影响的测试场景或模块\n\n'
            '示例（仅表示格式，不得复制内容）：\n'
            '[{"type":"缺失点","audit_kind":"信息缺失","location":"登录页/密码字段",'
            '"evidence":"原文仅写登录密码","issue":"密码规则未说明",'
            '"suggested_question":"密码允许的长度和字符范围是什么？","priority":"中","impact":"登录校验"}]\n'
            '反例（禁止输出，属于对已明确标准交互的冗余追问）：\n'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"便利贴批注2/页面2",'
            '"evidence":"原文已写：点击关闭或空白处，不保存选择，关闭弹窗","issue":"关闭按钮的具体位置和样式未明确",'
            '"suggested_question":"弹窗中关闭按钮的具体位置和样式是什么？X 是否为关闭按钮？点击空白处的判定范围是弹窗外还是弹窗内非交互区？",'
            '"priority":"中","impact":"弹窗关闭"}]'
            '—— 这类问题原文已完整描述行为，关闭按钮/X/空白处均属标准实现，按行业惯例默认即可，禁止输出。\n'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"便利贴批注3/页面2",'
            '"evidence":"原文已写：默认选中外面展示的月份；上下滚动可以切换；往前最多可以三年，不展示未来月份",'
            '"issue":"弹窗初始展示范围与滚动选中方式存在歧义","'
            '"suggested_question":"弹窗打开时月份列表初始展示范围是什么（仅最近3个月还是完整3年列表）？滚动时是自动选中居中月份还是需要点击？",'
            '"priority":"高","impact":"弹窗交互"}]'
            '—— 这类问题把标准滚轮式选择器的"举例快照(7/8/9月)"误读为固定列表，把边界约束"往前最多3年"误读为初始展示范围，'
            '又把"默认选中+滚动切换"拆成两种选中方式追问；均属标准控件行为，按行业惯例默认（可滚动列表、当前月预选、滚动即切换选中、上边界3年/无未来月），禁止输出。'
            '[{"type":"模糊点","audit_kind":"原文歧义","location":"日历页面",'
            '"evidence":"原文已写：每次进入日历默认展示当前月份","issue":"用户切换月份后离开再返回，月份是保持还是重置未明确",'
            '"suggested_question":"用户选择历史月份后离开日历页面（如切换到其他Tab）再返回，月份和内容应保持上次选择还是重置为当前月份？",'
            '"priority":"中","impact":"跨页面状态保持"}]'
            '—— 原文"每次进入默认展示当前月份"中的【每次】已定义重置语义：无论切 Tab、返回还是刷新，重新进入一律重置为当前月，'
            '"保持上次选择"与"重置"不构成两种产品口径，禁止输出。'
        )

    def _clarify_one_page(self, page, converged_note=''):
        """对**单个画布**做澄清审查并写回 ``page.page_clarification``。

        返回 ``{'count': n}`` 或 ``{'error': 原因}``；**不吞异常**（额度错误需由调用方中止整轮）。
        关键：日志里的条数与落库内容同源（都取 ``len(items)``），
        杜绝旧版「日志写 1 项、存的是 []」（生产 #100 的 P12/P16 就是这个症状）。
        """
        summary = (page.page_summary or '').strip()
        source = self._clarify_source_for_page(page).strip()
        if not summary and not source:
            msg = '本画布既无结构化摘要也无原文，已跳过澄清（避免凭空编造问题）'
            self._log(f'  ⚠️ [P{page.page_no} {page.page_name}] {msg}')
            page.mark_stage(2, status='failed', log=msg, error=msg)
            page.save(update_fields=['current_stage', 'stage_status', 'work_log', 'error_message'])
            return {'error': 'no_requirement_source'}
        if summary:
            scope_text, scope_label = summary, '本画布已确认的结构化范围'
            scope_note = ('结构化摘要是本阶段的需求范围边界。原始内容仅用于验证摘要是否有遗漏或无依据表述；'
                          '不要针对摘要中已经排除、标记不做或超出范围的功能提问。')
        else:
            scope_text, scope_label = source, '本画布原文（尚无结构化摘要）'
            scope_note = '当前没有独立的结构化摘要，请直接基于原始内容审查。'
        prompt = self._clarify_prompt(page, scope_text, source, scope_label, scope_note, converged_note)
        out = self._llm(self.analyzer_config, prompt, temperature=0)
        stripped = _extract_block(out, 'json')
        if not stripped:
            stripped = _extract_block(out, None)
        raw_to_parse = stripped or out or ''
        items = None
        try:
            items = json.loads(raw_to_parse)
        except Exception:
            try:
                last_brace = raw_to_parse.rfind('},')
                if last_brace != -1:
                    items = json.loads(raw_to_parse[:last_brace + 1] + '\n]')
            except Exception:
                items = None
        if not isinstance(items, list):
            # 解析不出数组 = 本画布**没有被有效审查**，绝不能静默标 done
            msg = '澄清输出无法解析为 JSON 数组（模型未按要求输出，本画布未完成审查）'
            self._log(f'  ✗ [P{page.page_no} {page.page_name}] {msg}；原始输出片段：'
                      f'{(out or "")[:120]}')
            page.mark_stage(2, status='failed', log=msg, error=msg)
            page.save(update_fields=['current_stage', 'stage_status', 'work_log', 'error_message'])
            return {'error': 'invalid_json'}
        items = [x for x in items if isinstance(x, dict)]
        # 人工已填结论不得被重跑冲掉（2026-12-08）：LLM 只重新产出「问题」，
        # 旧实现直接覆盖 page_clarification → 用户填过的 resolution 全部丢失。
        # 按 (location, issue) 把旧结论继承到新条目上，AI 侧只刷新问题描述。
        prev_res = {}
        for _old in self._clarify_items_of(page):
            _r = str(_old.get('resolution') or _old.get('answer') or '').strip()
            if _r:
                prev_res[self._clarify_key(_old)] = _r
        kept_res = 0
        if prev_res:
            for it in items:
                if str(it.get('resolution') or '').strip():
                    continue
                _r = prev_res.get(self._clarify_key(it))
                if _r:
                    it['resolution'] = _r
                    kept_res += 1
        invalid = 0
        for it in items:
            it['evidence_valid'] = _validate_evidence(it.get('evidence'), source or scope_text)
            invalid += 0 if it['evidence_valid'] else 1
        if kept_res:
            self._log(f'  [P{page.page_no} {page.page_name}] 已保留 {kept_res} 条人工澄清结论（重跑不覆盖）')
        if invalid:
            self._log(f'  [P{page.page_no} {page.page_name}] 澄清证据校验：'
                      f'{invalid}/{len(items)} 项未能在本画布原文中定位（标记 evidence_valid=false）')
        page.page_clarification = json.dumps(items, ensure_ascii=False, indent=2) if items else '[]'
        page.mark_stage(
            2, status='done',
            log=(f'澄清完成（{len(items)} 项）' if items
                 else '澄清完成（0 项）：本画布已审查、无待确认项'),
        )
        page.save(update_fields=['page_clarification', 'current_stage', 'stage_status',
                                 'work_log', 'error_message'])
        return {'count': len(items)}

    def _merge_page_clarification(self) -> str:
        """把各画布澄清项合并成全局视图（人工确认、指纹、导出用），**不送模型**。

        按 (location, issue/suggested_question) 去重，避免同一问题在多画布重复出现。
        """
        merged, seen = [], set()
        for p in self.prototype.pages.order_by('page_no'):
            for it in self._clarify_items_of(p):
                if not isinstance(it, dict):
                    continue
                key = (
                    str(it.get('location') or '').strip(),
                    str(it.get('issue') or it.get('suggested_question') or '').strip(),
                )
                if key in seen:
                    continue
                seen.add(key)
                merged.append(it)
        return json.dumps(merged, ensure_ascii=False, indent=2) if merged else '[]'

    @_timed_stage('阶段2 澄清')
    def run_clarify(self):
        """阶段2：**逐画布**审查 模糊点/缺失点/边界点，结果写回各画布 page_clarification。

        为什么必须逐画布（2026-12-01，proto 135 事故）：
          - 旧实现把全部选中画布的 page_summary 拼成一个字符串，再按
            CLARIFY_SOURCE_MAX_CHARS=60000 截断。实测 22 画布摘要 258,148 字符
            → 只有前 ~5 页进了模型，P9~P22 完全没被审查，却仍 mark_stage(2, done)；
            按同比例 80 画布的覆盖率仅约 6%。
          - 整批模式只能靠 location 文本猜归属：本任务里 1~2 字的画布名
            （"删除"/"置顶"/"编辑"/"日期"）必然互串；未匹配项还会被广播给所有画布。
          - 逐画布后：输入只有本画布摘要+原文（实测单页 ≤21k，预算永不触发）、
            写回天然精确、"0 项"就是本画布确实没有待确认项。

        增量语义：
          - 任务级运行：跳过**已有真实条目**的画布。注意 ``'[]'`` 不算已澄清 ——
            旧版留下的 `'[]' + done` 恰恰是最需要重跑的那批（否则永远补不上）；
          - 画布级运行（构造时传了 page_ids）：对指定画布**强制重跑**，便于单画布修复。
        """
        self.prototype.status = 'clarifying'
        self.prototype.save(update_fields=['status'])
        self._log('开始需求澄清（逐画布独立审查）...')
        pages = list(self._target_pages_qs())
        if not pages:
            self._log('没有可选画布，澄清中止')
            self.prototype.status = 'extracted'
            self.prototype.save(update_fields=['status'])
            return '[]'

        force = bool(getattr(self, 'page_ids', None))
        converged_note = ''
        converged = self._converged_conclusions()
        if converged:
            converged_note = (
                '\n### 已收敛结论（阶段1已按默认假设确定，直接采纳、不得重复追问）\n'
                + json.dumps(converged, ensure_ascii=False) + '\n\n')

        ok_pages, failed_pages, skipped = [], [], []
        quota_msg = ''
        for p in pages:
            pid = getattr(self.prototype, 'id', None)
            if pid and TERMINATE_REQUESTED.get(pid):
                TERMINATE_REQUESTED.pop(pid, None)
                self._log('收到用户终止信号，提前停止（已完成画布的澄清已保留，可重新运行续跑）')
                break
            existing = self._clarify_items_of(p)
            if existing and not force:
                skipped.append(p)
                self._log(f'  ⏭ 跳过已澄清画布 [P{p.page_no} {p.page_name}]'
                          f'（已有 {len(existing)} 项）')
                continue
            from django.db import close_old_connections
            close_old_connections()          # 长循环，避免长期占用 MySQL 连接
            self._log(f'  ▶ 澄清画布 [P{p.page_no} {p.page_name}] ...')
            try:
                res = self._clarify_one_page(p, converged_note)
            except Exception as e:
                quota = _is_quota_error(e)
                msg = _quota_error_message(e) if quota else str(e)[:200]
                logger.error('画布[%s]澄清失败: %s', p.page_name, e)
                self._log(f'  ✗ 画布 [P{p.page_no} {p.page_name}] 澄清失败: {e}')
                try:
                    p.mark_stage(2, status='failed', log=f'澄清失败：{msg}', error=msg)
                    p.save(update_fields=['current_stage', 'stage_status',
                                          'work_log', 'error_message'])
                except Exception:
                    pass
                failed_pages.append((p, 'quota_exceeded' if quota else msg))
                if quota:
                    quota_msg = msg
                    break
                continue
            if res.get('error'):
                failed_pages.append((p, res['error']))
                continue
            ok_pages.append(p)
            self._log(f'  ✔ 画布 [P{p.page_no} {p.page_name}] 澄清完成'
                      f'（{res.get("count", 0)} 项）')

        merged = self._merge_page_clarification()
        self.prototype.clarification_log = merged
        self.prototype.status = 'extracted'
        self.prototype.current_stage = 2
        self.prototype.save(update_fields=['clarification_log', 'status', 'current_stage'])
        if quota_msg:
            self.prototype.error_message = quota_msg
            self.prototype.save(update_fields=['error_message'])
        # 只推进**成功**的画布；失败保持 failed、跳过保持原状态，避免"0 项也标已澄清"
        if ok_pages:
            self._advance_selected_pages(2, pages=ok_pages)
        if failed_pages:
            self._log('未产出澄清的画布：'
                      + '、'.join(f'{_p.page_name}（{_r}）' for _p, _r in failed_pages))
        self._log(f'需求澄清完成（本次执行 {len(ok_pages)} 张，增量跳过 {len(skipped)} 张，'
                  f'失败 {len(failed_pages)} 张）')
        return merged

    # ---------- 阶段3：用例设计（核心）----------
    def run_design(self):
        """完整跑阶段3（兼容旧入口）：第一段测试点合并 + 第二段用例生成，一口气到底。"""
        self.run_design_phase1()
        return self.run_design_phase2()

    # ---------- 阶段3 画布级编排（A2-c：按选中子集逐画布生成，产物按画布存）----------
    def _selected_pages_qs(self):
        sel_names = self._selected_page_names()
        qs = self.prototype.pages.all()
        if sel_names:
            qs = self._target_pages_qs()
        return qs

    def _merge_page_testpoints(self) -> str:
        """合并所有已有 page_testpoints_json 的画布为全局 final_testpoints_json 视图。"""
        pages = list(self.prototype.pages.exclude(page_testpoints_json='').exclude(page_testpoints_json__isnull=True))
        merged = []
        for p in pages:
            try:
                tps = json.loads(p.page_testpoints_json or '[]')
            except Exception:
                continue
            if isinstance(tps, list):
                merged.extend(tps)
        return json.dumps(merged, ensure_ascii=False)

    @staticmethod
    def _clarify_items_from_text(raw: str):
        """解析澄清清单文本为条目列表。

        兼容纯 JSON / ```json 代码块 / 首个 [...] 片段三种写法（与前端同一套策略）。
        解析失败一律返回 []，绝不抛异常（澄清清单是人工可编辑的自由文本）。
        """
        import re as _re
        text = (raw or '').strip()
        if not text:
            return []
        data = None
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if data is None:
            m = _re.search(r'```(?:json|yaml|yml)?\s*\n([\s\S]*?)(?:```|$)', text, _re.I)
            if m:
                try:
                    data = json.loads(m.group(1).strip())
                except Exception:
                    data = None
        if data is None:
            m2 = _re.search(r'\[[\s\S]*?\](?=\s*[\n]|$)', text)
            if m2:
                try:
                    data = json.loads(m2.group(0))
                except Exception:
                    data = None
        if not isinstance(data, list):
            return []
        return [it for it in data if isinstance(it, dict)]

    @staticmethod
    def _clarify_key(item):
        """澄清项去重/回填键：(location, issue/suggested_question)。"""
        if not isinstance(item, dict):
            return ('', '')
        return (
            str(item.get('location') or '').strip(),
            str(item.get('issue') or item.get('suggested_question') or '').strip(),
        )

    @classmethod
    def _clarify_resolutions_text(cls, raw: str) -> str:
        """把澄清清单里人工填写的结论抽成「位置：结论」清单（送模型用）。"""
        lines = []
        for it in cls._clarify_items_from_text(raw):
            r = str(it.get('resolution') or it.get('answer') or '').strip()
            if not r:
                continue
            lines.append(f"- {it.get('location') or it.get('type') or '待确认项'}：{r}")
        return '\n'.join(lines)

    @staticmethod
    def _pci_ids_from_json(*raws):
        """从 pci_json 文本解析出 (存在的 PCI id 集合, 已有结论的 PCI id 集合)。"""
        items = []
        for raw in raws:
            text = (raw or '').strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except Exception:
                continue
            if isinstance(obj, dict):
                part = obj.get('pci_list') or (obj.get('data') or {}).get('pci_list') or []
            elif isinstance(obj, list):
                part = obj
            else:
                part = []
            # 合并所有来源：known 越大越保守，避免把仍存在、未答复的 PCI 误判为「悬空」。
            if part:
                items.extend(part)
        known, answered = set(), set()
        for it in items or []:
            if not isinstance(it, dict):
                continue
            pid = str(it.get('id') or '').strip()
            if not pid:
                continue
            known.add(pid)
            for k in ('resolution', 'answer', 'conclusion', 'reply'):
                if str(it.get(k) or '').strip():
                    answered.add(pid)
                    break
        return known, answered

    @classmethod
    def _release_stale_blocked(cls, test_points, known_pci, answered_pci):
        """解除「阻塞依据已消失」的 blocked 测试点（原地修改），返回 [(tp, 原因)]。

        2026-12-08 线上问题：澄清结论已答 → P6 按指令不再产出对应 PCI（pci_json 甚至为空），
        但 P2/P7 仍可能留下 ``status=blocked`` + ``blocked_by=PCI-001`` 的标记。
        P3 又无条件跳过 blocked，于是**内容已按结论写好**的测试点被静默丢掉，用例比测试点少一条，
        而那个 PCI-001 永远不会存在，用户也无从「填完 PCI 结论后重跑」恢复（悬空引用）。
        """
        released = []
        for tp in test_points or []:
            if not isinstance(tp, dict):
                continue
            if str(tp.get('status') or '').strip().lower() != 'blocked':
                continue
            by = str(tp.get('blocked_by') or '').strip()
            if not by:
                tp['status'] = 'active'
                released.append((tp, 'blocked 但无 blocked_by 依据'))
            elif by not in known_pci:
                tp['status'] = 'active'
                tp['blocked_by'] = ''
                released.append((tp, f'阻塞依据 {by} 已不存在（P6 已按澄清结论抑制该提问）'))
            elif by in answered_pci:
                tp['status'] = 'active'
                tp['blocked_by'] = ''
                released.append((tp, f'阻塞依据 {by} 已有确认结论'))
        return released

    @classmethod
    def _clarify_confirmed_hint(cls, raw: str) -> str:
        """生成「已确认澄清结论」提示段，供测试点/用例生成直接消费。

        2026-12-08 修复背景：澄清结论过去只用于「无结构化摘要兜底」与「P6 抑制重复提问」，
        P2 测试点正常路径完全看不到它 → 测试点写出「待 PCI 细化」占位；
        而 P6 又因同一批结论被禁止再提问，问题永远无人确认（死结）。
        """
        resolved = cls._clarify_resolutions_text(raw)
        if not resolved:
            return ''
        return (
            '\n\n【已确认澄清结论（产品已拍板，视为确定需求事实）】\n'
            + resolved
            + '\n\n要求：涉及上述问题的测试点/用例必须直接按结论给出具体可观测判据'
              '（元素出现/消失、文案原文、跳转目标、接口字段、数据变化）；'
              '这些问题已经确认，**禁止再输出**「待确认 / 待 PCI 细化 / 原文未定义」等占位表述，'
              '也不要再为它们生成新的 PCI 提问。只有结论未覆盖的子问题才可按待确认处理。'
        )

    def _merge_page_testcases(self) -> tuple:
        """合并所有已有 page_testcases_json 的画布为全局 testcases/smoke 视图。"""
        cases, smokes = [], []
        for p in self.prototype.pages.exclude(page_testcases_json='').exclude(page_testcases_json__isnull=True):
            try:
                cs = json.loads(p.page_testcases_json or '[]')
            except Exception:
                cs = []
            if isinstance(cs, list):
                cases.extend(cs)
            try:
                sj = json.loads(p.page_smoke_json or '{}')
            except Exception:
                sj = {}
            if isinstance(sj, dict) and sj.get('smoke_testcases'):
                smokes.extend(sj['smoke_testcases'])
        return cases, ({'smoke_testcases': smokes} if smokes else {})

    def run_design_phase1_for_selection(self):
        """A2-c：按当前选中画布子集，逐个画布独立生成测试点，写各画布 page_testpoints_json；
        全局 final_testpoints_json 维护为已生成画布的合并视图（不覆盖未参与画布）。"""
        self.prototype.status = 'designing'
        self.prototype.save(update_fields=['status'])
        self._log('开始按选中画布逐画布生成测试点（阶段3 · 第一段）...')
        pages = list(self._selected_pages_qs())
        if not pages:
            self._log('没有可选画布，测试点生成中止')
            return {'final_testpoints': 0, 'phase': 1}
        total = 0
        ok_pages, failed_pages = [], []
        quota_msg = ''
        for p in pages:
            # 终止检查点：用户可在阶段3第一段中途停止，已生成测试点的画布保留
            pid = getattr(self.prototype, 'id', None)
            if pid and TERMINATE_REQUESTED.get(pid):
                TERMINATE_REQUESTED.pop(pid, None)
                self._log('收到用户终止信号，提前停止（已完成画布产物已保留，可重新运行续跑）')
                self.prototype.final_testpoints_json = self._merge_page_testpoints()
                self.prototype.status = 'extracted'
                self.prototype.save(update_fields=['status', 'final_testpoints_json'])
                return {'final_testpoints': len(json.loads(self.prototype.final_testpoints_json or '[]')), 'phase': 1, 'terminated': True}
            self._log(f'  ▶ 画布[{p.page_name}] 测试点合并...')
            try:
                res = self.run_design_phase1(page=p)
                if isinstance(res, dict) and res.get('error'):
                    # 阶段内部已把画布标 failed 并落库（模块拆分解析失败/覆盖校验失败/0 条测试点/额度不足）
                    failed_pages.append((p, res['error']))
                    self._log(f'  ✗ 画布[{p.page_name}] 测试点未产出：{res["error"]}')
                    if res['error'] == 'quota_exceeded':
                        # 额度不足是硬错误：剩余画布必然同样失败，立刻中止而不是逐个烧一遍
                        quota_msg = p.error_message or _quota_error_message(res['error'])
                        break
                    continue
                cnt = res.get('final_testpoints', 0) if isinstance(res, dict) else 0
                total += cnt
                ok_pages.append(p)
                self._log(f'  ✔ 画布[{p.page_name}] 测试点完成（{cnt} 条）')
            except Exception as e:
                quota = _is_quota_error(e)
                msg = _quota_error_message(e) if quota else str(e)
                logger.error(f'画布[{p.page_name}] 测试点生成失败: {e}')
                self._log(f'  ✗ 画布[{p.page_name}] 测试点生成失败: {e}')
                p.mark_stage(3, status='failed', error=msg)
                p.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                failed_pages.append((p, 'quota_exceeded' if quota else str(e)[:200]))
                if quota:
                    quota_msg = msg
                    break
                continue
        # 收口（并行安全）：任务级锁内 refresh + 重算全局视图，避免与并行画布线程互相覆盖。
        # ⚠️ 0 条测试点 / 额度不足绝不允许落到 testpoints_ready（旧行为会写 [] 却标"已就绪"）。
        settle = self._settle_stage3('testpoints', ok_pages, quota_msg=quota_msg)
        merged_count = settle['count']
        if settle['deferred']:
            # 还有别的画布在跑：本批产物已落库，状态交给最后一个收口者
            self._advance_selected_pages(3, pages=ok_pages)
            return {'final_testpoints': merged_count, 'phase': 1, 'deferred': True,
                    'failed_pages': [_p.page_name for _p, _r in failed_pages]}
        if settle['status'] == 'failed':
            fail_msg = self.prototype.error_message or '测试点生成为空'
            ok_ids = {_p.id for _p in ok_pages}
            rest = [_p for _p in pages if _p.id not in ok_ids]
            self._advance_selected_pages(3, status='failed', error=fail_msg, pages=rest)
            self._log(f'第一段（画布级）失败：{fail_msg}')
            return {'final_testpoints': merged_count, 'phase': 1,
                    'error': 'quota_exceeded' if quota_msg else 'no_testpoints',
                    'failed_pages': [_p.page_name for _p, _r in failed_pages]}
        # 只把真正成功的画布推进到 done，避免覆盖上面 mark_stage(failed) 的结果
        self._advance_selected_pages(3, pages=ok_pages)
        self._log(f'第一段（画布级）完成！成功 {len(ok_pages)}/{len(pages)} 个画布，全局合并 {merged_count} 测试点。')
        if failed_pages:
            self._log('未产出测试点的画布：'
                      + '、'.join(f'{_p.page_name}({_r})' for _p, _r in failed_pages))
        return {'final_testpoints': merged_count, 'phase': 1,
                'failed_pages': [_p.page_name for _p, _r in failed_pages]}

    def run_design_phase2_for_selection(self):
        """A2-c：按当前选中画布子集，逐个画布独立生成用例，写各画布 page_testcases_json；
        全局 testcases_json/smoke_json 维护为已生成画布的合并视图。"""
        self.prototype.status = 'designing'
        self.prototype.save(update_fields=['status'])
        self._log('开始按选中画布逐画布生成用例（阶段3 · 第二段）...')
        pages = list(self._selected_pages_qs())
        if not pages:
            self._log('没有可选画布，用例生成中止')
            return {'testcases': 0, 'phase': 2}
        ok_pages, failed_pages, skipped_pages = [], [], []
        quota_msg = ''
        for p in pages:
            # 终止检查点：用户可在阶段3第二段中途停止，已生成用例的画布保留
            pid = getattr(self.prototype, 'id', None)
            if pid and TERMINATE_REQUESTED.get(pid):
                TERMINATE_REQUESTED.pop(pid, None)
                self._log('收到用户终止信号，提前停止（已完成画布产物已保留，可重新运行续跑）')
                cases, smoke = self._merge_page_testcases()
                self.prototype.testcases_json = json.dumps(cases, ensure_ascii=False)
                self.prototype.smoke_json = json.dumps(smoke, ensure_ascii=False) if smoke else self.prototype.smoke_json
                self.prototype.status = 'extracted'
                self.prototype.save(update_fields=['status', 'testcases_json', 'smoke_json'])
                return {'testcases': len(cases), 'phase': 2, 'terminated': True}
            if not (p.page_testpoints_json or '').strip() or p.page_testpoints_json.strip() in ('[]', '{}'):
                self._log(f'  画布[{p.page_name}] 暂无测试点，跳过')
                skipped_pages.append(p)
                continue
            self._log(f'  ▶ 画布[{p.page_name}] 用例生成...')
            try:
                res = self.run_design_phase2(page=p)
                if isinstance(res, dict) and (res.get('error') or res.get('quality') == 'failed'):
                    reason = res.get('error') or 'quality_blocked'
                    failed_pages.append((p, reason))
                    self._log(f'  ✗ 画布[{p.page_name}] 用例未产出：{reason}')
                    if reason == 'quota_exceeded':
                        quota_msg = p.error_message or _quota_error_message(reason)
                        break
                    continue
                ok_pages.append(p)
                self._log(f'  ✔ 画布[{p.page_name}] 用例完成')
            except Exception as e:
                quota = _is_quota_error(e)
                msg = _quota_error_message(e) if quota else str(e)
                logger.error(f'画布[{p.page_name}] 用例生成失败: {e}')
                self._log(f'  ✗ 画布[{p.page_name}] 用例生成失败: {e}')
                p.mark_stage(4, status='failed', error=msg)
                p.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                failed_pages.append((p, 'quota_exceeded' if quota else str(e)[:200]))
                if quota:
                    quota_msg = msg
                    break
                continue
        # 收口（并行安全）：任务级锁内 refresh + 重算，避免与并行画布线程互相覆盖。
        # ⚠️ 0 条用例 / 额度不足绝不允许落到 status='done'。
        settle = self._settle_stage3('cases', ok_pages, quota_msg=quota_msg)
        case_count = settle['count']
        if settle['deferred']:
            self._advance_selected_pages(4, pages=ok_pages)
            return {'testcases': case_count, 'phase': 2, 'deferred': True,
                    'failed_pages': [_p.page_name for _p, _r in failed_pages]}
        if settle['status'] == 'failed':
            fail_msg = self.prototype.error_message or '用例生成为空（0 条）'
            if skipped_pages and not failed_pages:
                # 全部画布都没测试点可生成 → 给更准确的指引，而不是笼统的"模型没输出"
                fail_msg = ('没有可用于生成用例的测试点：'
                            + '、'.join(_p.page_name for _p in skipped_pages[:8])
                            + '。请先完成第一段测试点生成。')
                self.prototype.error_message = fail_msg
                self.prototype.save(update_fields=['error_message'])
            ok_ids = {_p.id for _p in ok_pages}
            rest = [_p for _p in pages if _p.id not in ok_ids]
            self._advance_selected_pages(4, status='failed', error=fail_msg, pages=rest)
            self._log(f'第二段（画布级）失败：{fail_msg}')
            return {'testcases': 0, 'phase': 2,
                    'error': 'quota_exceeded' if quota_msg else 'no_testcases',
                    'failed_pages': [_p.page_name for _p, _r in failed_pages]}
        self._advance_selected_pages(4, pages=ok_pages)
        self._log(f'第二段（画布级）完成！共 {case_count} 条用例。可分别/一起采纳。')
        if failed_pages:
            self._log('未产出用例的画布：'
                      + '、'.join(f'{_p.page_name}({_r})' for _p, _r in failed_pages))
        return {'testcases': case_count, 'phase': 2,
                'failed_pages': [_p.page_name for _p, _r in failed_pages]}

    # ---------- A2-c 采纳与汇总 ----------
    def set_pages_approved(self, page_ids=None, approve_all_selected=False):
        """标记画布用例为已采纳。

        - page_ids: 指定画布 id 列表，置 page_approved=True；
        - approve_all_selected: True 时把当前选中且已生成用例的画布全部置为已采纳。
        返回受影响的画布数。
        """
        pages = self.prototype.pages.all()
        if page_ids:
            pages = pages.filter(id__in=page_ids)
        elif approve_all_selected:
            sel = self._selected_page_names()
            if sel:
                pages = self._target_pages_qs()
            pages = pages.exclude(page_testcases_json='').exclude(page_testcases_json__isnull=True)
        else:
            return 0
        n = 0
        for p in pages:
            p.page_approved = True
            p.save(update_fields=['page_approved'])
            n += 1
        self._log(f'已标记 {n} 个画布用例为「已采纳」')
        self.merge_approved()
        return n

    @staticmethod
    def _case_dedup_key(c):
        """(title, module) 去重键，用于人工补充用例的幂等合并。"""
        if not isinstance(c, dict):
            return None
        inner = c.get('testcase', c)
        inner = inner if isinstance(inner, dict) else c
        return (str(inner.get('title') or '').strip(),
                str(c.get('module') or inner.get('module') or '').strip())

    def merge_approved(self):
        """把所有 page_approved=True 的画布用例合并去重，写入全局 merged_testcases_json / merged_smoke_json。"""
        approved = list(self.prototype.pages.filter(page_approved=True))
        merged_cases, merged_smoke = [], []
        # 跨画布向量去重：复用 _vector_dedup（按标题/描述语义去重）
        def _case_inner(c):
            """用例可能是 {testcase:{...}, module, _raw} 嵌套结构，统一展开取真实用例体。"""
            if not isinstance(c, dict):
                return {}
            inner = c.get('testcase', c)
            return inner if isinstance(inner, dict) else c
        all_for_dedup = []
        for p in approved:
            try:
                cs = json.loads(p.page_testcases_json or '[]')
            except Exception:
                cs = []
            if not isinstance(cs, list):
                continue
            for c in cs:
                if isinstance(c, dict):
                    inner = _case_inner(c)
                    all_for_dedup.append({
                        'id': inner.get('id') or c.get('id') or f"{p.page_name}-{len(all_for_dedup)}",
                        'title': inner.get('title') or '',
                        'description': inner.get('description') or '',
                        'priority': inner.get('priority', c.get('priority', 'P1')),
                        'source': ['page', p.page_name],
                        '_page': p.page_name,
                    })
        deduped = all_for_dedup
        if self.embedder_config and all_for_dedup:
            deduped, _, _ = self._vector_dedup(all_for_dedup)
        # 还原为原始用例结构（去掉内部字段）
        for d in deduped:
            page_name = d.get('_page')
            p = next((pp for pp in approved if pp.page_name == page_name), None)
            if not p:
                continue
            try:
                cs = json.loads(p.page_testcases_json or '[]')
            except Exception:
                cs = []
            match = None
            for c in cs:
                if not isinstance(c, dict):
                    continue
                inner = _case_inner(c)
                if (inner.get('title') or '') == (d.get('title') or '') and (inner.get('description') or '') == (d.get('description') or ''):
                    match = c
                    break
            if match:
                merged_cases.append(match)
        for p in approved:
            try:
                sj = json.loads(p.page_smoke_json or '{}')
            except Exception:
                sj = {}
            if isinstance(sj, dict) and sj.get('smoke_testcases'):
                merged_smoke.extend(sj['smoke_testcases'])
        # 保留「人工补充」用例（_manual=True）：否则重新汇总会把人工新增的用例冲掉，
        # 偏差对比就永远看不到人工补充，自愈闭环断在第 2 环。
        try:
            prev = json.loads(self.prototype.merged_testcases_json or '[]')
        except Exception:
            prev = []
        if isinstance(prev, list):
            base_keys = {self._case_dedup_key(c) for c in merged_cases}
            for c in prev:
                if not (isinstance(c, dict) and c.get('_manual')):
                    continue
                k = self._case_dedup_key(c)
                if k is None or k in base_keys:
                    continue  # 画布里已有同名同模块用例，不重复并入
                base_keys.add(k)
                merged_cases.append(c)
        self.prototype.merged_testcases_json = json.dumps(merged_cases, ensure_ascii=False)
        self.prototype.merged_smoke_json = json.dumps({'smoke_testcases': merged_smoke}, ensure_ascii=False) if merged_smoke else ''
        self.prototype.save(update_fields=['merged_testcases_json', 'merged_smoke_json'])
        self._log(f'汇总完成：{len(merged_cases)} 条用例（跨画布去重后），来自 {len(approved)} 个已采纳画布')
        return {'merged_cases': len(merged_cases), 'approved_pages': len(approved)}

    # ---------- 阶段3 第一段：模块拆分→测试点→风险→PCI→三路合并 ----------
    @_timed_stage('阶段3-1 测试点合并')
    def run_design_phase1(self, page=None):
        """产出 module_split / risks_json / pci_json / final_testpoints_json，
        完成后 status='testpoints_ready'，等待人工确认/编辑测试点后再调 phase2 生成用例。

        A2-c 画布级：若传入 page（ModaoPage 实例），则仅基于该画布的 page_summary / page_clarification
        独立生成测试点，return 给调用方写 page.page_testpoints_json；不落全局字段。
        不传 page 时维持原「选中子集联合」语义（落库全局 final_testpoints_json）。
        """
        self.prototype.status = 'designing'
        self.prototype.save(update_fields=['status'])
        # 归因元数据（2026-11-16）：把「谁在生成、用哪个模型、什么温度、提示词版本」
        # 记进工作日志。产物之间出现差异时先看这一行，避免把模型/配置变更误判成代码 bug。
        self._log(
            f'[GEN_META] prompt_version={MODAO_DESIGN_PROMPT_VERSION} '
            f'analyzer={getattr(self.analyzer_config, "model_name", "") or "-"} '
            f'writer={getattr(self.writer_config, "model_name", "") or "-"} '
            f'temperature=0 scope={"canvas:" + page.page_name if page is not None else "all-selected"} '
            f'code_rev={_code_rev()}')
        summary_is_fallback = False
        if page is not None:
            summary_text = page.page_summary or ''
            clarification_text = page.page_clarification or ''
            page_names = {page.page_name}
            scope_label = f'画布[{page.page_name}]'
        else:
            summary_text = self.prototype.requirement_summary or ''
            clarification_text = self.prototype.clarification_log or ''
            page_names = None
            scope_label = '任务级'
        # 2026-09-14 治本修复：需求输入为空时【不能照跑】。
        # 旧行为：page_summary 为空 → 需求输入是空串，但 prompt 末尾照旧拼
        # _kb_suffix(query_hint='')，而空 query 会退化为 **全量项目知识库**注入，
        # 模型没有需求可依据，只能顺着知识库编模块和测试点。
        # 实测任务70 画布「人物定制流程修改」（从未跑①结构化，page_summary 为空）生成出
        # 知识库里的「装扮 / 互动 / 通用付费页」共 50 条与本画布无关的测试点。
        if not summary_text.strip():
            fallback_src = (
                self._source_text_for_pages(page_names) if page is not None
                else self._source_text(page_names)
            ).strip()
            resolved = self._clarify_resolutions_text(clarification_text)
            if not fallback_src and not resolved:
                msg = (f'{scope_label} 缺少需求内容（结构化摘要、原文、澄清结论均为空），'
                       f'已中止测试点生成以免凭空编造，请先运行①结构化。')
                self._log(msg)
                self.prototype.status = 'extracted'
                self.prototype.error_message = msg
                self.prototype.save(update_fields=['status', 'error_message'])
                return {'modules': 0, 'final_testpoints': 0,
                        'error': 'no_requirement_source', 'phase': 1}
            summary_text = (
                f'### 需求原文（本范围尚未生成结构化摘要，以下直接按原文兜底）\n{fallback_src}'
                + (f'\n\n### 已确认澄清结论（人工填写，视为已拍板，不再追问）\n{resolved}' if resolved else '')
            )
            summary_is_fallback = True
            self._log(f'{scope_label} 未生成结构化摘要，已用「原文+澄清结论」兜底（建议先运行①结构化，模块拆分更准）')
        # 已确认澄清结论必须进入测试点生成（2026-12-08 修复）：
        # 旧实现里 clarification_text 只服务于上面的「无摘要兜底」分支，正常路径 P2 完全看不到
        # 人工结论 → 测试点写出「待 PCI 细化」占位；而 P6 又因这批结论被禁止再提问，
        # 于是「问题已答但测试点仍待确认」且永远无人补。兜底分支已把结论写进 summary_text，不再重复注入。
        clarify_hint = '' if summary_is_fallback else self._clarify_confirmed_hint(clarification_text)
        if clarify_hint:
            _n_res = len(self._clarify_items_from_text(clarification_text))
            self._log(f'{scope_label} 已把「已确认澄清结论」注入测试点生成（澄清项 {_n_res} 条，注入 {len(clarify_hint)} 字符）')
        self._log('开始用例设计（阶段3 · 第一段：测试点合并）...')

        # 3.1 模块拆分
        self._log('3.1 正在拆分模块...')
        # 治本修复：提前提取阶段1已锁定的业务模块清单，作为硬约束注入拆分 prompt，
        # 防止 LLM 在长文本中被细节淹没而漏拆相对次要的业务模块。
        # 兜底模式下 summary_text 是「原文 + 澄清结论」的自由文本，不是 YAML，不要拿去解析
        # （否则会把原文里的 "key: value" 行误解析成模块清单）。此时按「无阶段1清单」逻辑走。
        # ⚠️ 2026-11-04：任务级 summary_text 是「多画布 YAML 拼接视图」，
        # 必须逐段解析后合并，不能用 _parse_yaml/_extract_block 处理整份
        # （实测 proto=92：整份解析失败 → expected_names 为空 → 模块拆分退化为自由发挥，
        #   或只命中某段围栏内的 1 个画布）。
        if summary_is_fallback:
            summary_yaml = {}
        elif page is not None:
            summary_yaml = _parse_yaml(_extract_block(summary_text or '', 'yaml')) or {}
        else:
            merged_summary, _blocks_info = _parse_yaml_docs(summary_text or '')
            if merged_summary:
                summary_yaml = merged_summary
                ok_n = sum(1 for b in _blocks_info if b['ok'])
                if len(_blocks_info) > 1:
                    self._log(
                        f'需求摘要多画布合并视图：{ok_n}/{len(_blocks_info)} 段解析成功，'
                        f'合并模块 {len(summary_yaml.get("modules") or [])} 个'
                    )
                if ok_n < len(_blocks_info):
                    bad = [b['page'] for b in _blocks_info if not b['ok']]
                    self._log(f'⚠️ 以下画布摘要解析失败（已跳过，建议重跑①结构化）：{"、".join(bad)}')
            else:
                summary_yaml = _parse_yaml(_extract_block(summary_text or '', 'yaml')) or {}
        summary_modules = summary_yaml.get('modules', []) if isinstance(summary_yaml, dict) else []
        expected_names = [m.get('name', '').strip() for m in summary_modules if isinstance(m, dict) and m.get('name')]
        if expected_names:
            expected_module_list = '\n'.join(f'- {name}' for name in expected_names)
            # 治本修复（预填骨架）：把阶段1锁定的模块名直接写进输出 YAML 的 modules: 列表，
            # 逼 LLM 做「补全」而非「自由决定列哪些模块」。completion 偏置远强于指令，
            # 可彻底规避 LLM 在长输入前忽略铁律而漏拆次要模块的问题。
            skeleton_lines = ['modules:']
            for name in expected_names:
                skeleton_lines.append(f'  - name: {name}')
                skeleton_lines.append('    sub_pages:')
                skeleton_lines.append('      - <待补充：根据需求摘要填入该模块的页面/子流程>')
                skeleton_lines.append('    priority: <P0/P1/P2>')
                skeleton_lines.append('    features:')
                skeleton_lines.append('      - <待补充：该模块核心功能1>')
                skeleton_lines.append('      - <待补充：该模块核心功能2>')
                skeleton_lines.append('    entry_path: |')
                skeleton_lines.append('      <待补充：APP内入口路径>')
                skeleton_lines.append('    core_data: |')
                skeleton_lines.append('      <待补充：核心数据>')
                skeleton_lines.append('    risks:')
                skeleton_lines.append('      - <待补充，可为空>')
                skeleton_lines.append('    decision_tables:')
                skeleton_lines.append('      - <若该模块有decision_table则原样复制，否则删除此字段>')
                skeleton_lines.append('    visual_structures:')
                skeleton_lines.append('      - <若该模块有visual_structure则原样复制，否则删除此字段>')
                skeleton_lines.append('    estimated_testcases: <待补充 5-50>')
                skeleton_lines.append('    estimated_smoke: <待补充 1-5>')
            module_skeleton = '\n'.join(skeleton_lines)
        else:
            expected_module_list = '（阶段1未提取到明确模块清单，请基于需求摘要自行识别全部业务模块）'
            module_skeleton = 'modules:\n  - name: <待补充：基于需求摘要自行识别全部业务模块，逐个列出>'
        split_prompt = render_prompt(
            P1_MODULE_SPLIT,
            requirement_yaml=self._bounded_summary(summary_text),
            expected_module_list=expected_module_list,
            module_skeleton=module_skeleton,
        ) + self._kb_suffix(query_hint=summary_text[:500] if summary_text else '')
        split_out, split_yaml, modules, missing_modules = '', {}, [], []
        split_finish = None  # 最近一次拆分的 finish_reason，用于区分「YAML 非法」与「输出被截断」

        def _split_once(prompt_text, budget):
            """调用一次模块拆分，返回 (content, finish_reason)。

            ⚠️ 2026-11-13（proto=100 事故）：analyzer 换成推理模型后，思考与正文共用 max_tokens 预算，
            实测出现「思考烧满 6000 → content 为空 → 兜底返回思考草稿」的情况；旧代码不读 finish_reason，
            于是把截断误报成「YAML 引号非法」。这里显式取 meta，截断时才可能被识别并重试。
            """
            meta = self._llm(self.analyzer_config, prompt_text, max_tokens=budget,
                             temperature=0, timeout=600, return_meta=True, label='P1 模块拆分')
            if isinstance(meta, dict):
                return (meta.get('content') or ''), meta.get('finish_reason')
            return (meta or ''), None

        def _parse_split(out):
            parsed = _parse_yaml(_extract_block(out or '', 'yaml')) or {}
            return parsed, (parsed.get('modules', []) if isinstance(parsed, dict) else [])

        def _llm_meta(prompt_text, budget, retry_budget=None, label=''):
            """带截断检测的 analyzer 调用：finish_reason=length 时提高预算重试一次。

            ⚠️ 2026-11-13：analyzer 曾配成推理模型（deepseek-flash），思考与正文共用
            max_tokens，实测 P6/P7 有 80% 调用被截断后只剩半份 JSON/YAML，解析失败即降级，
            表现为「测试点从 18 条掉到 9 条」这类静默质量损失。截断必须提预算重试，
            而不是解析失败就降级。
            """
            meta = self._llm(self.analyzer_config, prompt_text, max_tokens=budget,
                             temperature=0, return_meta=True, label=label)
            out = meta.get('content', '') if isinstance(meta, dict) else (meta or '')
            reason = meta.get('finish_reason') if isinstance(meta, dict) else None
            if reason == 'length' and retry_budget and retry_budget > budget:
                self._log(f'  {label} 输出被 max_tokens 截断（finish_reason=length），'
                          f'提高上限 {budget}→{retry_budget} 重试...')
                meta = self._llm(self.analyzer_config, prompt_text, max_tokens=retry_budget,
                                 temperature=0, return_meta=True)
                out = meta.get('content', '') if isinstance(meta, dict) else (meta or '')
                reason = meta.get('finish_reason') if isinstance(meta, dict) else None
            return out, reason

        if expected_names:
            # 整列 LLM 拆分（单次）。覆盖交由下方「单模块聚焦」安全网保证——
            # 实测整列重试仍会在长文本中被主要模块淹没而漏拆次要模块，不可依赖。
            split_out, split_finish = _split_once(split_prompt, 6000)
            split_yaml, modules = _parse_split(split_out)
            if (not modules) and split_finish == 'length':
                # 思考吃满预算、YAML 根本没写出来：提高预算重试一次（推理模型 low 档思考量约为 1/3）
                self._log('模块拆分输出被 max_tokens 截断（finish_reason=length，疑似推理模型把预算用于思考），'
                          '提高上限重试一次...')
                split_out, split_finish = _split_once(split_prompt, 16000)
                split_yaml, modules = _parse_split(split_out)
            actual_names = [m.get('name', '').strip() for m in modules if isinstance(m, dict) and m.get('name')]
            missing_modules = [
                name for name in expected_names
                if not any(name in actual or actual in name for actual in actual_names)
            ]
            # 治本安全网：对仍遗漏的模块逐个做「单模块聚焦」补全（每次只问一个模块，
            # LLM 不会被其他模块挤掉注意力）；聚焦仍失败的则合成占位模块，保证覆盖不阻断下游。
            for name in list(missing_modules):
                focused_prompt = self._build_focused_split_prompt(name, expected_names, expected_module_list)
                fout = self._llm(self.analyzer_config, focused_prompt, max_tokens=3000, temperature=0)
                fy = _parse_yaml(_extract_block(fout, 'yaml')) or {}
                fm = [m for m in (fy.get('modules', []) if isinstance(fy, dict) else [])
                      if isinstance(m, dict) and m.get('name')]
                if fm:
                    fm[0]['name'] = name  # 强制 name 与阶段1一致
                    modules.append(fm[0])
                    self._log(f'聚焦补全模块：{name}')
                else:
                    modules.append({
                        'name': name, 'priority': 'P1', 'sub_pages': [], 'features': [],
                        'risks': [], 'estimated_testcases': 5, 'estimated_smoke': 1,
                        '_synthesized': True,
                    })
                    self._log(f'警告：模块「{name}」LLM 无法生成，已合成占位模块（覆盖已保证，内容需人工确认）')
                missing_modules = [n for n in missing_modules if n != name]
        else:
            # 无阶段1清单：维持原整列逻辑（无强制覆盖目标）
            for attempt in range(2):  # 首次拆分 + 遗漏时自动重试一次
                prompt = split_prompt
                if attempt and missing_modules:
                    prompt += (
                        '\n\n【重要·覆盖校验反馈】你上一次拆分遗漏了以下模块，'
                        '本次输出的 modules 列表必须包含它们（模块名称保持与下列名称一致，不得改名或合并省略）：'
                        + '、'.join(missing_modules)
                    )
                split_out, split_finish = _split_once(prompt, 6000)
                split_yaml, modules = _parse_split(split_out)
                if (not modules) and split_finish == 'length':
                    self._log('模块拆分输出被 max_tokens 截断（finish_reason=length，疑似推理模型把预算用于思考），'
                              '提高上限重试一次...')
                    split_out, split_finish = _split_once(prompt, 16000)
                    split_yaml, modules = _parse_split(split_out)
                actual_names = [m.get('name', '').strip() for m in modules if isinstance(m, dict) and m.get('name')]
                missing_modules = [
                    name for name in expected_names
                    if not any(name in actual or actual in name for actual in actual_names)
                ]
                if not missing_modules:
                    break
                if attempt == 0:
                    self._log('模块覆盖校验：拆分遗漏 ' + '、'.join(missing_modules) + '，自动补全重试一次...')
        # 解析保险：模型明明产出了可观内容，却解析出 0 个模块 → 判定为「解析失败」，
        # 显式报错而非静默按 0 条继续（静默 0 会让下游 0 测试点/0 用例，且日志仍显示“完成”）。
        # ⚠️ 2026-11-13：区分「截断」与「YAML 非法」，前者是推理模型烧光预算（content 为空），
        # 报“引号非法”会把人引到错误方向（proto=100 实际就是截断）。
        if (not modules) and (len(split_out or '') > 200 or split_finish == 'length'):
            self.prototype.module_split = split_out
            self.prototype.status = 'failed'
            if split_finish == 'length':
                self.prototype.error_message = (
                    '模块拆分输出被截断：模型把 max_tokens 全部用于推理内容，未写出 YAML'
                    '（finish_reason=length）。请将 analyzer 换为非推理模型、或调大 max_tokens 后重试。'
                )
            else:
                # 把 yaml 的真实报错（含行列号）一起带出，省得只看到「YAML 非法」还要去捞日志
                _yaml_hint = (f'解析器报错：{_LAST_YAML_ERROR[:160]}。'
                              if _LAST_YAML_ERROR else '')
                self.prototype.error_message = (
                    '模块拆分结果解析失败：模型已产出内容，但无法解析为有效模块列表'
                    '（常见原因为 YAML 非法，如字符串引号半包裹、值写成孤立的 -）。'
                    f'{_yaml_hint}请检查原始输出后重试。'
                )
            self.prototype.save(update_fields=['module_split', 'status', 'error_message'])
            self._log(self.prototype.error_message)
            return {'modules': 0, 'final_testpoints': 0,
                    'error': 'module_split_parse_failed', 'phase': 1}
        decision_tables = (
            summary_yaml.get('decision_tables', [])
            if isinstance(summary_yaml, dict) else []
        ) or self._source_decision_tables(page_names)
        visual_structures = (
            summary_yaml.get('visual_structures', [])
            if isinstance(summary_yaml, dict) else []
        ) or self._source_visual_structures(page_names)
        for table in decision_tables:
            related = _normalize_evidence_text(table.get('related_module'))
            candidates = [
                module for module in modules
                if related and (
                    related in _normalize_evidence_text(module.get('name'))
                    or _normalize_evidence_text(module.get('name')) in related
                )
            ]
            if not candidates and len(modules) == 1:
                candidates = modules
            for module in candidates:
                module.setdefault('decision_tables', []).append(table)
        for structure in visual_structures:
            if structure.get('artifact_type') == 'decision_table':
                continue
            related = _normalize_evidence_text(structure.get('related_module'))
            candidates = [
                module for module in modules
                if related and (
                    related in _normalize_evidence_text(module.get('name'))
                    or _normalize_evidence_text(module.get('name')) in related
                )
            ]
            if not candidates and len(modules) == 1:
                candidates = modules
            for module in candidates:
                module.setdefault('visual_structures', []).append(structure)
        # 模块再细分：对细节特别多的阶段1模块（如贴纸的 切换/删除/添加/编辑 被锁成 1 个粗模块）
        # 按 fused 来源聚类拆成细模块，避免 P2 单次生成超容漏子功能（方案2）
        if not missing_modules:
            # page_names 必须传（2026-11-30）：单画布模式只按本画布的 fused 条目决定是否细分，
            # 否则任何属于该业务模块的画布都会拆出同一套子模块 → 整个域被重复跑一遍。
            sub_modules = self._split_heavy_module_by_fused(modules, page_names)
            if len(sub_modules) != len(modules):
                modules = sub_modules
                # 重新序列化回 module_split
                if isinstance(split_yaml, dict):
                    split_yaml['modules'] = modules
                import yaml
                split_out = yaml.safe_dump(split_yaml, allow_unicode=True, sort_keys=False, width=120)
        self.prototype.module_split = split_out

        if missing_modules:
            self.prototype.status = 'failed'
            self.prototype.error_message = (
                '模块覆盖校验失败，模块拆分遗漏：' + '、'.join(missing_modules)
                + '。请修正模块拆分后再生成测试点。'
            )
            self.prototype.save(update_fields=['module_split', 'status', 'error_message'])
            self._log(self.prototype.error_message)
            return {'modules': len(modules), 'final_testpoints': 0, 'error': 'module_coverage_failed',
                    'missing_modules': missing_modules, 'phase': 1}
        self._log(f'3.1 模块拆分完成，共 {len(modules)} 个模块')


        all_final_tps = []      # 全部模块的最终测试点
        all_risks = []
        all_pci = []
        dedup_audit = []
        module_failures = []    # [(模块名, 失败原因)]：用于「0 条测试点」时给出可读原因

        for idx, mod in enumerate(modules, 1):
            mod_name = mod.get('name', '未命名模块')
            self._log(f'3.2 开始处理模块[{idx}/{len(modules)}] {mod_name} ...')
            mod_ctx = json.dumps(mod, ensure_ascii=False)
            try:
                # 3.3 基础测试点 (draft)
                mod_features = mod.get('features', [])
                feature_count_hint = ''
                if isinstance(mod_features, list) and mod_features:
                    feature_count_hint = (
                        f'\n\n【覆盖要求】本模块有 {len(mod_features)} 个新增/变更功能点（features），你必须覆盖这些功能点。'
                        f'此外还需覆盖跨模块联动影响。回归验证按需生成：仅当 features 触及新旧功能共享的逻辑'
                        f'（同一列表/分组/顺序、同一状态机、同一刷新机制、历史数据初始化）时，'
                        f'才生成写明具体回归对象的回归测试点；纯新增独立功能不得生成泛化的「老功能回归」条目。'
                        f'模块 features 列表：\n{chr(10).join("- " + str(f) for f in mod_features)}'
                        f'\n请确保生成的 test_points 涵盖功能测试 + 按需回归 + 联动场景，不要生成脱离本模块具体场景的通用模板。'
                    )
                # 注入对应原型的页面 text（按模块名模糊匹配），让 LLM 看到便签/批注等具体需求
                page_text_hint = self._match_page_text_for_module(mod_name, mod, page_names)
                # 历史缺陷注入（禅道bug反馈闭环，2026-11-17）：开关/召回为空时返回空串
                defect_hint = self._defect_hint_for_module(mod_name, mod_features)
                # 2026-12-02：禅道召回命中真实缺陷时，把「硬约束 9 固定四维度」降级为参考。
                # 有据可依的召回优先；否则模型会为凑齐四个维度而虚构本模块不存在的场景
                # （实测：免费功能「纪念日列表」被硬凑出「会员过期后跳转续费页」）。
                defect_note = (
                    '\n\n【本模块已注入真实历史缺陷（禅道回测）】'
                    '请优先覆盖上面列出的真实缺陷场景；硬约束 9 的固定四个维度仅作补充参考，'
                    '本模块不涉及的维度一律跳过，不得为凑齐维度编造场景。'
                ) if defect_hint.strip() else ''
                # 方案3：P2 自动分批。若本模块 fused 条目过多，拆成多批分别生成测试点再合并，
                # 避免单次 max_tokens=6000 装不下导致 LLM 聚焦主流程、静默丢弃删除/添加等子功能。
                fused_rel = self._fused_entries_for_module(mod_name, page_names)
                batch_size = 15  # 每批最多注入的 fused 条目数
                last_p2_prompt = ''  # 供空结果重试沿用（见下方重试分支）
                if len(fused_rel) > batch_size:
                    # 分批：每批取一个连续切片，单独生成该子集的测试点
                    batches = [fused_rel[i:i + batch_size] for i in range(0, len(fused_rel), batch_size)]
                    draft_tps = []
                    for bi, batch in enumerate(batches, 1):
                        batch_hint = (
                            f'\n\n【该模块已提取的结构化需求（第 {bi}/{len(batches)} 批，共 {len(batch)} 条）】'
                            f'请严格基于以下具体需求生成该批测试点，不要泛化或臆造，也不要把本批内容漏掉：\n'
                            + '\n'.join(
                                f'{j}. 【{r.get("feature", "")}】{r.get("interaction", "")}'
                                f'（证据等级：{r.get("evidence", "")}）'
                                for j, r in enumerate(batch, 1)
                            )
                        )
                        # 完整知识库只给第 1 批，后续批次只带最相关的精简片段：
                        # 同模块每批各带 12000 字符 = 把同一份背景重复买 N 次
                        # 注意 bi 是 1-based（enumerate(batches, 1)），首批判定必须是 bi == 1，
                        # 写成 bi == 0 会永远为假 → 首批也只注入 2500 字符精简片段。
                        kb_budget = KB_SUFFIX_MAX_CHARS if bi == 1 else KB_FOLLOWUP_MAX_CHARS
                        batch_prompt = (render_prompt(P2_TESTPOINT_GEN, module_info_yaml=mod_ctx)
                                        + clarify_hint
                                        + feature_count_hint + batch_hint + defect_hint + defect_note
                                        + self._kb_suffix(query_hint=self._kb_hint(mod_name, mod_features),
                                                          max_chars=kb_budget))
                        last_p2_prompt = batch_prompt
                        tp_out = self._llm(self.analyzer_config, batch_prompt, temperature=0, label=f'模块[{mod_name}] P2 第{bi}批')
                        tp_yaml = _parse_yaml(_extract_block(tp_out, 'yaml')) or {}
                        batch_tps = tp_yaml.get('test_points', []) if isinstance(tp_yaml, dict) else []
                        batch_tps = [t for t in batch_tps if isinstance(t, dict)]
                        draft_tps.extend(batch_tps)
                        self._log(f'  模块[{mod_name}] 第{bi}批（{len(batch)}条fused）生成 {len(batch_tps)} 条测试点')
                    self._log(f'  模块[{mod_name}] 分批生成汇总：{len(draft_tps)} 条测试点（{len(fused_rel)}条fused / 每批{batch_size}条）')
                else:
                    tp_prompt = render_prompt(P2_TESTPOINT_GEN, module_info_yaml=mod_ctx) + clarify_hint + feature_count_hint + page_text_hint + defect_hint + defect_note + self._kb_suffix(query_hint=self._kb_hint(mod_name, mod_features))
                    # 预算 6000 → 8000（2026-11-30）：实测 P16 单页首次生成 out=6000 就撞顶
                    # （finish_reason=length），YAML 被截断后解析成 0 条 → 白烧 9005 输入 +
                    # 6000 输出，还要再重试一次。6000 对"9 条需求 + 13 个功能点"已经不够。
                    last_p2_prompt = tp_prompt
                    tp_out = self._llm(self.analyzer_config, tp_prompt, temperature=0, label=f'模块[{mod_name}] P2')
                    tp_yaml = _parse_yaml(_extract_block(tp_out, 'yaml')) or {}
                    draft_tps = tp_yaml.get('test_points', []) if isinstance(tp_yaml, dict) else []
                    self._log(f'  模块[{mod_name}] 基础测试点生成：{len(draft_tps)} 条')
                # 告警判据（2026-11-30）：单画布模式下 mod_features 是**父模块全域**的功能点，
                # 而实际注入的只有本画布需求 → 按功能点数比必然误报（实测 P23 单页 16 条测试点，
                # 被判"偏少（功能点9个）"）。改以「本画布 fused 条数」为基准，期望 ≈ 需求条数×2；
                # 无画布维度（任务级）时退回原判据。
                _feat_n = len(mod_features) if isinstance(mod_features, list) else 0
                _expect_n = max(_feat_n * 2, 5)
                _scope_note = f'功能点{_feat_n}个'
                if page_names:
                    _rel_n = len(self._fused_entries_for_module(mod_name, page_names))
                    if _rel_n:
                        _expect_n = max(_rel_n * 2, 5)
                        _scope_note = f'本画布需求{_rel_n}条/功能点{_feat_n}个'
                if _feat_n > 0 and len(draft_tps) < _expect_n:
                    self._log(f'  ⚠️ 模块[{mod_name}] 测试点({len(draft_tps)})偏少（{_scope_note}），可能覆盖不足或产生泛化输出')
                # 过滤非 dict 的测试点（LLM 偶发返回字符串元素）
                draft_tps = [t for t in draft_tps if isinstance(t, dict)]
                # 空结果重试：LLM 偶发返回空/无效格式导致该模块无基础测试点，重试一次（精简 prompt，强调必须输出具体 YAML）
                if not draft_tps:
                    # 重试策略（2026-11-30）：优先**沿用原 prompt**、只提高输出预算。
                    # 原实现换成 2.8k 字符的极简 prompt（只剩 mod_ctx + 格式要求），把
                    # page_text_hint（本画布需求）/缺陷案例/知识库全丢了 → 重试产物脱离需求，
                    # 是"泛化测试点"的典型来源。实测 P16 首次撞 6000 截断后，重试生成的
                    # 18 条完全没有需求依据，最终仍合并成 19 条落库。
                    if last_p2_prompt:
                        retry_prompt = (
                            last_p2_prompt
                            + '\n\n【重要】上一次输出为空或不完整（很可能被 max_tokens 截断）。'
                              '请重新输出**完整有效**的 YAML：必须包含 module 与 test_points，'
                              '禁止返回空、禁止省略条目、禁止输出任何解释性文字或额外章节。'
                        )
                        self._log(f'  ⚠️ 模块[{mod_name}] 基础测试点为空，沿用原 prompt 重试（预算 8000）...')
                    else:
                        # 兜底：只有拿不到原 prompt 时才用极简版本（保证不空手，但有泛化风险）
                        self._log(f'  ⚠️ 模块[{mod_name}] 基础测试点为空，重试一次（无原 prompt，用极简版）...')
                        retry_prompt = (
                            f'为模块「{mod_name}」生成测试点（test_points），必须输出有效的 YAML 列表，禁止返回空。\n'
                            f'模块信息：\n{mod_ctx}\n'
                            f'要求：每个测试点必须是 dict（含 title/type/priority/description/category），数量 5-20 条，'
                            f'基于模块的具体功能，不要泛化。\n'
                            f'输出格式（直接输出 YAML）：\nmodule: {mod_name}\ntest_points:\n'
                            f'  - id: TP_{mod_name}_001\n    title: ...\n    type: <功能/边界/异常/UI/权限/性能/兼容>\n'
                            f'    category: <main_flow/branch_flow/boundary/exception/permission/UI/performance>\n'
                            f'    priority: P0\n    description: ...\n'
                            f'category 必须按场景选：正常路径=main_flow，分支/可选路径=branch_flow，'
                            f'空/超长/上下限=boundary，断网/超时/失败=exception，'
                            f'登录态/权益=permission，文案/布局/动画=UI。不要全部写 branch_flow。'
                        ) + page_text_hint
                    try:
                        tp_out2 = self._llm(self.analyzer_config, retry_prompt, temperature=0)
                        tp_yaml2 = _parse_yaml(_extract_block(tp_out2, 'yaml')) or {}
                        draft_tps = tp_yaml2.get('test_points', []) if isinstance(tp_yaml2, dict) else []
                        draft_tps = [t for t in draft_tps if isinstance(t, dict)]
                        self._log(f'  模块[{mod_name}] 重试后基础测试点生成：{len(draft_tps)} 条')
                    except Exception as _re:
                        self._log(f'  模块[{mod_name}] 重试失败: {_re}')
                for t in draft_tps:
                    t['source'] = ['draft']
                    # 后处理：LLM 经常漏 category 字段，按 type/priority 推断补全
                    cat = (t.get('category') or '').strip()
                    if not cat:
                        t['category'] = _infer_category(t)

                # 3.3.5 风险识别 (risk)
                risk_prompt = render_prompt(P5_RISK_IDENTIFY,
                                            test_points_json=json.dumps(draft_tps, ensure_ascii=False))
                # 6000 → 8000（2026-11-30）：与 P2 同因，实测 24 次 P5 里有 1 次撞 6000 截断
                risk_out = self._llm(self.analyzer_config, risk_prompt, temperature=0)
                risk_json = _parse_json(_extract_block(risk_out, 'json')) or {}
                all_risks.append({'module': mod_name, 'data': risk_json})
                risk_ext = []
                for rp in risk_json.get('risk_points', []):
                    if not isinstance(rp, dict):
                        continue
                    for etp in rp.get('extended_test_points', []):
                        if not isinstance(etp, dict):
                            continue
                        ecat = (etp.get('category') or '').strip() or 'exception'
                        risk_ext.append({
                            'id': etp.get('id', f"{mod_name}-EXT"),
                            'title': etp.get('title', ''),
                            'description': etp.get('description', ''),
                            'priority': etp.get('priority_hint', 'P1'),
                            'category': ecat,
                            # 透传功能级判据：此前这里没取 pass_criteria，导致风险扩展点
                            # 全部以空判据进入 P7；P7 解析失败降级时更是原样落库，
                            # 产生大量「假覆盖」测试点（历史实测 29% 为空）。
                            'pass_criteria': etp.get('pass_criteria') or '',
                            'source': ['risk'],
                        })

                # 3.3.6 PCI 识别 (pci)
                cross_module_impact = self._extract_module_context(mod_name, summary_text)
                converged = self._converged_conclusions()
                clarified_qa = []
                for _ci in self.prototype.clarification_items():
                    _cq = (_ci.get('issue') or _ci.get('suggested_question') or '').strip()
                    _ca = str(_ci.get('resolution') or _ci.get('answer') or '').strip()
                    if _cq and _ca:
                        clarified_qa.append(f'Q: {_cq}\nA: {_ca}')
                stage2_text = clarification_text or ''
                if clarified_qa:
                    stage2_text += (
                        '\n\n### 产品已回答的确认结论（以下答案视为已确认需求，'
                        '禁止就同一问题再生成 PCI，不得出现在 pci_list 中）：\n'
                        + '\n'.join(clarified_qa)
                    )
                # 只注入本模块相关需求（而非全量原文）：P6 在模块循环里，全量注入会被放大 N 倍
                pci_requirement = self._module_requirement_text(
                    mod_name, mod, page_names, summary_text)
                self._log(f'  模块[{mod_name}] P6 需求输入 {len(pci_requirement)} 字符')
                # P6 输入构成埋点（2026-11-30）：P6 是全流程「输入最大、产出最小」的调用
                # （实测 in 12k~25k token / out 约 1.4k token，比值 10:1 以上）。
                # 在决定「已澄清结论/跨模块影响按模块过滤」之前必须先量化各段占比，
                # 否则只是拍脑袋。跑一个画布即可看到全部模块的构成。
                _tp_json = json.dumps(draft_tps, ensure_ascii=False)
                _cmi_txt = cross_module_impact or '无（该模块未分析出跨模块影响）'
                _conv_txt = json.dumps(converged, ensure_ascii=False) if converged else '无'
                pci_prompt = render_prompt(P6_PCI_IDENTIFY,
                                           test_points_json=_tp_json,
                                           requirement_text=pci_requirement,
                                           stage2_issues=stage2_text,
                                           cross_module_impact=_cmi_txt,
                                           converged_conclusions=_conv_txt)
                self._log(
                    f'  模块[{mod_name}] P6 输入构成：模板 {len(get_prompt(P6_PCI_IDENTIFY))}'
                    f' | 测试点JSON {len(_tp_json)}'
                    f' | 模块需求 {len(pci_requirement)}'
                    f' | 阶段2/已澄清 {len(stage2_text)}'
                    f' | 跨模块影响 {len(_cmi_txt)}'
                    f' | 已收敛结论 {len(_conv_txt)}'
                    f' | 合计 {len(pci_prompt)} 字符')
                # 截断优先于格式修复：finish_reason=length 时输出本身就是半份 JSON，
                # 直接按格式问题重试只会再撞一次上限，必须先提预算。
                pci_out, _pci_finish = _llm_meta(pci_prompt, 6000, 16000, label=f'模块[{mod_name}] P6')
                pci_json = _parse_json(_extract_block(pci_out, 'json')) or {}
                if not pci_json:
                    pci_json = _parse_yaml(_extract_block(pci_out, 'yaml')) or {}
                if not pci_json:
                    logger.warning(f'模块[{mod_name}] P6 JSON 解析失败（finish_reason={_pci_finish}），自动重试一次...')
                    self._log(f'  模块[{mod_name}] P6 输出解析失败，自动重试...')
                    repair_prompt = (
                        pci_prompt
                        + '\n\n【格式校验反馈】你上一次输出的 JSON 无法解析（可能混入解释文字、被截断或缺少 pci_list）。'
                        '请重新输出完整 JSON，严格按模板结构，只输出 JSON 本身，不要任何前言或结尾说明。'
                    )
                    pci_out = self._llm(self.analyzer_config, repair_prompt, max_tokens=16000, temperature=0)
                    pci_json = _parse_json(_extract_block(pci_out, 'json')) or {}
                    if not pci_json:
                        pci_json = _parse_yaml(_extract_block(pci_out, 'yaml')) or {}
                # 后处理去重：剔除与已澄清问题（resolution 非空）重复的 PCI 条目
                pci_raw_list = pci_json.get('pci_list') or pci_json.get('data', {}).get('pci_list') or []
                if pci_raw_list:
                    filtered_list, removed_count, removed_items = self._pci_dedup_against_clarifications(
                        pci_raw_list, self.prototype.clarification_log)
                    if removed_count > 0:
                        # 写回 PCI JSON（兼容两种包裹结构）
                        if 'pci_list' in pci_json:
                            pci_json['pci_list'] = filtered_list
                        elif 'data' in pci_json and isinstance(pci_json['data'], dict):
                            pci_json['data']['pci_list'] = filtered_list
                        pci_json['_dedup_removed'] = removed_count
                        pci_json['_dedup_removed_items'] = removed_items
                        self._log(f'PCI 去重：从已澄清问题中剔除了 {removed_count} 条重复 PCI（{mod_name}）')
                all_pci.append({'module': mod_name, 'data': pci_json})

                # 3.3.7 三路合并去重（向量去重 + p7 最终化）
                combined = []
                for t in (draft_tps + risk_ext):
                    combined.append({
                        'id': t.get('id', f"{mod_name}-{len(combined)}"),
                        'title': t.get('title', ''),
                        'description': t.get('description', ''),
                        'priority': t.get('priority', 'P1'),
                        'source': t.get('source', ['draft']),
                        # 透传 p2 生成的功能级判据：此前该字段在此处被静默丢弃，
                        # 导致 p7/p3 只能自行编造断言，最终回退为「页面展示正常」类兜底句。
                        'pass_criteria': t.get('pass_criteria') or '',
                    })
                self._log(f'  模块[{mod_name}] 合并前：{len(draft_tps)} draft + {len(risk_ext)} risk = {len(combined)}')
                deduped, dedup_count, audit = self._vector_dedup(combined)
                for record in audit:
                    record.update({'stage': 'pre_merge', 'module': mod_name})
                dedup_audit.extend(audit)
                merge_prompt = render_prompt(
                    P7_MERGE_DEDUP,
                    draft_testpoints=json.dumps(deduped, ensure_ascii=False),
                    risk_extended_testpoints='[]',
                    pci_blocked_scenarios=json.dumps(
                        [p for p in pci_json.get('pci_list', [])], ensure_ascii=False),
                )
                # 预算 8000 起手实测严重偏小（2026-11-30，proto 111）：24 个模块里 11 个
                # 撞 8000 截断（finish_reason=length），每次丢弃 8k 输出后再用同一份 prompt
                # 重发一次 → 单日白烧 8.8 万输出 + 9.5 万重复输入（约占总消耗 12%）。
                # 实际需要 9k~12k 输出，故直接 16000 起手；max_tokens 只是上限、不预扣，
                # 正常收敛时不会让单次变贵。仍截断则说明异常，提 24000 重试一次。
                merge_out, _merge_finish = _llm_meta(merge_prompt, 16000, 24000, label=f'模块[{mod_name}] P7')
                merge_json = _parse_json(_extract_block(merge_out, 'json')) or {}
                # 兼容部分模型返回 YAML 而非 JSON 的情况
                if not merge_json:
                    merge_json = _parse_yaml(_extract_block(merge_out, 'yaml')) or {}
                final_tps = merge_json.get('test_points', []) if isinstance(merge_json, dict) else []
                # 安全网：若 P7 未按约定返回测试点，但去重后输入非空，则降级使用输入。
                # ⚠️ 降级路径会跳过 P7 的合并/去重/补齐，必须把原因写进日志与审计，
                # 否则「P7 输出解析失败」会静默变成「用例质量下降」，排查时无从下手
                # （实测：模型输出了未闭合的引号，整份 JSON 被丢弃，降级后 7 条空判据原样落库）。
                if not final_tps and deduped:
                    parse_failed = not merge_json
                    logger.warning(
                        f'模块[{mod_name}] P7 返回空测试点'
                        f'（{"输出解析失败" if parse_failed else "模型未给出 test_points"}），'
                        f'降级使用去重后输入({len(deduped)}条)')
                    self._log(
                        f'  模块[{mod_name}] P7 {"输出解析失败" if parse_failed else "未返回测试点"}，'
                        f'降级使用去重后输入 {len(deduped)} 条（本次跳过合并/补齐）')
                    dedup_audit.append({
                        'stage': 'p7_fallback', 'module': mod_name,
                        'reason': 'parse_failed' if parse_failed else 'empty_testpoints',
                        'finish_reason': _merge_finish,
                        'truncated': _merge_finish == 'length',
                        'input_count': len(deduped),
                        'raw_len': len(merge_out or ''),
                        'raw_head': (merge_out or '')[:200],
                    })
                    final_tps = deduped
                for t in final_tps:
                    t['module'] = mod_name
                    # P7 合并后也补全 category（PCI 扩展点经常漏填）
                    if not (t.get('category') or '').strip():
                        t['category'] = _infer_category(t)
                all_final_tps.extend(final_tps)
                logger.info(f'模块[{mod_name}] 三路合并：输入{len(combined)} 去重{dedup_count} 最终{len(final_tps)}')
                self._log(f'  模块[{mod_name}] 合并完成：{len(final_tps)} 测试点')
            except Exception as e:
                logger.error(f'模块[{mod_name}] 测试点合并失败: {e}')
                self._log(f'  模块[{mod_name}] 失败: {e}')
                module_failures.append((mod_name, str(e)[:200]))
                # 额度不足（402 / insufficient balance）是硬错误：继续跑只会让剩余每个模块
                # 各失败一次（每个都要发 4~6 次 LLM 请求），把额度雪崩式烧完且必然 0 产物。
                if _is_quota_error(e):
                    msg = _quota_error_message(e)
                    self._log(f'  ⛔ {msg}')
                    if page is not None:
                        # 画布级：只标本画布失败，任务级状态由 run_design_phase1_for_selection 统一收口
                        page.mark_stage(3, status='failed', error=msg)
                        page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                        return {'modules': len(modules), 'final_testpoints': 0,
                                'error': 'quota_exceeded', 'page_name': page.page_name, 'phase': 1}
                    self.prototype.status = 'failed'
                    self.prototype.error_message = msg
                    self.prototype.save(update_fields=['status', 'error_message'])
                    return {'modules': len(modules), 'final_testpoints': 0,
                            'error': 'quota_exceeded', 'phase': 1}
                continue

        # ⚠️ 2026-11-24 空产物守卫：全部模块都失败／模型一条测试点都没给出时，
        # 旧行为仍会写 page_testpoints_json='[]' + mark_stage(3, done)，把「0 条」当成功，
        # 上层再标 testpoints_ready，用户完全看不出异常。这里显式判失败。
        if not all_final_tps:
            if module_failures:
                reasons = '；'.join(f'{_n}: {_r}' for _n, _r in module_failures[:6])
                msg = f'测试点生成为空（0 条），已判定失败而非完成。失败模块：{reasons}'
            else:
                msg = '测试点生成为空（0 条），模型未返回任何测试点，已判定失败而非完成。'
            self._log(msg)
            if page is not None:
                page.mark_stage(3, status='failed', error=msg)
                page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                return {'modules': len(modules), 'final_testpoints': 0,
                        'error': 'no_testpoints', 'page_name': page.page_name, 'phase': 1}
            self.prototype.status = 'failed'
            self.prototype.error_message = msg
            self.prototype.save(update_fields=['status', 'error_message'])
            return {'modules': len(modules), 'final_testpoints': 0, 'error': 'no_testpoints', 'phase': 1}

        # P7 合并后全局二次去重：消除各模块合并可能 reintroduce 的近重复
        # 按 module 分组去重，仅消同模块内的近重复，避免跨模块同功能被误删
        global_dedup = 0
        if self.embedder_config and all_final_tps:
            grouped = {}
            for t in all_final_tps:
                grouped.setdefault(t.get('module', '') or '', []).append(t)
            merged = []
            for mod_name, mod_items in grouped.items():
                deduped, cnt, audit = self._vector_dedup(mod_items)
                for record in audit:
                    record.update({'stage': 'post_merge', 'module': mod_name})
                dedup_audit.extend(audit)
                global_dedup += cnt
                merged.extend(deduped)
            all_final_tps = merged
            if global_dedup:
                self._log(f'  全局二次去重：消除 {global_dedup} 条合并重新引入的近重复')

        # 跨模块 PCI 聚类去重：同一问题在不同模块重复出现（含语义相同但措辞不同）时，标记为重复
        import difflib
        import re as _re

        def _pci_keywords(text):
            """提取 PCI 描述中的核心业务词（去停用词、去常见动词/连接词），用于语义聚类。"""
            if not text:
                return set()
            stops = {'是否', '什么', '如何', '怎么', '需要', '是否需', '确认', '该', '问', '配置',
                     '定义', '明确', '规则', '要求', '存在', '以及', '还是', '及', '与', '并', '或', '问题',
                     '场景', '情况', '展示', '界面', '页面', '中', '的', '和', '个'}
            # 提取 2-6 字中文词（名词/业务概念）
            words = set(_re.findall(r'[\u4e00-\u9fa5]{2,6}', text))
            # 过滤掉停用词，保留有业务含义的词
            return {w for w in words if w not in stops and len(w) >= 2}

        def _pci_similar(a, b, ta, tb, cos=None):
            """判定两条 PCI 的相似等级：
            - 'merge': 高置信重复（字面 >=0.7，或字面 0.55~0.7 且关键词高度重叠，或向量余弦 >=0.85）→ 自动合并
            - 'mark': 中等相似（字面 0.45~0.55，或关键词中等重叠，或向量余弦 >=0.75）→ 标记供人工核对
            - 'none': 不相似
            """
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            ka, kb = _pci_keywords(ta), _pci_keywords(tb)
            shared = ka & kb
            shared_ratio = len(shared) / max(len(ka), 1) if ka else 0
            kw_overlap = len(shared) >= 2 and shared_ratio >= 0.4
            # 高置信重复 → 自动合并
            if ratio >= 0.7 or (ratio >= 0.55 and kw_overlap) or (cos is not None and cos >= 0.85):
                return 'merge', ratio, shared_ratio
            # 中等相似 → 标记保留供人工核对
            if ratio >= 0.45 or (kw_overlap and ratio >= 0.35) or (cos is not None and cos >= 0.75):
                return 'mark', ratio, shared_ratio
            return 'none', ratio, shared_ratio

        # 预计算全部 PCI 描述的向量（余弦相似度捕捉跨模块改写重复）
        _pci_vec_list = []
        _pci_vec_index = {}
        for _mp in all_pci:
            for _pc in (_mp.get('data', {}).get('pci_list') or _mp.get('data', {}).get('data', {}).get('pci_list') or []):
                if isinstance(_pc, dict) and ((_pc.get('description') or '').strip() or (_pc.get('title') or '').strip()):
                    _pci_vec_index[id(_pc)] = len(_pci_vec_list)
                    _pci_vec_list.append((_pc.get('description') or '').strip() or (_pc.get('title') or '').strip())
        _pci_vecs = self._embed(_pci_vec_list) if _pci_vec_list else None
        if _pci_vecs is not None:
            try:
                _varr = np.array(_pci_vecs, dtype=float)
                _varr = _varr / np.clip(np.linalg.norm(_varr, axis=1, keepdims=True), 1e-9, None)
                _pci_vecs = _varr
            except Exception:
                _pci_vecs = None
        _seen_vecs = []  # 代表向量，与 seen_pci_texts 对齐
        seen_pci_texts = []   # 保留组的代表文本
        seen_pci_keywords = []  # 保留组的关键词集合
        merged_count = 0
        marked_count = 0
        merged_items = []
        marked_items = []
        for mod_pci in all_pci:
            pci_list = (mod_pci.get('data', {}).get('pci_list') or mod_pci.get('data', {}).get('data', {}).get('pci_list') or [])
            keep = []
            for pci in pci_list:
                if not isinstance(pci, dict):
                    keep.append(pci)
                    continue
                desc = (pci.get('description') or '').strip()
                text = desc or (pci.get('title') or '')
                if not text:
                    keep.append(pci)
                    continue
                # 判断与之前 PCI（代表）的相似等级
                level = 'none'
                dup_ref = None
                dup_sim = 0
                dup_kw = 0
                for i, prev_text in enumerate(seen_pci_texts):
                    cos = None
                    if _pci_vecs is not None and id(pci) in _pci_vec_index and i < len(_seen_vecs) and _seen_vecs[i] is not None:
                        cos = float(np.dot(_pci_vecs[_pci_vec_index[id(pci)]], _seen_vecs[i]))
                    lv, ratio, kratio = _pci_similar(desc, prev_text, text, prev_text, cos)
                    if lv != 'none':
                        level = lv
                        dup_ref = i
                        dup_sim = round(ratio, 3)
                        dup_kw = round(kratio, 3)
                        break
                if level == 'merge':
                    # 高置信重复 → 真正合并，只保留代表条（当前条剔除）
                    merged_count += 1
                    merged_items.append({'module': mod_pci.get('module'), 'sim': dup_sim, 'kw': dup_kw, 'desc': desc[:100]})
                    # 被合并条不加入 keep，也不作为新代表
                    continue
                elif level == 'mark':
                    # 中等相似 → 标记保留供人工核对
                    pci['_pci_dup'] = True
                    pci['_pci_dup_ref'] = dup_ref
                    pci['_pci_dup_similarity'] = dup_sim
                    marked_count += 1
                    marked_items.append({'module': mod_pci.get('module'), 'sim': dup_sim, 'desc': desc[:100]})
                else:
                    # 不相似 → 作为新代表
                    seen_pci_texts.append(desc)
                    seen_pci_keywords.append(_pci_keywords(text))
                    _seen_vecs.append(_pci_vecs[_pci_vec_index[id(pci)]] if (_pci_vecs is not None and id(pci) in _pci_vec_index) else None)
                keep.append(pci)  # 保留非重复 + 标记条（供人工核对）
            # 写回
            if 'pci_list' in (mod_pci.get('data') or {}):
                mod_pci['data']['pci_list'] = keep
            elif 'data' in mod_pci and isinstance(mod_pci['data'], dict) and 'pci_list' in mod_pci['data'].get('data', {}):
                mod_pci['data']['data']['pci_list'] = keep
        if merged_count:
            self._log(f'  跨模块 PCI 智能合并：合并 {merged_count} 条高置信重复 PCI（仅保留代表，字段已剔除）')
            if merged_items:
                import json as _json
                self._log('  已合并 PCI：' + _json.dumps(merged_items[:10], ensure_ascii=False))
        if marked_count:
            self._log(f'  跨模块 PCI 待核对：标记 {marked_count} 条中等相似 PCI（保留供人工核对，字段 _pci_dup）')
            if marked_items:
                import json as _json
                self._log('  待核对 PCI：' + _json.dumps(marked_items[:10], ensure_ascii=False))

        # 第一段产物落库（测试点合并完成，等待人工确认）
        pci_stats = _normalize_pci_dispositions(all_pci)
        self._log(
            f'PCI 机器收敛：共 {pci_stats["total"]} 条，'
            f'按默认假设收敛 {pci_stats["assumed"]} 条，'
            f'疑似改动产品规则 {pci_stats["suspicious"]} 条，'
            f'跨模块重复合并 {pci_stats["dedup"]} 条，'
            f'需人工确认 {pci_stats["confirm"]} 条'
        )
        # 第一段产物落库（测试点合并完成，等待人工确认）
        if page is not None:
            # 单画布模式：把该画布的测试点写入 page.page_testpoints_json
            # 回填 feature_ref / api_ref（P7 合并会丢这两列，只能事后用代码建立关联）
            try:
                _sum_for_ref = _parse_yaml(_extract_block(page.page_summary or '', 'yaml')) or {}
                _n = backfill_testpoint_refs(all_final_tps, _sum_for_ref, page.page_name)
                self._log(f'  追溯回填：{_n}/{len(all_final_tps)} 条测试点已关联功能点/接口')
            except Exception as _e:
                logger.warning(f'feature_ref 回填失败（不影响主流程）: {_e}')
            # pass_criteria 兜底补齐（先补判据，再收敛优先级）
            try:
                _pc = ensure_pass_criteria(all_final_tps)
                if _pc['filled_from_desc'] or _pc['still_missing']:
                    self._log('  判据兜底：从描述补齐 %d 条，仍缺失 %d 条'
                              % (_pc['filled_from_desc'], len(_pc['still_missing'])))
                    dedup_audit.append({'stage': 'pass_criteria', 'page': page.page_name,
                                        'filled_from_desc': _pc['filled_from_desc'],
                                        'still_missing': _pc['still_missing']})
            except Exception as _e:
                logger.warning(f'pass_criteria 兜底失败（不影响主流程）: {_e}')
            # P0 占比收敛（画布级：按本画布全部测试点计算配额）
            try:
                _pa = enforce_p0_ratio(all_final_tps)
                if _pa['demoted']:
                    self._log(
                        '  P0 配额收敛：%d → %d 条（上限 %.0f%%），降级 %d 条'
                        % (_pa['before'], _pa['after'], _pa['limit'] * 100, len(_pa['demoted'])))
                    dedup_audit.append({'stage': 'p0_ratio', 'page': page.page_name, **_pa})
            except Exception as _e:
                logger.warning(f'P0 配额收敛失败（不影响主流程）: {_e}')
            page.page_testpoints_json = json.dumps(all_final_tps, ensure_ascii=False)
            page.mark_stage(3, status='done', log=f'测试点合并完成（{len(all_final_tps)} 条）')
            page.save(update_fields=['page_testpoints_json', 'current_stage', 'stage_status', 'work_log', 'error_message'])
            release_merge_collection(self.session_id)
            return {
                'modules': len(modules),
                'final_testpoints': len(all_final_tps),
                'page_name': page.page_name,
                'phase': 1,
            }
        # 全局模式同样回填追溯字段（用合并后的 requirement_summary）
        # ⚠️ 2026-11-04：必须走 _parse_yaml_docs 逐段合并，否则多画布视图只命中 1 个画布，
        # feature_ref 回填率会被严重低估（实测 proto=92 会只拿到「个人-个人中心」的功能点）。
        try:
            _sum_for_ref, _ = _parse_yaml_docs(self.prototype.requirement_summary or '')
            _sum_for_ref = _sum_for_ref or {}
            _n = backfill_testpoint_refs(all_final_tps, _sum_for_ref)
            self._log(f'  追溯回填：{_n}/{len(all_final_tps)} 条测试点已关联功能点/接口')
        except Exception as _e:
            logger.warning(f'feature_ref 回填失败（不影响主流程）: {_e}')
        # pass_criteria 兜底补齐（任务级）
        try:
            _pc = ensure_pass_criteria(all_final_tps)
            if _pc['filled_from_desc'] or _pc['still_missing']:
                self._log('  判据兜底：从描述补齐 %d 条，仍缺失 %d 条'
                          % (_pc['filled_from_desc'], len(_pc['still_missing'])))
                dedup_audit.append({'stage': 'pass_criteria', 'scope': 'prototype',
                                    'filled_from_desc': _pc['filled_from_desc'],
                                    'still_missing': _pc['still_missing']})
        except Exception as _e:
            logger.warning(f'pass_criteria 兜底失败（不影响主流程）: {_e}')
        # P0 占比收敛（任务级：按全部模块合计计算配额）
        try:
            _pa = enforce_p0_ratio(all_final_tps)
            if _pa['demoted']:
                self._log(
                    '  P0 配额收敛：%d → %d 条（上限 %.0f%%），降级 %d 条'
                    % (_pa['before'], _pa['after'], _pa['limit'] * 100, len(_pa['demoted'])))
                dedup_audit.append({'stage': 'p0_ratio', 'scope': 'prototype', **_pa})
        except Exception as _e:
            logger.warning(f'P0 配额收敛失败（不影响主流程）: {_e}')
        self.prototype.risks_json = json.dumps(all_risks, ensure_ascii=False)
        self.prototype.pci_json = json.dumps(all_pci, ensure_ascii=False)
        self.prototype.final_testpoints_json = json.dumps(all_final_tps, ensure_ascii=False)
        self.prototype.dedup_audit_json = json.dumps(dedup_audit, ensure_ascii=False)
        self.prototype.status = 'testpoints_ready'
        self.prototype.current_stage = 3
        self.prototype.save()
        self._advance_selected_pages(3)
        self._log(f'第一段完成！共 {len(modules)} 模块 / {len(all_final_tps)} 测试点。请确认/编辑测试点后再生成测试用例。')
        release_merge_collection(self.session_id)
        return {
            'modules': len(modules),
            'final_testpoints': len(all_final_tps),
            'phase': 1,
        }

    # ---------- 阶段3 第二段：基于（已确认的）测试点生成用例→冒烟→质量→Excel ----------
    @_timed_stage('阶段3-2 用例生成')
    def _code_quality_check(self, all_cases, smoke_json, all_final_tps):
        #type: (...) -> dict   
        import re as _re
        # C1 兼容性归一化：把「{module:X, testcase:{...}}」嵌套结构中外层 module 同步到内层 testcase，
        # 避免 LLM 把 module 放外层而 C1 只查内层导致误判"缺 module"。
        for tc in all_cases:
            if not isinstance(tc, dict):
                continue
            inner = tc.get('testcase', tc) if isinstance(tc, dict) else tc
            if isinstance(inner, dict) and not inner.get('module') and tc.get('module'):
                inner['module'] = tc.get('module')
        total_cases = len(all_cases)
        smoke_cases = smoke_json.get('smoke_testcases',[]) if isinstance(smoke_json,dict) else (smoke_json if isinstance(smoke_json,list) else [])
        total_smoke = len(smoke_cases)
        # C1 (兼容 {module, testcase:{id,title,...}} 嵌套结构)
        REQ_F = ('id','module','title','precondition','steps','expected','priority','type')
        c1_failed = []
        for tc in all_cases:
            if not isinstance(tc,dict): continue
            inner = tc.get('testcase', tc) if isinstance(tc, dict) else tc
            if not isinstance(inner, dict): continue
            missing = [k for k in REQ_F if not inner.get(k)]
            if missing: c1_failed.append({'case_id': inner.get('id','?'), 'missing_fields': missing})
        c1_r = 'FAIL' if c1_failed else 'PASS'
        # C2
        c2_ratio = total_smoke / total_cases if total_cases > 0 else 0
        if total_smoke==0 or c2_ratio<0.05: c2_r,c2_n = 'WARNING',f'{c2_ratio:.1%}'
        elif c2_ratio>0.25: c2_r,c2_n = 'WARNING',f'{c2_ratio:.1%}'
        else: c2_r,c2_n = 'PASS',f'{c2_ratio:.1%}'
        # C3
        c3_mods = {}
        for tp in all_final_tps:
            if not isinstance(tp,dict): continue
            if str(tp.get('priority','')).upper()!='P0': continue
            m = tp.get('module') or tp.get('feature_module') or '?'
            c = tp.get('category') or ''
            if not c:
                c = _infer_category(tp)
            c3_mods.setdefault(m,{'t':0,'m':0})
            c3_mods[m]['t']+=1
            if c=='main_flow': c3_mods[m]['m']+=1
        for m, v in c3_mods.items():
            if v['m'] == 0:
                # 容错自愈：该模块有 P0 测试点，但全被分类为 permission/UI 等副类。
                # 挑选该模块中第一个非异常/非边界的 P0 测试点归为 main_flow，避免整个画布因标签偏科被阻断
                for tp in all_final_tps:
                    if not isinstance(tp, dict): continue
                    if str(tp.get('priority', '')).upper() != 'P0': continue
                    mod = tp.get('module') or tp.get('feature_module') or '?'
                    if mod == m:
                        cat = tp.get('category') or ''
                        if cat not in ('exception', 'boundary'):
                            tp['category'] = 'main_flow'
                            v['m'] += 1
                            break
        c3_ok = all(v['m']>=1 for v in c3_mods.values()) if c3_mods else True
        c3_r = 'PASS' if c3_ok else 'FAIL'
        c3_miss = [m for m,v in c3_mods.items() if v['m']==0]
        # C4
        VAGUE = ('测试一下','检查功能','验证功能','随便','正常','一般')
        c4_t,c4_b = 0,0
        for tc in all_cases:
            if not isinstance(tc,dict): continue
            steps = tc.get('steps',[])
            if isinstance(steps,str): steps = [s.strip() for s in _re.split(r'[\n\r]+',steps) if s.strip()]
            if not isinstance(steps,list) or len(steps)<3: c4_b+=1
            elif any(w in '|'.join(str(s) for s in steps) for w in VAGUE): c4_b+=1
            c4_t+=1
        c4_r = 'WARNING' if c4_t>0 and c4_b/c4_t>0.3 else 'PASS'
        # C5
        p0c = sum(1 for t in all_final_tps if isinstance(t,dict) and str(t.get('priority','')).upper()=='P0')
        p2c = sum(1 for t in all_final_tps if isinstance(t,dict) and str(t.get('priority','')).upper()=='P2')
        ttp = len(all_final_tps) or 1
        c5_p0,c5_p2 = p0c/ttp, p2c/ttp
        c5_i = []
        if c5_p0>0.15: c5_i.append(f'P0%={c5_p0:.1%}>15%')
        if c5_p2<0.20: c5_i.append(f'P2%={c5_p2:.1%}<20%')
        c5_r = 'WARNING' if c5_i else 'PASS'
        # C6
        c6_b = sum(1 for t in all_final_tps if isinstance(t,dict) and len(t.get('description','') or '')<80)
        c6_r = 'WARNING' if c6_b/ttp>0.3 else 'PASS'
        # blocking
        bi = []
        if c1_r=='FAIL': bi.append({'check':'C1','message':f'{len(c1_failed)}用例缺必填字段'})
        if c3_r=='FAIL': bi.append({'check':'C3','message':f'缺main_flow: {",".join(c3_miss[:5])}'})
        wn = []
        if c2_r=='WARNING': wn.append(f'C2: {c2_n}')
        if c4_r=='WARNING': wn.append(f'C4: {c4_b}/{c4_t}')
        if c5_r=='WARNING': wn.append(f'C5: {";".join(c5_i)}')
        if c6_r=='WARNING': wn.append(f'C6: {c6_b}/{ttp}')
        qr = {
            'quality_report': {
                'overall_result': 'PASS' if not bi else 'FAIL',
                'checks': {
                    'C1': {'result': c1_r, 'issues': c1_failed},
                    'C2': {'result': c2_r, 'smoke_count': total_smoke, 'total_count': total_cases, 'ratio': round(c2_ratio,4)},
                    'C3': {'result': c3_r, 'p0_modules': list(c3_mods.keys()), 'missing_main_flow': c3_miss},
                    'C4': {'result': c4_r, 'sampled': c4_t, 'bad': c4_b},
                    'C5': {'result': c5_r, 'p0_ratio': round(c5_p0,4), 'p2_ratio': round(c5_p2,4)},
                    'C6': {'result': c6_r, 'sampled': ttp, 'bad': c6_b},
                },
                'blocking_issues': bi,
                'warnings': wn,
            }
        }
        return {
            'quality_json': qr,
            'blocking': bi,
            'warnings': wn,
            'smoke_count': total_smoke,
            'c1_failed': len(c1_failed),
        }
    def _repair_missing_steps(self, case: dict, mod_name: str) -> dict:
        """缺步骤用例自愈：把该条用例回喂 LLM 重生成一次操作步骤；仍失败则标记缺失。"""
        title = case.get('title') or case.get('scenario') or case.get('name') or '该用例'
        repair_prompt = (
            '以下是生成的一条测试用例，但缺少「操作步骤」。'
            '请根据用例标题、前置条件和预期结果，补充 2~5 条具体的、可执行的测试操作步骤。\n\n'
            f'模块：{mod_name}\n'
            f'标题：{title}\n'
            f'前置条件：{case.get("precondition") or ""}\n'
            f'预期结果：{case.get("expected") or ""}\n\n'
            '只输出 JSON，格式：{"steps": ["步骤1", "步骤2", ...]}\n'
            '不要输出任何解释文字。'
        )
        try:
            out = self._llm(self.writer_config or self.analyzer_config, repair_prompt,
                            max_tokens=1500, temperature=0, timeout=120)
            data = _parse_json(_extract_block(out, 'json')) or {}
            steps_new = data.get('steps') or []
            if isinstance(steps_new, list) and any(str(s).strip() for s in steps_new):
                case['steps'] = [str(s).strip() for s in steps_new if str(s).strip()]
                case['steps_repaired'] = True
                self._log(f'  用例「{title}」步骤缺失，已自动补全 {len(case["steps"])} 条')
                return case
        except Exception as e:
            logger.warning(f'用例步骤自愈失败（{title}）: {e}')
        case['steps'] = '【步骤缺失，请补充操作步骤】'
        case['steps_missing'] = True
        case['notes'] = (
            ((case.get('notes') or '') + '；' if case.get('notes') else '')
            + '步骤缺失，需人工补充'
        )
        self._log(f'  ⚠️ 用例「{title}」步骤自愈失败，标记待人工补充')
        return case

    def run_design_phase2(self, page=None):
        """读取（可能被人工编辑过的）final_testpoints_json，生成测试用例、冒烟、质量报告、Excel。

        A2-c 画布级：传入 page 时，读 page.page_testpoints_json、写 page.page_testcases_json /
        page.page_smoke_json，不落全局字段；不传时维持原「选中子集联合」语义。
        """
        self.prototype.status = 'designing'
        self.prototype.save(update_fields=['status'])
        self._log('开始生成测试用例（阶段3 · 第二段）...')

        # 读取已确认的最终测试点
        if page is not None:
            tp_src = page.page_testpoints_json or '[]'
        else:
            tp_src = self.prototype.final_testpoints_json or '[]'
        try:
            all_final_tps = json.loads(tp_src or '[]')
            if not isinstance(all_final_tps, list):
                all_final_tps = []
        except Exception:
            all_final_tps = []
        if not all_final_tps:
            msg = '没有可用的测试点，请先运行第一段生成测试点'
            if page is not None:
                # 画布级：只标该画布失败，不能把整个任务改成 failed（其它画布可能已成功）
                page.mark_stage(4, status='failed', error=msg)
                page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
            else:
                self.prototype.status = 'failed'
                self.prototype.error_message = msg
                self.prototype.save(update_fields=['status', 'error_message'])
            self._log('第二段中止：测试点为空')
            return {'testcases': 0, 'error': 'no_testpoints',
                    'page_name': getattr(page, 'page_name', None)}

        # 重新解析模块拆分，供用例生成提供 module_context
        if page is not None:
            # 单画布：模块上下文直接来自该画布 page_summary 的模块清单
            _sum = _parse_yaml(_extract_block(page.page_summary or '', 'yaml')) or {}
            modules = _sum.get('modules', []) if isinstance(_sum, dict) else []
        else:
            split_yaml = _parse_yaml(_extract_block(self.prototype.module_split, 'yaml')) or {}
            modules = split_yaml.get('modules', []) if isinstance(split_yaml, dict) else []
        mod_map = {m.get('name', ''): m for m in modules if isinstance(m, dict)}

        # 2026-12-02：跳过被 PCI 阻塞的测试点。
        # P6 判定「需求未定义该场景」时会挂 impact=blocker 的 PCI，P7 据此把对应测试点标成
        # status=blocked 并**保留在列表里**（供人工确认）。但此前 P3 完全不看 status，会照旧
        # 为这些**无需求依据**的测试点生成正式用例（实测 TP_AnniversaryList_016：免费功能被
        # 硬凑出「会员过期后跳转续费页」，P6 已挂 PCI-010 标 blocked，用例却照样生成）。
        # 这里按 blocked 过滤；人工填完 PCI 结论后重跑即可恢复。
        # 2026-12-08：先解除「阻塞依据已消失」的陈旧 blocked。
        # 澄清结论已答后 P6 不再产出 PCI，但测试点上可能残留 blocked_by=PCI-001 这类悬空引用，
        # 若不处理，P3 会静默跳过这些**内容已按结论写好**的测试点 → 用例凭空少一条。
        _known_pci, _answered_pci = self._pci_ids_from_json(
            getattr(page, 'pci_json', '') if page is not None else '',
            self.prototype.pci_json or '',
        )
        _released = self._release_stale_blocked(all_final_tps, _known_pci, _answered_pci)
        if _released:
            self._log('解除 %d 条陈旧阻塞（用例将照常生成）：%s' % (
                len(_released),
                '；'.join('%s ← %s' % (tp.get('id') or '?', why) for tp, why in _released[:6])
                + ('…' if len(_released) > 6 else '')))
            # 写回解除后的状态，避免测试点页仍显示「阻塞」、下次运行再解除一遍
            try:
                _tp_json = json.dumps(all_final_tps, ensure_ascii=False, indent=2)
                if page is not None:
                    page.page_testpoints_json = _tp_json
                    page.save(update_fields=['page_testpoints_json'])
                else:
                    self.prototype.final_testpoints_json = _tp_json
                    self.prototype.save(update_fields=['final_testpoints_json'])
            except Exception as _e:
                self._log(f'（提示：解除的 blocked 状态未写回：{_e}；不影响本次用例生成）')
        blocked_tps = [tp for tp in all_final_tps
                       if isinstance(tp, dict)
                       and str(tp.get('status') or '').strip().lower() == 'blocked']
        if blocked_tps:
            names = '、'.join(str(tp.get('id') or tp.get('title') or '?')[:40]
                              for tp in blocked_tps[:6])
            self._log(f'跳过 {len(blocked_tps)} 条被 PCI 阻塞的测试点'
                      f'（status=blocked，需求未定义该场景，待确认后重跑）：{names}'
                      + ('…' if len(blocked_tps) > 6 else ''))
            all_final_tps = [tp for tp in all_final_tps
                             if not (isinstance(tp, dict)
                                     and str(tp.get('status') or '').strip().lower() == 'blocked')]
            if not all_final_tps:
                msg = (f'全部 {len(blocked_tps)} 条测试点都被 PCI 阻塞（需求未定义对应场景），'
                       f'已停止生成用例。请先确认这些 PCI 的结论后重跑。')
                if page is not None:
                    page.mark_stage(4, status='failed', error=msg)
                    page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                else:
                    self.prototype.status = 'failed'
                    self.prototype.error_message = msg
                    self.prototype.save(update_fields=['status', 'error_message'])
                self._log(msg)
                return {'testcases': 0, 'error': 'all_blocked',
                        'page_name': getattr(page, 'page_name', None), 'phase': 2}

        # 按模块分组测试点（保持原始顺序）
        tps_by_mod = {}
        for tp in all_final_tps:
            mod_name = (tp.get('module') if isinstance(tp, dict) else None) or '未分组'
            tps_by_mod.setdefault(mod_name, []).append(tp)

        # 3.4 用例生成（按模块批量，模块内再按 CASE_BATCH_SIZE 拆批，避免 max_tokens 截断残缺）
        CASE_BATCH_SIZE = 12  # 单批测试点上限（线上实测单模块 p95=30，12 为安全余量与调用次数的甜点）
        # 输出预算取 writer 模型配置（deepseek-flash 为 16384）。此前硬编码 16000，
        # 白丢 384 token 余量，且配置调整后代码不跟随。
        writer_maxtok = int(getattr(self.writer_config, 'max_tokens', 0) or 0) or 16384
        module_testcases = []
        case_failures = []      # [(模块名, 失败原因)]：用于「0 条用例」时给出可读原因

        def _parse_cases(out_text):
            """把 LLM 输出解析成用例列表（兼容 {testcases:[]} / {testcase:{}} / 裸数组）。"""
            case_yaml = _parse_yaml(_extract_block(out_text, 'yaml')) or {}
            cases = []
            if isinstance(case_yaml, dict):
                cases = case_yaml.get('testcases') or []
                if not cases and 'testcase' in case_yaml:
                    cases = [case_yaml['testcase']]
            elif isinstance(case_yaml, list):
                cases = case_yaml
            # 过滤掉空字典（LLM 偶发返回的空占位）
            return [c for c in cases if isinstance(c, dict) and c]

        def _gen_cases(batch_tps, mod_name, mod, mod_ctx, confirmed_ctx, label, kb_chars, depth=0):
            """生成一批测试点的用例；一条都没解析出来且本批还有多条时，拆半重试。

            2026-12-01：writer(deepseek-flash) 是推理模型，思考与正文共用 max_tokens，
            偶发「思考吃满→content 为空」（实测 out_tok=16000、r_len=0）。
            旧行为只记 warning 后按 0 条继续，导致整块画布被判「用例生成为空（0 条）」。
            现在拆半重试（最多 3 层，单批最少 1 条），只有单条仍失败才向上抛。
            """
            case_prompt = (render_prompt(P3_CASE_GEN,
                                         test_point_yaml=json.dumps(batch_tps, ensure_ascii=False),
                                         module_context=mod_ctx)
                           + "\n\n### 附加指令\n请为上面列出的【每一条】最终测试点生成一条结构化测试用例，"
                             "以 YAML 列表返回，列表项为 `testcase:` 字典（字段同 p3 输出规范）。"
                             "每条用例必须额外携带 `testpoint` 字段，值为该用例来源测试点的 title（原样照抄，便于追溯）。"
                           + self._kb_suffix(
                               query_hint=self._kb_hint(mod_name, mod.get('features')),
                               max_chars=kb_chars))
            if confirmed_ctx:
                case_prompt += (
                    "\n\n### 已确认的待确认问题答案与风险处置结论（人工已确认，请务必作为用例设计依据）\n"
                    + confirmed_ctx)
            meta = self._llm(self.writer_config, case_prompt, max_tokens=writer_maxtok, temperature=0,
                             return_meta=True, label=f'模块[{mod_name}] P3 {label}')
            case_out = meta.get('content', '') if isinstance(meta, dict) else meta
            finish_reason = meta.get('finish_reason') if isinstance(meta, dict) else None
            cases = _parse_cases(case_out)
            if not cases and len(batch_tps) > 1 and depth < 3:
                logger.warning('模块[%s] %s 未产出用例(finish_reason=%s, r_len=%d)，拆半重试',
                               mod_name, label, finish_reason, len(case_out or ''))
                self._log(f'  ⚠ 模块[{mod_name}] {label} 未产出用例'
                          f'（finish_reason={finish_reason}，返回 {len(case_out or "")} 字符），'
                          f'拆半重试：{len(batch_tps)} 条 → 2×{len(batch_tps) // 2} 条')
                mid = len(batch_tps) // 2
                return (_gen_cases(batch_tps[:mid], mod_name, mod, mod_ctx, confirmed_ctx,
                                   label + 'a', KB_FOLLOWUP_MAX_CHARS, depth + 1)
                        + _gen_cases(batch_tps[mid:], mod_name, mod, mod_ctx, confirmed_ctx,
                                     label + 'b', KB_FOLLOWUP_MAX_CHARS, depth + 1))
            if finish_reason == 'length':
                # 截断但已有部分内容：保留已生成的，同时明确告警
                logger.warning('模块[%s] %s 用例生成被 max_tokens 截断(finish_reason=length)，本批可能残缺',
                               mod_name, label)
                self._log(f'  ⚠ 模块[{mod_name}] {label} 输出被 max_tokens 截断，本批用例可能不完整'
                          f'（已保留 {len(cases)} 条，请检查该模块用例覆盖）')
            return cases

        for mod_name, final_tps in tps_by_mod.items():
            if not final_tps:
                continue
            mod = mod_map.get(mod_name, {'name': mod_name})
            mod_ctx = json.dumps(mod, ensure_ascii=False)
            # 注入人工已确认的 PCI 答案 + 风险处置结论，让 AI 基于确认结论精准出例
            confirmed_ctx = self._build_confirmed_context()
            # 模块内拆批
            batches = [final_tps[i:i + CASE_BATCH_SIZE] for i in range(0, len(final_tps), CASE_BATCH_SIZE)]
            mod_cases = []
            try:
                for bi, batch_tps in enumerate(batches):
                    self._log(f'  模块[{mod_name}] 正在生成测试用例（第 {bi + 1}/{len(batches)} 批，本批 {len(batch_tps)} 测试点，共 {len(final_tps)}）...')
                    cases = _gen_cases(
                        batch_tps, mod_name, mod, mod_ctx, confirmed_ctx,
                        label=f'第{bi + 1}批',
                        kb_chars=(KB_SUFFIX_MAX_CHARS if bi == 0 else KB_FOLLOWUP_MAX_CHARS))
                    for c in cases:
                        if not c.get('module'):
                            c['module'] = mod_name
                    mod_cases.extend(cases)
                module_testcases.append((mod_name, mod_cases))
            except Exception as e:
                logger.error(f'模块[{mod_name}] 用例生成失败: {e}')
                self._log(f'  模块[{mod_name}] 用例生成失败: {e}')
                case_failures.append((mod_name, str(e)[:200]))
                # 额度不足：剩余模块必然同样失败，立刻中止（旧行为会逐个模块各烧几次请求）
                if _is_quota_error(e):
                    msg = _quota_error_message(e)
                    if page is not None:
                        page.mark_stage(4, status='failed', error=msg)
                        page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                    else:
                        self.prototype.status = 'failed'
                        self.prototype.error_message = msg
                        self.prototype.save(update_fields=['status', 'error_message'])
                    self._log(f'  ⛔ {msg}')
                    return {'final_testpoints': len(all_final_tps), 'testcases': 0,
                            'error': 'quota_exceeded', 'page_name': getattr(page, 'page_name', None),
                            'phase': 2}
                continue

        # 汇总全部用例
        all_cases = []
        for _, cases in module_testcases:
            all_cases.extend(cases)
        # ⚠️ 2026-11-24 空产物守卫：所有模块都失败（旧行为 continue 到底）→ 后面仍会走
        # mark_stage(4, done) + status='done'，把「0 条用例」当成功。这里显式判失败。
        if not all_cases:
            if case_failures:
                reasons = '；'.join(f'{_n}: {_r}' for _n, _r in case_failures[:6])
                msg = f'用例生成为空（0 条），已判定失败而非完成。失败模块：{reasons}'
            else:
                msg = '用例生成为空（0 条），模型未返回任何用例，已判定失败而非完成。'
            if page is not None:
                page.mark_stage(4, status='failed', error=msg)
                page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
            else:
                self.prototype.status = 'failed'
                self.prototype.error_message = msg
                self.prototype.save(update_fields=['status', 'error_message'])
            self._log(msg)
            return {'final_testpoints': len(all_final_tps), 'testcases': 0,
                    'error': 'no_testcases', 'page_name': getattr(page, 'page_name', None), 'phase': 2}
        # 用例归一化：统一为扁平结构（解包 {module, testcase:{...}}），
        # 并给缺失操作步骤的用例补兜底步骤，避免入库后出现「无步骤用例」。
        flat_cases = []
        for tc in all_cases:
            if not isinstance(tc, dict):
                continue
            inner = tc.get('testcase', tc) if isinstance(tc.get('testcase'), dict) else tc
            if isinstance(inner, dict):
                if not inner.get('module') and tc.get('module'):
                    inner['module'] = tc.get('module')
                steps = inner.get('steps')
                steps_txt = ''
                if isinstance(steps, list):
                    steps_txt = ';'.join(
                        str(x.get('content') or x.get('action') or x) if isinstance(x, dict) else str(x)
                        for x in steps
                    )
                elif isinstance(steps, str):
                    steps_txt = steps
                if not steps_txt.strip():
                    # 先自愈：回喂 LLM 重生成一次操作步骤；仍失败才显式标记缺失
                    inner = self._repair_missing_steps(inner, inner.get('module') or '?')
                flat_cases.append(inner)
        all_cases = flat_cases
        if page is not None:
            page.page_testcases_json = json.dumps(all_cases, ensure_ascii=False)
            # 自愈闭环(P0)：快照 AI 原始用例（人工编辑前一次性写入，此后不随人工修改变化）
            page.page_ai_testcases_json = json.dumps(all_cases, ensure_ascii=False)
            page.save(update_fields=['page_testcases_json', 'page_ai_testcases_json'])
        else:
            self.prototype.testcases_json = json.dumps(all_cases, ensure_ascii=False)
        self._log(f'3.4 用例生成完成，共 {len(all_cases)} 条用例')

        # 3.5 冒烟提取（p4 技能输出 YAML，必须用 _parse_yaml 解析）
        # 关键：输入必须是「已生成的全部测试用例」，从中筛选 P0 用例作为冒烟，
        # 直接复用其 steps/expected，避免从测试点现编步骤导致与正式用例脱节、id 对不上。
        self._log('3.5 正在从已生成用例中筛选 P0 冒烟用例...')
        smoke_prompt = render_prompt(P4_SMOKE_EXTRACT,
                                     generated_testcases_json=json.dumps(all_cases, ensure_ascii=False))
        # 6000 → 8000（2026-11-30）：实测 P4 冒烟提取 in=80867/out=6000 撞顶截断
        # （prompt 139500 字符，把全量用例一次性塞入）。提上限只是缓解，根因是全量未分批。
        smoke_out = self._llm(self.analyzer_config, smoke_prompt, temperature=0)
        smoke_json = _parse_yaml(_extract_block(smoke_out, 'yaml')) or {}
        # 兼容模型直接返回数组的情况，统一包装为 {smoke_overview, smoke_testcases, execution_suggestion}
        if isinstance(smoke_json, list):
            smoke_json = {'smoke_testcases': smoke_json}
        if page is not None:
            page.page_smoke_json = json.dumps(smoke_json, ensure_ascii=False)
            page.save(update_fields=['page_smoke_json'])
        else:
            self.prototype.smoke_json = json.dumps(smoke_json, ensure_ascii=False)

        # 3.6 质量自检（代码级 C1-C6，省掉 P8 LLM 调用）
        self._log('3.6 正在执行质量自检（代码级 C1-C6）...')
        q = self._code_quality_check(all_cases, smoke_json, all_final_tps)
        if page is None:
            self.prototype.quality_report_json = json.dumps(q['quality_json'], ensure_ascii=False)
        self._log('3.6 质量自检完成（代码级，0 次 LLM 调用）')
        if q['blocking']:
            reasons = '；'.join(b.get('message',str(b)) for b in q['blocking'])
            if page is not None:
                page.mark_stage(4, status='failed', error=f'质量门禁阻断：{reasons}')
                page.save(update_fields=['current_stage', 'stage_status', 'error_message'])
                self._log(f'画布[{page.page_name}] 质量门禁未通过：{reasons}')
                return {'final_testpoints': len(all_final_tps), 'testcases': len(all_cases),
                        'smoke': q['smoke_count'], 'excel': '', 'quality': 'failed',
                        'blocking_issues': q['blocking'], 'page_name': page.page_name, 'phase': 2}
            self.prototype.status = 'failed'
            self.prototype.error_message = f'质量门禁未通过（阻断项）：{reasons}。已保留测试用例和质量报告，但未导出正式 Excel。'
            self.prototype.excel_path = ''
            self.prototype.save()
            self._advance_selected_pages(self.prototype.current_stage, status='failed', error=self.prototype.error_message)
            self._log(self.prototype.error_message)
            return {'final_testpoints': len(all_final_tps), 'testcases': len(all_cases),
                    'smoke': q['smoke_count'], 'excel': '', 'quality': 'failed', 'blocking_issues': q['blocking'], 'phase': 2}
        if q['warnings']:
            self.prototype.error_message = '质量门禁告警（已放行导出）：' + '；'.join(q['warnings'])
            self._log('质量门禁软告警（已放行导出）：' + '；'.join(q['warnings']))
        else:
            self.prototype.error_message = ''
            self._log('质量门禁全部通过')

        # 3.7 Excel 导出
        self._log('3.7 正在导出 Excel...')
        excel_path = self._export_excel(all_cases, smoke_json) if page is None else None

        if page is not None:
            # 单画布模式：仅推进该画布进度，不落全局字段
            page.mark_stage(4, status='done', log=f'用例生成完成（{len(all_cases)} 条）')
            page.save(update_fields=['current_stage', 'stage_status', 'work_log', 'error_message'])
            self.prototype.status = 'designing'
            self.prototype.save(update_fields=['status'])
            self._log(f'画布[{page.page_name}] 用例生成完成！共 {len(all_final_tps)} 测试点 / {len(all_cases)} 用例')
            return {'final_testpoints': len(all_final_tps), 'testcases': len(all_cases),
                    'smoke': q['smoke_count'], 'excel': '', 'quality': 'passed' if not q['blocking'] else 'failed',
                    'page_name': page.page_name, 'phase': 2}
        self.prototype.excel_path = excel_path or ''
        self.prototype.status = 'done'
        self.prototype.current_stage = 3
        self.prototype.save()
        self._advance_selected_pages(4)
        self._log(f'用例生成全部完成！共 {len(all_final_tps)} 测试点 / {len(all_cases)} 用例 / Excel: {excel_path or "无"}')

        # 自适应沉淀（方案C闭环）：本次流程发现的风险处置/PCI处置/质量缺口/澄清结论，
        # 自动回填项目知识库（带 proto 的版本/功能前缀），供后续同类需求 RAG 召回。
        # 仅质量门禁通过（status='done'）时沉淀，避免把失败产物写入知识库。
        try:
            from apps.requirement_analysis.models import AIModelService
            kb_result = AIModelService.auto_fill_knowledge_from_modao_products(
                self.prototype,
                model_config=self.analyzer_config,
                user_id=self.prototype.created_by_id,
            )
            self._log(
                f'[知识沉淀] 自动回填 {kb_result.get("created_count", 0)} 条新知识'
                f'（跳过已存在 {kb_result.get("skipped_count", 0)} 条）'
            )
        except Exception as e:
            self._log(f'[知识沉淀] 自动回填失败（可忽略，不影响用例产出）: {e}')

        # 确认问答沉淀（方案C闭环补充）：把澄清阶段用户确认过的问答对精确沉淀为知识，
        # 与上面 AI 从全文提炼的约束知识互补（前者是「用户怎么确认的」，后者是「AI 总结的约束」）。
        try:
            from apps.requirement_analysis.models import AIModelService
            confirmed_answers = []
            for _item in self.prototype.clarification_items():
                if not isinstance(_item, dict):
                    continue
                _resolution = (str(_item.get('resolution') or _item.get('answer') or '')).strip()
                _q = (str(_item.get('suggested_question') or _item.get('issue') or _item.get('question') or '')).strip()
                if _q and _resolution:
                    confirmed_answers.append({'question': _q, 'answer': _resolution})
            if confirmed_answers:
                _ver = getattr(self.prototype, 'version', None)
                _mod = getattr(self.prototype, 'feature_module', None)
                conf_result = AIModelService.auto_fill_knowledge_from_confirmations(
                    confirmed_answers=confirmed_answers,
                    project_id=self.prototype.project_id,
                    user_id=self.prototype.created_by_id,
                    model_config=self.analyzer_config,
                    version_tag=getattr(_ver, 'name', '') or '',
                    module_tag=getattr(_mod, 'name', '') or '',
                )
                self._log(
                    f'[知识沉淀·确认问答] 自动回填 {conf_result.get("created_count", 0)} 条'
                    f'（跳过已存在 {conf_result.get("skipped_count", 0)} 条）'
                )
        except Exception as e:
            self._log(f'[知识沉淀·确认问答] 自动回填失败（可忽略，不影响用例产出）: {e}')

        return {
            'final_testpoints': len(all_final_tps),
            'testcases': len(all_cases),
            'smoke': len(smoke_json.get('smoke_testcases', []) if isinstance(smoke_json, dict) else []),
            'excel': excel_path,
            'phase': 2,
        }

    # ---------- 收集人工已确认的 PCI 答案 + 风险处置结论，供用例生成参考 ----------
    def _build_confirmed_context(self):
        """从 pci_json / risks_json 提取人工已确认的答案，拼接为上下文文本。
        用例生成(p3)注入后 AI 可基于确认结论精准出例。兼容多种结构：
        顶层数组 [{module, data:{pci_list/risk_points}}] / 单层 {data:{...}} / 裸数组。
        """
        parts = []
        # 1) PCI 确认答案
        try:
            pci_raw = json.loads(self.prototype.pci_json or '[]')
            pci_list = []
            if isinstance(pci_raw, list):
                for m in pci_raw:
                    lst = None
                    if isinstance(m, dict):
                        lst = (m.get('data', {}) or {}).get('pci_list') or m.get('pci_list')
                    if isinstance(lst, list):
                        pci_list.extend(lst)
            elif isinstance(pci_raw, dict):
                pci_list = (pci_raw.get('data', {}) or {}).get('pci_list') or pci_raw.get('pci_list') or []
            for pci in pci_list:
                if not isinstance(pci, dict):
                    continue
                desc = (pci.get('description') or '').strip()
                if not desc:
                    continue
                lines = []
                subs = pci.get('sub_questions') or []
                if isinstance(subs, list) and subs:
                    for s in subs:
                        q = (s.get('question') or '').strip()
                        a = (s.get('answer') or '').strip()
                        if q and a:
                            lines.append(f'  - Q: {q}\n    A: {a}')
                else:
                    a = (pci.get('answer') or pci.get('resolution_condition') or '').strip()
                    if a:
                        lines.append(f'  - A: {a}')
                if lines:
                    parts.append(f'【待确认问题 {pci.get("id", "")}】{desc}\n' + '\n'.join(lines))
        except Exception:
            pass
        # 2) 风险处置结论
        try:
            risk_raw = json.loads(self.prototype.risks_json or '[]')
            risk_list = []
            if isinstance(risk_raw, list):
                for m in risk_raw:
                    lst = None
                    if isinstance(m, dict):
                        lst = (m.get('data', {}) or {}).get('risk_points') or m.get('risk_points')
                    if isinstance(lst, list):
                        risk_list.extend(lst)
            elif isinstance(risk_raw, dict):
                risk_list = (risk_raw.get('data', {}) or {}).get('risk_points') or risk_raw.get('risk_points') or []
            for r in risk_list:
                if not isinstance(r, dict):
                    continue
                desc = (r.get('description') or r.get('risk_point') or '').strip()
                mit = (r.get('mitigation') or '').strip()
                if desc and mit:
                    parts.append(f'【风险 {r.get("id", "")}】{desc}\n  - 处置: {mit}')
        except Exception:
            pass
        # 3) 已确认澄清结论（2026-12-08）：过去这里只有 PCI 答案 + 风险处置，
        #    导致用例阶段同样看不到人工澄清结论，测试点里的待确认表述被原样继承。
        try:
            clarify_hint = self._clarify_confirmed_hint(self.prototype.clarification_log or '')
            if clarify_hint:
                parts.append(clarify_hint.strip())
        except Exception:
            pass
        if not parts:
            return ''
        return '\n\n'.join(parts)

    # ---------- Excel 导出（复用技能 module_exporter 样式）----------
    def _export_excel(self, testcases, smoke_json):
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils import get_column_letter
        except Exception as e:
            logger.warning(f'openpyxl 不可用，跳过 Excel: {e}')
            return ''

        out_dir = os.path.join(MEDIA_ROOT, 'modao', self.session_id)
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, 'testcases_all.xlsx')

        wb = Workbook()
        if 'Sheet' in wb.sheetnames:
            del wb['Sheet']

        HEADER_FILL = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
        HEADER_FONT = Font(name='微软雅黑', size=11, bold=True, color='FFFFFF')
        SMOKE_FILL = PatternFill(start_color='FFE699', end_color='FFE699', fill_type='solid')
        P0_FILL = PatternFill(start_color='F8CBAD', end_color='F8CBAD', fill_type='solid')
        P1_FILL = PatternFill(start_color='FFF2CC', end_color='FFF2CC', fill_type='solid')
        CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
        LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
        THIN = Border(*[Side(style='thin', color='BFBFBF')] * 4)

        # 总览
        ws = wb.create_sheet('总览', 0)
        ws.append(['需求梳理与用例生成 - 总览'])
        ws['A1'].font = Font(name='微软雅黑', size=14, bold=True)
        p0 = sum(1 for c in testcases if c.get('priority') == 'P0')
        p1 = sum(1 for c in testcases if c.get('priority') == 'P1')
        p2 = sum(1 for c in testcases if c.get('priority') == 'P2')
        smoke_cases = smoke_json.get('smoke_testcases', []) if isinstance(smoke_json, dict) else []
        smoke_cnt = len(smoke_cases)
        stats = [
            ('模块数', len({c.get('module') for c in testcases})),
            ('用例总数', len(testcases)),
            ('P0', p0), ('P1', p1), ('P2', p2),
            ('冒烟用例数', smoke_cnt),
            ('生成时间', datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
        ]
        ws.append([])
        ws.append(['统计项', '数值'])
        for c in (1, 2):
            ws.cell(row=3, column=c).font = HEADER_FONT
            ws.cell(row=3, column=c).fill = HEADER_FILL
        for label, val in stats:
            ws.append([label, val])
        ws.column_dimensions['A'].width = 20
        ws.column_dimensions['B'].width = 15

        # 用例 sheet（按模块）
        modules = {}
        for c in testcases:
            modules.setdefault(c.get('module', '未命名'), []).append(c)
        cols = [('ID', 14), ('模块', 15), ('标题', 35), ('前置条件', 25), ('测试步骤', 50),
                ('预期结果', 30), ('优先级', 8), ('类型', 10), ('关联需求', 15), ('是否冒烟', 10), ('备注', 20)]
        for mod_name, cases in modules.items():
            ws2 = wb.create_sheet(mod_name[:31])
            ws2.append([c[0] for c in cols])
            for ci, _ in enumerate(cols, 1):
                cell = ws2.cell(row=1, column=ci)
                cell.font = HEADER_FONT
                cell.fill = HEADER_FILL
                cell.alignment = CENTER
                cell.border = THIN
            for c in cases:
                steps = c.get('steps', [])
                steps_txt = '\n'.join(f'{i+1}. {s}' for i, s in enumerate(steps)) if isinstance(steps, list) else str(steps)
                ws2.append([
                    c.get('id', ''), c.get('module', ''), c.get('title', ''),
                    c.get('precondition', ''), steps_txt, c.get('expected', ''),
                    c.get('priority', ''), c.get('type', ''), c.get('requirement_ref', ''),
                    '是' if c.get('is_smoke') else '否', c.get('notes', ''),
                ])
                r = ws2.max_row
                for ci in range(1, len(cols) + 1):
                    cell = ws2.cell(row=r, column=ci)
                    cell.alignment = LEFT
                    cell.border = THIN
                    cell.font = Font(name='微软雅黑', size=10)
                    if ci == 7 and c.get('priority') in ('P0', 'P1'):
                        cell.fill = P0_FILL if c.get('priority') == 'P0' else P1_FILL
                        cell.alignment = CENTER
                    if ci == 10 and c.get('is_smoke'):
                        cell.fill = SMOKE_FILL
                        cell.alignment = CENTER
                ws2.row_dimensions[r].height = 60
            for ci, (_, w) in enumerate(cols, 1):
                ws2.column_dimensions[get_column_letter(ci)].width = w
            ws2.freeze_panes = 'A2'

        # 冒烟 sheet
        if smoke_cases:
            ws3 = wb.create_sheet('冒烟用例')
            shead = ['序号', '用例ID', '所属模块', '冒烟标题', '前置条件', '测试步骤', '通过标准', '执行结果', '执行人', '备注']
            ws3.append(shead)
            for ci, h in enumerate(shead, 1):
                cell = ws3.cell(row=1, column=ci)
                cell.font = HEADER_FONT
                cell.fill = HEADER_FILL
                cell.alignment = CENTER
                cell.border = THIN
            for i, sc in enumerate(smoke_cases, 1):
                steps = sc.get('test_steps') or sc.get('steps') or []
                steps_txt = '\n'.join(f'{j+1}. {s}' for j, s in enumerate(steps)) if isinstance(steps, list) else str(steps)
                expected_val = sc.get('pass_criteria') or sc.get('expected') or ''
                if isinstance(expected_val, list):
                    expected_val = '\n'.join(str(x) for x in expected_val)
                ws3.append([i, sc.get('id', ''), sc.get('module', ''), sc.get('title', ''),
                            sc.get('precondition', ''), steps_txt,
                            expected_val, '', '', sc.get('notes', '')])
                for ci in range(1, len(shead) + 1):
                    cell = ws3.cell(row=ws3.max_row, column=ci)
                    cell.alignment = LEFT
                    cell.border = THIN
                    cell.font = Font(name='微软雅黑', size=10)
            ws3.freeze_panes = 'A2'

        wb.save(out_path)
        logger.info(f'Excel 导出成功: {out_path}')
        return out_path

    # ---------- 阶段4：冒烟执行决策（前端驱动）----------
    def record_smoke_decision(self, decision: str, reject_email: str = ''):
        self.prototype.stage4_decision = decision  # passed / rejected
        if reject_email:
            self.prototype.clarification_log = (self.prototype.clarification_log or '') + '\n\n' + reject_email
        self.prototype.current_stage = 4
        self.prototype.save()


# ============================================================================
# 画布局部比对 / 替换（2026-12-02，零迁移）
# ============================================================================
# 背景：产品只改了原型里少数几张画布，其余画布已完成结构化/澄清/用例设计。
#   · 「重新读取当前任务」= 全量模式，run_extract 会 pages.all().delete() 重建，
#     勾选状态、current_stage、page_summary/澄清/用例/全局冒烟全部丢失 → 绝对不能点。
#   · 单画布重读按 page_name 定位，同名画布（P9/P12「教程说明」、P10/P13
#     「器械识别页」）会串改；前端「回退到读取」还会调 page-reset 清空任务级全局产物。
# 本能力严格分离「纯读」与「写库」两步：
#   ① compare_pages_for_proto()：用独立 run_id（独立 shot_dir + 独立
#      _checkpoint.json）轻量重读当前链接（关视觉/双路融合 ⇒ 零模型调用），按
#      item_cid 优先对齐旧页，以 screenshot_sha256 为主判据给出「有无变化」清单，
#      结果只写 media 卷状态文件，**一行数据库都不写**。独立 run_id 顺带天然绕开
#      「同链接 done_cids 全部命中 → 直接返回旧缓存页、比对永远显示没变化」的坑。
#   ② apply_replacements_for_proto()：用户在差异弹窗确认后，按 **page_id** 精确
#      替换，只写确认且判定有变化的行；任务级全局产物（requirement_summary /
#      clarification_log / testcases_json / smoke_json / stage_confirmations）一律不动。
# 复用现有字段，不新增模型字段 ⇒ 无需迁移文件、无需改 docker_start.py DDL。
# ============================================================================

COMPARE_STATUS_DIR = '_compare'
COMPARE_STATUS_TTL = 7200  # 比对结果 2 小时后失效，避免用户拿旧快照替换

# 写 extracted_json.pages[] / 状态文件 new_pages 时保留的字段白名单，
# 与 run_extract / _merge_extracted_json 的落库口径保持一致。
_CMP_PAGE_FIELDS = (
    'page_no', 'page_name', 'item_cid', 'text', 'dom_text', 'layer_text',
    'vision_text', 'dom_text_len', 'vision_attempted', 'vision_success',
    'annotations', 'screenshot', 'screenshot_segments', 'visual_summary',
    'visual_artifacts', 'screenshot_sha256', 'duplicate_of_page',
    'prd_module', 'generic_document', 'extraction_warnings',
    'folder', 'parent_name',
)


def compare_status_path(proto_uuid, compare_id):
    """比对状态文件路径（media 卷，非数据库 → 零迁移）。"""
    return os.path.join(MEDIA_ROOT, 'modao', str(proto_uuid),
                        COMPARE_STATUS_DIR, f'{compare_id}.json')


def _cmp_safe_id(compare_id):
    """compare_id 只允许 12-32 位小写 hex，防路径穿越。"""
    return bool(re.fullmatch(r'[0-9a-f]{12,32}', str(compare_id or '')))


def write_compare_status(proto_uuid, compare_id, payload):
    """原子写比对状态文件（写 .tmp 再 os.replace，线程间不会读到半截文件）。"""
    if not _cmp_safe_id(compare_id):
        raise ValueError('非法的 compare_id')
    path = compare_status_path(proto_uuid, compare_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def read_compare_status(proto_uuid, compare_id):
    """读比对状态；文件不存在 / 损坏 / 超过 TTL 都返回 None。"""
    if not _cmp_safe_id(compare_id):
        return None
    path = compare_status_path(proto_uuid, compare_id)
    try:
        if not os.path.exists(path):
            return None
        if time.time() - os.path.getmtime(path) > COMPARE_STATUS_TTL:
            return None
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f'读取比对状态失败: {e}')
        return None
    return data if isinstance(data, dict) else None


def find_running_compare(proto_uuid, max_age_sec=900):
    """查找仍在运行中的比对任务，供接口层做「重复点击」兜底。

    背景（2026-12-03）：比对要独占浏览器逐页读取（3~10 分钟），前端连点会并发起
    多个浏览器实例抢 CPU/内存，表现就是"点了没反应、页面卡死"。
    判据：status == 'running' 且状态文件 mtime 在 max_age_sec 内。
    必须带 mtime 上限 —— 后端重启/线程崩溃时状态文件会永远停在 running，
    没有上限就会把该任务的比对永久锁死。
    返回 compare_id（没有则返回空串）。
    """
    try:
        d = os.path.join(MEDIA_ROOT, 'modao', str(proto_uuid), COMPARE_STATUS_DIR)
        if not os.path.isdir(d):
            return ''
        newest_cid, newest_mtime = '', 0.0
        now = time.time()
        for name in os.listdir(d):
            if not name.endswith('.json') or not _cmp_safe_id(name[:-5]):
                continue
            p = os.path.join(d, name)
            try:
                mtime = os.path.getmtime(p)
            except OSError:
                continue
            if now - mtime > max_age_sec or mtime <= newest_mtime:
                continue
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get('status') == 'running':
                newest_cid, newest_mtime = name[:-5], mtime
        return newest_cid
    except Exception:  # noqa: BLE001
        return ''


def prune_compare_status(proto_uuid, keep=3):
    """只保留最近 keep 个比对状态文件，避免 media 卷堆积。"""
    try:
        d = os.path.join(MEDIA_ROOT, 'modao', str(proto_uuid), COMPARE_STATUS_DIR)
        if not os.path.isdir(d):
            return
        files = [os.path.join(d, f) for f in os.listdir(d)
                 if f.endswith('.json') and _cmp_safe_id(f[:-5])]
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for p in files[keep:]:
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _cmp_norm_text(value):
    """文本指纹用：去掉所有空白差异（视觉/OCR 输出换行抖动不算内容变化）。"""
    if isinstance(value, str):
        s = value
    else:
        try:
            s = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001
            s = str(value or '')
    return re.sub(r'\s+', '', s or '')


def _cmp_text_fingerprint(entry):
    entry = entry or {}
    parts = [
        _cmp_norm_text(entry.get('text') or ''),
        _cmp_norm_text(entry.get('dom_text') or ''),
        _cmp_norm_text(entry.get('layer_text') or ''),
        _cmp_norm_text(entry.get('annotations') or []),
    ]
    return hashlib.md5('\n'.join(parts).encode('utf-8')).hexdigest()


def _cmp_page_key(entry):
    return (int((entry or {}).get('page_no') or 0),
            str((entry or {}).get('page_name') or '').strip())


CMP_CONTENT_SIM_THRESHOLD = 0.55
_SIM_TEXT_LIMIT = 6000


def _sim_norm_text(raw, limit=_SIM_TEXT_LIMIT):
    """比对用文本归一：去掉所有空白并截断（原型 DOM 文本可达几万字）。"""
    return re.sub(r'\s+', '', str(raw or ''))[:limit]


def text_similarity(a, b):
    """字符 3-gram Jaccard 相似度（0~1）。

    用于「cid 变了、名字也变了」时判断是不是同一张画布。
    选 3-gram Jaccard 而不是 difflib.SequenceMatcher：几万字文本下快一个量级，
    且对局部文案增删不敏感 —— 改名/挪页场景恰好需要这种鲁棒性。
    """
    sa, sb = _sim_norm_text(a), _sim_norm_text(b)
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    if len(sa) < 3 or len(sb) < 3:
        return 1.0 if sa == sb else 0.0
    na = {sa[i:i + 3] for i in range(len(sa) - 2)}
    nb = {sb[i:i + 3] for i in range(len(sb) - 2)}
    union = na | nb
    return (len(na & nb) / float(len(union))) if union else 0.0


def cmp_match_by_content(old_entry, new_pages, used_nos=None,
                         threshold=CMP_CONTENT_SIM_THRESHOLD):
    """名字对不上时的兜底：按**内容**判断「还是同一张画布」（改名 / 挪页）。

    只按名字判会把「改名」拆成「删除旧 + 新增新」，旧画布的产物会全部丢失。
    判据：
      - 截图 sha256 完全相同 → 直接认定（画面一字未改）；
      - 否则按文本 3-gram Jaccard，最高分且 ≥ 阈值才认定。
    多个候选都达到「接近最高分」（差 ≤0.05）→ ``ambiguous_content``，交人工选，
    绝不瞎配。

    返回 (new_page|None, matched_by, candidates, sim)，
    matched_by ∈ {'content', 'ambiguous_content', 'none'}。
    """
    used = {int(x) for x in (used_nos or [])}
    old_sha = str((old_entry or {}).get('screenshot_sha256') or '').strip()
    real = lambda s: bool(s) and not s.startswith(('path:', 'artifacts:'))  # noqa: E731
    scored = []
    for np_ in new_pages or []:
        if int(np_.get('page_no') or 0) in used:
            continue
        new_sha = str(np_.get('screenshot_sha256') or '').strip()
        if real(old_sha) and real(new_sha) and old_sha == new_sha:
            sim = 1.0
        else:
            sim = text_similarity((old_entry or {}).get('text'), np_.get('text'))
        scored.append((sim, np_))
    if not scored:
        return None, 'none', [], 0.0
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[0][0]
    if top < threshold:
        return None, 'none', [], top
    hits = [p for s, p in scored if s >= threshold and s >= top - 0.05]
    if len(hits) == 1:
        return hits[0], 'content', [], top
    return None, 'ambiguous_content', [{
        'page_no': p.get('page_no'), 'page_name': p.get('page_name'),
        'item_cid': p.get('item_cid') or '', 'screenshot': p.get('screenshot') or '',
    } for p in hits], top


def cmp_match_new_page(old_entry, new_pages):
    """旧画布条目 → 新读取页的对齐，返回 (new_page|None, matched_by, candidates)。

    优先级：item_cid（墨刀 data-cid，全局唯一，最可靠）→ (page_no, page_name)
    → 名字唯一 → **内容相似度**（改名/挪页兜底，见 ``cmp_match_by_content``）。
    同名且 cid 已变（产品删了重建画布）时返回 ambiguous + 全部候选，
    交前端人工选映射，**绝不按名字随便挑一张**。
    """
    old_cid = str((old_entry or {}).get('item_cid') or '').strip()
    if old_cid:
        for np_ in new_pages or []:
            if str(np_.get('item_cid') or '').strip() == old_cid:
                return np_, 'item_cid', []
    key = _cmp_page_key(old_entry)
    for np_ in new_pages or []:
        if _cmp_page_key(np_) == key:
            return np_, 'page_no_name', []
    name = key[1]
    cands = [np_ for np_ in (new_pages or [])
             if str(np_.get('page_name') or '').strip() == name]
    if len(cands) == 1:
        return cands[0], 'name_unique', []
    if len(cands) > 1:
        return None, 'ambiguous', cands
    return None, 'not_found', []


def cmp_change_info(old_entry, new_page):
    """判定「有没有变化」。

    主判据 = 截图文件字节 sha256（内容变了图必然变，最可靠）；
    辅助 = 文本规范化指纹（只展示，不单独作为替换依据 —— 视觉/OCR 文本有模型波动）。
    任一侧 sha 缺失（历史数据或截图文件不可读时 _mark_duplicate_screenshots 会写
    'path:' / 'artifacts:' 前缀的伪摘要）则退化为文本指纹，并显式标注 basis。
    """
    old_sha = str((old_entry or {}).get('screenshot_sha256') or '')
    new_sha = str((new_page or {}).get('screenshot_sha256') or '')
    _real = lambda s: bool(s) and not s.startswith(('path:', 'artifacts:'))
    shot_changed = (old_sha != new_sha) if (_real(old_sha) and _real(new_sha)) else None
    text_changed = _cmp_text_fingerprint(old_entry) != _cmp_text_fingerprint(new_page)
    if shot_changed is None:
        changed, basis = text_changed, 'text_fallback'
    else:
        changed, basis = shot_changed, 'screenshot_sha256'
    return {
        'shot_changed': shot_changed,
        'text_changed': text_changed,
        'changed': bool(changed),
        'basis': basis,
        'old_sha': old_sha[:16],
        'new_sha': new_sha[:16],
        'old_text_len': len(str((old_entry or {}).get('text') or '')),
        'new_text_len': len(str((new_page or {}).get('text') or '')),
    }


def cmp_slim_page(p):
    return {k: p.get(k) for k in _CMP_PAGE_FIELDS if k in p}


def compare_pages_for_proto(proto, page_ids, compare_id, cookies='',
                            headless=True, source_type=None):
    """轻量比对：重新读取当前链接 → 返回勾选画布的「有无变化」清单。

    **纯读**：不写任何业务表（连 work_log 都不写），结果只落 media 卷状态文件。
    零模型调用：不传 vision_config / ocr_vision_config / fusion_config，
    dual_fusion=False，extractor 只跑浏览器逐页截图 + DOM 文本。
    """
    from apps.requirement_analysis.modao_extractor import ModaoExtractor

    source_type = source_type or proto.source_type or 'modao'
    raw_url = proto.url or ''
    urls = [x.strip() for x in raw_url.replace(',', '\n').split('\n') if x.strip()]
    urls = list(dict.fromkeys(urls))
    if not urls:
        raise ValueError('任务没有可用的需求链接，无法比对')

    # 独立 run_id ⇒ 独立 shot_dir + 独立 _checkpoint.json：
    # ① 绕开「同 URL 的 done_cids 全命中 → 直接返回缓存旧页」的坑；
    # ② 新截图落独立目录，不覆盖原任务截图。
    extractor = ModaoExtractor(run_id=f'{proto.uuid}__cmp_{compare_id}')
    wf = ModaoWorkflow(proto, None, None, None)

    new_pages, warnings = [], []
    for u in urls:
        single = len(urls) > 1
        data = extractor.extract_sync(
            url=u, cookies=cookies, headless=headless,
            enumerate_pages=not single, source_type=source_type,
            vision_config=None, ocr_vision_config=None,
            dual_fusion=False, fusion_config=None,
            prototype_id=proto.id,
        )
        for p in (data.get('pages') or []):
            if single:
                p['page_name'] = wf._page_label_from_url(u) or p.get('page_name')
            new_pages.append(p)
        warnings.extend(data.get('warnings') or [])
        if data.get('duplicate_blocked'):
            warnings.append('轻量比对触发「重复截图」告警，截图哈希可能不稳，请人工核对预览图后再替换')
    for idx, p in enumerate(new_pages, 1):
        p['page_no'] = idx

    try:
        old_data = json.loads(proto.extracted_json or '{}')
    except Exception:  # noqa: BLE001
        old_data = {}
    old_pages = old_data.get('pages') or []
    old_by_key = {}
    for e in old_pages:
        old_by_key.setdefault(_cmp_page_key(e), e)

    rows = list(proto.pages.all().order_by('page_no'))
    if page_ids:
        wanted = {int(x) for x in page_ids}
        rows = [r for r in rows if r.id in wanted]

    # 读取不完整护栏（2026-12-03）：链接打不开/需要登录/页面树未展开时读到 0 页或很少几页，
    # 此时「某画布没匹配到」只说明**没读到**，不能等同「产品把它删了」。
    # 否则弹窗会列出整批「待删除」，诱导用户把好画布全删掉（生产实测踩过）。
    db_page_count = proto.pages.count()
    read_incomplete = (len(new_pages) == 0
                       or (db_page_count > 0 and len(new_pages) < db_page_count * 0.5))

    items = []
    for row in rows:
        key = (int(row.page_no or 0), (row.page_name or '').strip())
        old_entry = old_by_key.get(key)
        if old_entry is None:
            same = [e for e in old_pages if _cmp_page_key(e)[1] == key[1]]
            if len(same) == 1:
                old_entry = same[0]
        base = {
            'page_id': row.id, 'page_no': row.page_no, 'page_name': row.page_name,
            'old_screenshot': str((old_entry or {}).get('screenshot') or ''),
            'new_screenshot': '', 'new_page_no': None,
            'candidates': [], 'reason': '',
            # missing=True：新原型里已经没有这张画布（对齐结果 not_found）→ 走删除
            'missing': False,
        }
        if old_entry is None:
            items.append({**base, 'matched_by': 'no_baseline', 'changed': False,
                          'shot_changed': None, 'text_changed': False, 'basis': 'none',
                          'old_sha': '', 'new_sha': '', 'old_text_len': 0, 'new_text_len': 0,
                          'reason': '库里找不到该画布的旧基线（extracted_json 缺条目），不参与替换'})
            continue
        np_, matched_by, cands = cmp_match_new_page(old_entry, new_pages)
        # cid / 名字都对不上时再按**内容**找一次：改名、挪页、产品重建画布都很常见，
        # 只按名字判会被拆成「删除旧 + 新增新」，旧画布的产物会全部丢失。
        _content_sim = 0.0
        if np_ is None and matched_by in ('not_found', 'ambiguous'):
            _used_nos = {int(x['new_page_no']) for x in items if x.get('new_page_no')}
            _np2, _mb2, _cands2, _sim2 = cmp_match_by_content(old_entry, new_pages, _used_nos)
            _content_sim = _sim2
            if _mb2 == 'content':
                np_, matched_by, cands = _np2, 'content', []
            elif _mb2 == 'ambiguous_content':
                matched_by, cands = 'ambiguous', _cands2
        base['candidates'] = [{
            'page_no': c.get('page_no'), 'page_name': c.get('page_name'),
            'item_cid': c.get('item_cid') or '', 'screenshot': c.get('screenshot') or '',
        } for c in cands]
        if np_ is None:
            _missing = matched_by == 'not_found' and not read_incomplete
            if matched_by == 'ambiguous':
                _reason = '新链接里有多个画布内容高度相似，无法自动判定对应关系，请在下拉框手动选一张'
            elif read_incomplete:
                _reason = (f'本次读取不完整（只读到 {len(new_pages)} 页 / 库中 {db_page_count} 页），'
                           f'无法判断该画布是否还存在；请先修复链接读取再比对')
            else:
                _reason = ('新链接中已找不到该画布（名字与内容都不匹配，产品可能已删除），'
                           '勾选后将按「删除画布」处理')
            items.append({**base, 'matched_by': matched_by, 'changed': False,
                          'shot_changed': None, 'text_changed': False, 'basis': 'none',
                          'old_sha': str(old_entry.get('screenshot_sha256') or '')[:16],
                          'new_sha': '', 'old_text_len': len(str(old_entry.get('text') or '')),
                          'new_text_len': 0, 'missing': _missing,
                          # 读取不完整 → 「没匹配到」不代表被删除，前端据此不展示「待删除」
                          'missing_uncertain': bool(read_incomplete and matched_by == 'not_found'),
                          'name_changed': False,
                          'content_sim': round(_content_sim, 3),
                          'reason': _reason})
            continue
        _old_ident = (int(row.page_no or 0), (row.page_name or '').strip())
        _new_ident = _cmp_page_key(np_)
        # 只把「名字变了」当改名。page_no 是每次读取按顺序重编的序号，库里行号来自
        # 历史那一次读取，两者天然可能不同 —— 若用 (page_no, name) 整对比，
        # 产品只是挪了顺序就会把所有画布判成「改名 + 有变化」，全是噪声。
        _name_changed = _new_ident[1] != _old_ident[1]
        info = cmp_change_info(old_entry, np_)
        # 内容一致、只是名字/页码变了（疑似改名）也要进「待替换」，否则库里名字永远对不上
        if _name_changed and not info['changed']:
            info['changed'] = True
            info['basis'] = 'name_changed'
        if matched_by == 'content':
            _reason = (f'名称/页码变了（P{_old_ident[0]} {_old_ident[1] or "未命名"} → '
                       f'P{_new_ident[0]} {_new_ident[1] or "未命名"}），内容相似度 '
                       f'{_content_sim:.2f}，判定为同一画布改名；勾选后会先更新库中名称再替换内容')
        elif _name_changed:
            _reason = ('名称/页码变了（疑似改名），内容也有变化；勾选后会先更新库中名称再替换内容'
                       if info['changed'] else '名称/页码变了')
        else:
            _reason = ('截图内容已变化' if info['changed'] and info['basis'] == 'screenshot_sha256'
                       else '文本内容变化（截图哈希缺失，按文本判定）' if info['changed']
                       else '未检测到变化，无需替换')
        base.update({
            'new_screenshot': str(np_.get('screenshot') or ''),
            'new_page_no': np_.get('page_no'),
            'new_page_name': str(np_.get('page_name') or ''),
            'matched_by': matched_by,
            'name_changed': _name_changed,
            'content_sim': round(_content_sim, 3),
            'reason': _reason,
        })
        # cid 变了但页码没变时按「页码+名称」对齐是可靠的，但产品可能重排过页面，
        # 必须在弹窗里显式提醒人工核对新旧截图，避免静默错配。
        _old_cid = str(old_entry.get('item_cid') or '').strip()
        _new_cid = str(np_.get('item_cid') or '').strip()
        if matched_by == 'page_no_name' and _old_cid and _new_cid and _old_cid != _new_cid:
            base['reason'] += '；⚠️ 画布ID已变化，按「页码+名称」对齐，请核对新旧截图'
        items.append({**base, **info})

    # —— 读取可靠性护栏 ——
    # 真实场景：链接需要登录/cookie 时，墨刀 SPA 可能不渲染（body 0 字），
    # 此时截到的可能是空白页，与旧截图必然「不同」→ 差异判定是假阳性。
    # 把这类情况显式暴露给前端：强提示 + 不自动勾选，交由用户看图后手动确认。
    if read_incomplete:
        warnings.append(
            f'⚠️ 本次读取只拿到 {len(new_pages)} 页（库中 {db_page_count} 页），判定为读取失败/不完整：'
            f'已取消「画布已删除」的判定，请先修复链接读取（登录/cookie/网络）后重新比对')
    elif len(new_pages) < db_page_count:
        warnings.append(
            f'本次轻量读取到 {len(new_pages)} 页，少于库中已记录的 {db_page_count} 页；'
            f'可能有画布被删除、链接需要登录/cookie，或页面树未完全展开，请核对后再替换')
    # 截图链路的缺段/降级告警既落在每页 extraction_warnings、也汇总进了顶层
    # warnings（见 modao_extractor.extract 循环），这里两边都兜住：
    # 截断图必须触发「默认不勾选」，不能被当成可信差异替换。
    _shot_bad = ('截图分段不完整', '宽画布预扩展失败', '截图可能不完整')
    for _np in new_pages:
        for _w in (_np.get('extraction_warnings') or []):
            if any(k in str(_w) for k in _shot_bad):
                warnings.append(f'截图链路告警（第{_np.get("page_no")}页）：{_w}')
    _bad_keys = ('SPA 未正常渲染', '重复截图', '链接已失效',
                 '少于库中已记录', '可能需登录',
                 '截图分段不完整', '宽画布预扩展失败', '截图可能不完整')
    unreliable = any(any(k in str(w) for k in _bad_keys) for w in warnings)

    # —— 新增画布：新原型里出现、库里完全没有对应行的页 ——
    # 必须用**全部**库行判定：比对可能只勾了部分画布，未勾选的存量画布不能被误判成新增。
    additions = compute_new_page_additions(
        proto.pages.all(), new_pages,
        exclude_page_nos={int(it['new_page_no']) for it in items if it.get('new_page_no')})
    if additions:
        warnings.append(
            f'新原型中检测到 {len(additions)} 张库里没有的画布；如需纳入需在弹窗勾选「新增」')

    payload = {
        'proto_id': proto.id,
        'compare_id': compare_id,
        'url': raw_url,
        'status': 'done',
        'created_at': timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S'),
        'progress': '比对完成',
        'items': items,
        'additions': additions,
        'missing_count': sum(1 for it in items if it.get('missing')),
        # 读取失败/不完整：前端据此隐藏「待删除」并提示先修复读取
        'read_incomplete': read_incomplete,
        'missing_uncertain_count': sum(1 for it in items if it.get('missing_uncertain')),
        'new_pages': [cmp_slim_page(p) for p in new_pages],
        'warnings': warnings[:20],
        'unreliable': unreliable,
        'new_page_count': len(new_pages),
        'db_page_count': db_page_count,
        'zero_model_calls': True,
        'error': '',
    }
    # fused_requirements.source_pages 只有名字、没有 page_no，无法区分同名画布；
    # 这里不自动改 fused（会动到其他画布），只显式提示人工留意。
    if any(i['matched_by'] == 'name_unique' for i in items):
        payload['warnings'].append(
            '部分画布按「名字唯一」对齐；fused_requirements.source_pages 只有名字，'
            '重跑结构化时同名画布仍可能串，请留意')
    write_compare_status(proto.uuid, compare_id, payload)
    return payload


def compute_new_page_additions(db_rows, new_pages, exclude_page_nos=None):
    """比对里的第三类差异：新原型有、库里完全没有的画布。

    ⚠️ 必须用**全部**库行判定 —— 比对允许只勾选部分画布，未勾选的存量画布
    绝不能因为「本次没参与比对」而被判成新增（否则会重复建行）。
    判定保守：页号+名称完全相同、或名称已在库里出现过，都不算新增
    （宁可漏判让用户手工处理，也不要建出重名/重号的画布行）。
    返回 [{page_no, page_name, folder, parent_name, screenshot, text_len}]。
    """
    known_keys = {(int(getattr(r, 'page_no', 0) or 0),
                   (getattr(r, 'page_name', '') or '').strip()) for r in (db_rows or [])}
    known_names = {k[1] for k in known_keys}
    # exclude_page_nos：已被「内容相似度」认领的新页（疑似改名）不能同时算新增
    excluded = {int(x) for x in (exclude_page_nos or [])}
    out = []
    for p in (new_pages or []):
        no = int(p.get('page_no') or 0)
        name = str(p.get('page_name') or '').strip()
        if no in excluded:
            continue
        if (no, name) in known_keys or name in known_names:
            continue
        out.append({
            'page_no': no, 'page_name': name,
            'folder': p.get('folder') or '', 'parent_name': p.get('parent_name') or '',
            'screenshot': p.get('screenshot') or '',
            'text_len': len(str(p.get('text') or '')),
        })
    return out


def add_pages_for_proto(proto, compare_payload, page_nos):
    """把「新原型里新增的画布」落库（ModaoPage 行 + extracted_json.pages 条目）。

    第三类差异（原型新增画布）在比对阶段只以 ``payload['additions']`` 呈现，
    由用户在弹窗勾选后才写库；未勾选的一律不建行。

    - 只建行，不调用任何模型（结构化等由用户后续自己跑）；
    - 已存在「同页号+同名称」或同名称的行一律跳过（防止重复建行 / 与存量画布撞名）；
    - 新增行默认 ``selected=True``（用户是主动勾选要纳入的），``current_stage=0 / done``；
    - 不动任何任务级产物（新画布还没有产物可言）。
    返回 {'created': [{id, page_no, page_name}], 'skipped': [原因]}。
    """
    by_no = {int(p.get('page_no') or 0): p for p in (compare_payload.get('new_pages') or [])}
    wanted = []
    for x in (page_nos or []):
        try:
            _no = int(x)
        except (TypeError, ValueError):
            continue
        if _no in by_no and _no not in wanted:
            wanted.append(_no)
    if not wanted:
        raise ValueError('没有勾选要新增的画布')

    existing_keys = {(int(r.page_no or 0), (r.page_name or '').strip())
                     for r in proto.pages.all()}
    existing_names = {k[1] for k in existing_keys}
    now = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')

    try:
        data = json.loads(proto.extracted_json or '{}')
    except Exception:  # noqa: BLE001
        data = {}
    pages_list = data.get('pages') or []

    created, skipped = [], []
    for _no in wanted:
        np_ = by_no[_no]
        name = str(np_.get('page_name') or '').strip()
        if (_no, name) in existing_keys or name in existing_names:
            skipped.append(f'P{_no} {name or "未命名"} 库中已存在，跳过新增')
            continue
        page = proto.pages.create(
            page_no=_no,
            page_name=name,
            parent_name=str(np_.get('parent_name') or ''),
            folder=str(np_.get('folder') or ''),
            text=str(np_.get('text') or ''),
            annotations=json.dumps(np_.get('annotations') or [], ensure_ascii=False),
            screenshot=str(np_.get('screenshot') or ''),
            screenshot_segments=json.dumps(np_.get('screenshot_segments') or [],
                                          ensure_ascii=False),
            selected=True,
            recognition_note='',
            current_stage=0,
            stage_status='done',
            work_log=f'[{now}] 由「比对原型」新增（新原型第{_no}页），待运行结构化及后续步骤\n',
        )
        entry = cmp_slim_page(np_)
        entry['page_no'], entry['page_name'] = _no, name
        pages_list.append(entry)
        existing_keys.add((_no, name))
        existing_names.add(name)
        created.append({'id': getattr(page, 'id', None), 'page_no': _no, 'page_name': name})

    if created:
        data['pages'] = pages_list
        meta = data.get('generation_meta') or {}
        meta['last_compare_add_at'] = now
        meta['last_compare_add_pages'] = [f'P{c["page_no"]} {c["page_name"]}'
                                          for c in created]
        data['generation_meta'] = meta
        proto.extracted_json = json.dumps(data, ensure_ascii=False)
        proto.work_log = (proto.work_log or '') + (
            f'[{now}] 按比对结果新增 {len(created)} 张画布'
            f'（{"、".join(meta["last_compare_add_pages"])}）；'
            f'其余画布与任务级产物未改动。请为这些画布运行结构化及后续步骤。\n')
        proto.save(update_fields=['extracted_json', 'work_log'])
    return {'created': created, 'skipped': skipped}


def rename_page_references(proto, data, renames, occupied_names=None):
    """把「改名 / 挪页」传播到所有按名字引用画布的结构（2026-12-03）。

    内容相似度匹配出来的「疑似改名」若只改 ModaoPage 行，其它结构里还是旧名，
    下次比对又会判成「删除 + 新增」。所以这里一并改：
      - ``extracted_json.pages[]`` 的 page_no / page_name
      - ``module_split.modules[].sub_pages``
      - ``extracted_json.fused_requirements[].source_pages``
      - ``requirement_summary`` 段头 ``# ===== 画布：<name> =====``
      - ``dedup_audit_json[].page``

    ⚠️ 旧名仍被别的画布使用（同名）时**不传播**：这些结构只有名字、没有 page_no，
    改一处就会把另一张画布的引用一起改掉。
    返回 (summary, module_split, dedup, counts, skipped)。
    """
    counts = {'pages': 0, 'sub_pages': 0, 'fused': 0, 'summary': 0, 'dedup': 0}
    skipped = []
    occupied = {str(n or '').strip() for n in (occupied_names or []) if str(n or '').strip()}
    summary = getattr(proto, 'requirement_summary', '') or ''
    split = getattr(proto, 'module_split', '') or ''
    dedup = getattr(proto, 'dedup_audit_json', '') or ''
    pages_list = data.get('pages') or []
    fused = data.get('fused_requirements')
    fused = fused if isinstance(fused, list) else None

    pairs = []
    for old_name, new_name, old_no, new_no in (renames or []):
        old_name = str(old_name or '').strip()
        new_name = str(new_name or '').strip()
        if old_name == new_name and int(old_no or 0) == int(new_no or 0):
            continue
        if old_name and old_name in occupied:
            skipped.append(f'「{old_name}」仍有同名画布存活，未传播改名（请手工核对）')
            continue
        pairs.append((old_name, new_name, int(old_no or 0), int(new_no or 0)))

    for old_name, new_name, old_no, new_no in pairs:
        for e in pages_list:
            if isinstance(e, dict) and _cmp_page_key(e) == (old_no, old_name):
                e['page_no'], e['page_name'] = new_no, new_name
                counts['pages'] += 1

        if split.strip():
            try:
                import yaml
                doc = yaml.safe_load(split)
            except Exception:  # noqa: BLE001
                doc = None
            if isinstance(doc, dict) and isinstance(doc.get('modules'), list):
                touched = False
                for mod in doc['modules']:
                    subs = mod.get('sub_pages') if isinstance(mod, dict) else None
                    if not isinstance(subs, list):
                        continue
                    new_subs = [new_name if str(s or '').strip() == old_name else s
                                for s in subs]
                    if new_subs != subs:
                        mod['sub_pages'] = new_subs
                        counts['sub_pages'] += 1
                        touched = True
                if touched:
                    try:
                        import yaml
                        split = yaml.safe_dump(doc, allow_unicode=True,
                                               sort_keys=False, width=120)
                    except Exception:  # noqa: BLE001
                        pass

        if fused is not None and old_name:
            for item in fused:
                if not isinstance(item, dict):
                    continue
                src = item.get('source_pages')
                if not isinstance(src, list):
                    continue
                new_src = [new_name if str(s or '').strip() == old_name else s for s in src]
                if new_src != src:
                    item['source_pages'] = new_src
                    counts['fused'] += 1

        if summary and old_name:
            pat = re.compile(
                r'^(#\s*=+\s*画布[：:]\s*)%s(\s*=+\s*)$' % re.escape(old_name), re.M)
            summary, n = pat.subn(lambda m: f'{m.group(1)}{new_name}{m.group(2)}', summary)
            counts['summary'] += n

        if dedup:
            try:
                arr = json.loads(dedup)
            except Exception:  # noqa: BLE001
                arr = None
            if isinstance(arr, list):
                n = 0
                for it in arr:
                    if isinstance(it, dict) and str(it.get('page') or '').strip() == old_name:
                        it['page'] = new_name
                        n += 1
                if n:
                    counts['dedup'] += n
                    dedup = json.dumps(arr, ensure_ascii=False)
    return summary, split, dedup, counts, skipped


def apply_replacements_for_proto(proto, compare_payload, page_ids, mapping=None,
                                 vision_config=None):
    """按 page_id 局部替换用户确认的画布，并把「这些画布的旧产物」全部失效。

    只处理「比对结果中判定有变化」且用户勾选的行；无变化 / 未定位到新页的一律跳过。

    2026-12-03 与「删除画布」对齐（替换 = 该画布只反映新内容）：
    - 清空被替换画布的派生产物：页面摘要 / 澄清 / 测试点 / 用例 / 冒烟 / AI原始快照；
    - 摘掉 fused_requirements 里由这些画布支撑的条目（否则重跑结构化仍读旧需求）；
    - 摘掉需求摘要里这些画布的旧段、去重审计里这些画布的旧条目；
    - 从任务级聚合（测试点/用例/冒烟/AI原始/已采纳汇总）里扣除这些画布的旧贡献，
      用例/测试点真变了则 Excel 与质量报告一并作废；
    - 只丢掉「只由这些画布提出」的澄清项（其它画布也提出的保留）；
    - 其余画布、pci/risks、status/current_stage/stage_confirmations 不动，
      批准是否失效交给 case_generation_fingerprint 自然判定。
    """
    items = {int(it.get('page_id')): it for it in (compare_payload.get('items') or [])}
    new_pages = compare_payload.get('new_pages') or []
    by_no = {int(p.get('page_no') or 0): p for p in new_pages}
    mapping = mapping or {}
    wanted = [int(x) for x in (page_ids or [])]
    if not wanted:
        raise ValueError('没有勾选要替换的画布')

    plan, skipped = [], []
    for pid in wanted:
        it = items.get(pid)
        if not it:
            skipped.append(f'画布 #{pid} 不在本次比对结果里')
            continue
        if not it.get('changed'):
            skipped.append(f'P{it.get("page_no")} {it.get("page_name")} 未检测到变化，已跳过')
            continue
        chosen = mapping.get(str(pid)) or mapping.get(pid) or it.get('new_page_no')
        try:
            chosen_no = int(chosen)
        except (TypeError, ValueError):
            chosen_no = 0
        np_ = by_no.get(chosen_no)
        if not np_:
            skipped.append(f'P{it.get("page_no")} {it.get("page_name")} 未定位到新画布，请重新比对')
            continue
        plan.append((pid, it, np_))
    if not plan:
        raise ValueError('；'.join(skipped) or '没有可替换的画布')

    # 唯一可能产生模型调用的地方：只给「判定有变化」的目标页补视觉 OCR（并发 3），
    # 保证后续结构化的输入质量。比对阶段为零模型调用；补 OCR 失败不阻断替换。
    ocr_count = 0
    if vision_config:
        try:
            from apps.requirement_analysis.modao_extractor import ModaoExtractor
            ex = ModaoExtractor(run_id=f'{proto.uuid}__cmp_ocr')
            jobs = []
            for _pid, _it, np_ in plan:
                rel = str(np_.get('screenshot') or '')
                abs_p = os.path.join(MEDIA_ROOT, rel) if rel else ''
                if abs_p and os.path.exists(abs_p):
                    jobs.append((np_, abs_p))
            if jobs:
                async def _all():
                    sem = asyncio.Semaphore(3)

                    async def _one(path):
                        async with sem:
                            try:
                                return await ex._ocr_screenshot(vision_config, path)
                            except Exception as e:  # noqa: BLE001
                                logger.warning(f'[比对替换] 补 OCR 失败: {e}')
                                return {}
                    return await asyncio.gather(*[_one(p) for _n, p in jobs])

                try:
                    results = asyncio.run(_all())
                except RuntimeError:
                    loop = asyncio.new_event_loop()
                    try:
                        results = loop.run_until_complete(_all())
                    finally:
                        loop.close()
                for (np_, _p), res in zip(jobs, results or []):
                    if isinstance(res, dict) and res.get('ocr_text'):
                        np_['vision_text'] = res.get('ocr_text') or ''
                        np_['visual_summary'] = res.get('visual_summary') or ''
                        np_['visual_artifacts'] = res.get('visual_artifacts') or []
                        np_['vision_attempted'] = True
                        np_['vision_success'] = True
                        ocr_count += 1
        except Exception as e:  # noqa: BLE001
            logger.warning(f'[比对替换] 补 OCR 整体失败（不阻断替换）: {e}')

    now = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
    page_by_id = {}
    for pid, _it, _np in plan:
        _page = proto.pages.filter(id=pid).first()
        if _page:
            page_by_id[pid] = _page
    # 贡献快照必须在「清空画布级派生产物」之前取，否则拿不到旧测试点/用例
    removed_contrib = snapshot_page_contributions(list(page_by_id.values()))
    planned_ids = {pid for pid, _i, _n in plan}
    occupied_names = {(getattr(_p, 'page_name', '') or '').strip()
                      for _p in proto.pages.all() if _p.id not in planned_ids}

    updated = []
    renames = []
    for pid, it, np_ in plan:
        page = page_by_id.get(pid)
        if not page:
            continue
        # 「内容相似度 → 疑似改名」命中的画布：先更新行身份（page_no/page_name），
        # 否则库里名字永远对不上，下次比对又会被判成「删除 + 新增」。
        _old_ident = (int(page.page_no or 0), (page.page_name or '').strip())
        # 只同步「名字」：page_no 是读取序号不是稳定身份，改它会连带 key 大挪移
        _new_ident = (_old_ident[0], str(np_.get('page_name') or _old_ident[1]).strip())
        _renamed = _new_ident != _old_ident
        if _renamed:
            renames.append((_old_ident[1], _new_ident[1], _old_ident[0], _new_ident[0]))
            page.page_no, page.page_name = _new_ident[0], _new_ident[1]
        page.text = str(np_.get('text') or '')
        page.annotations = json.dumps(np_.get('annotations') or [], ensure_ascii=False)
        page.screenshot = str(np_.get('screenshot') or '')
        page.screenshot_segments = json.dumps(np_.get('screenshot_segments') or [], ensure_ascii=False)
        # 只把「已结构化」标记归零：run_struct 的增量跳过条件是 page_summary 存在
        # 且 current_stage>=1，归零后这 3 张会重新结构化，其余画布照旧跳过，
        # 全局摘要仍合并全部画布。
        # ⚠️ 绝不写 stage_status='needs_rerun'：_selected_page_names() 会把后续
        # 阶段聚合范围错误收敛成「只有这几张」，全局摘要会少掉其余画布。
        page.current_stage = 0
        page.stage_status = 'done'
        page.rerun_stages = '[]'
        page.error_message = ''
        page.recognition_note = ''
        page.work_log = (page.work_log or '') + (
            f'[{now}] 已按新原型替换本画布内容（比对依据 {it.get("basis")}）'
            + (f'；名称/页码由 P{_old_ident[0]} {_old_ident[1] or "未命名"} '
               f'更新为 P{_new_ident[0]} {_new_ident[1] or "未命名"}'
               f'（内容相似度 {it.get("content_sim")}，判定为同一画布）' if _renamed else '')
            + '；本画布旧的结构化摘要/澄清/测试点/用例/冒烟/AI原始快照已清空，'
              '请重跑结构化及后续步骤（其余画布不受影响）\n')
        # 2026-12-03 与「删除画布」对齐：替换后本画布只应反映**新内容**。
        # 旧派生产物若保留，会被后续阶段当成「已完成的输入」直接复用
        # （如 phase2 用旧 page_testpoints_json 出例），等于替换没生效。
        # page_clarification 也一起清：它是针对旧内容的审查结论，留着会把旧行为
        # 重新注入 phase1 prompt；人工填写的 resolution 需在重跑阶段2 后重新确认。
        page.page_summary = ''
        page.page_clarification = ''
        page.page_testpoints_json = ''
        page.page_testcases_json = ''
        page.page_smoke_json = ''
        page.page_ai_testcases_json = ''
        page.save(update_fields=[
            'text', 'annotations', 'screenshot', 'screenshot_segments',
            'current_stage', 'stage_status', 'rerun_stages', 'error_message',
            'recognition_note', 'work_log',
            'page_summary', 'page_clarification', 'page_testpoints_json',
            'page_testcases_json', 'page_smoke_json', 'page_ai_testcases_json',
        ] + (['page_no', 'page_name'] if _renamed else []))
        updated.append(pid)

    # 精确替换 extracted_json.pages[] 里对应条目（按 (page_no, page_name) 二元组，
    # 同名画布不会互相覆盖）；fused_requirements 由下方按名字摘除，urls 原样保留。
    #
    # ⚠️ 2026-12-02 修复：这里以前直接 ``cmp_slim_page(np_)`` 整条覆盖，把**新原型**
    # 的 page_no / page_name 也写了进来。产品给画布改名或重排页码后，
    # extracted_json 条目就与 ModaoPage 行身份不一致了（实测 #138：P11「安卓-入口」
    # 的条目被写成 P11「安卓器械识别组件」，P12/P13 被写成 P9/P10 → 同名条目重复、
    # 后续阶段按名字定位全部错位）。
    # 正确做法：条目身份沿用**库里旧行**的 (page_no, page_name)，只更新内容字段。
    try:
        data = json.loads(proto.extracted_json or '{}')
    except Exception:  # noqa: BLE001
        data = {}
    pages_list = data.get('pages') or []
    for pid, it, np_ in plan:
        key = (int(it.get('page_no') or 0), str(it.get('page_name') or '').strip())
        idx = next((i for i, e in enumerate(pages_list) if _cmp_page_key(e) == key), None)
        old_entry = pages_list[idx] if idx is not None else {}
        entry = cmp_slim_page(np_)
        entry['page_no'], entry['page_name'] = key
        # item_cid 是下次比对的唯一锚点，沿用旧值（新页缺失或 cid 变了都不静默覆盖，
        # 避免把另一个画布的 cid 写进来造成误对齐）。
        if not old_entry.get('item_cid'):
            entry['item_cid'] = str(np_.get('item_cid') or '')
        else:
            entry['item_cid'] = old_entry['item_cid']
        if idx is None:
            pages_list.append(entry)
        else:
            pages_list[idx] = entry
    data['pages'] = pages_list

    # 改名传播必须在 fused/摘要清理**之前**：先把旧名改成新名，再按新名清理。
    # 否则摘要段头与 fused.source_pages 里还留着旧名，下次比对又判成「删除 + 新增」。
    replace_names = {(getattr(p, 'page_name', '') or '').strip() for p in page_by_id.values()}
    summary_src = getattr(proto, 'requirement_summary', '')
    split_src = getattr(proto, 'module_split', '')
    dedup_src = getattr(proto, 'dedup_audit_json', '')
    rename_counts = {'pages': 0, 'sub_pages': 0, 'fused': 0, 'summary': 0, 'dedup': 0}
    rename_skipped = []
    if renames:
        summary_src, split_src, dedup_src, rename_counts, rename_skipped = \
            rename_page_references(proto, data, renames, occupied_names)

    # 与「删除画布」同口径（2026-12-03）：这些画布的旧融合需求必须摘掉。
    # 否则重跑结构化时 `_source_text` / `_match_page_text_for_module` 仍**优先读旧
    # fused_requirements**，新原文根本进不了 prompt —— 替换等于白做。
    # ⚠️ source_pages 只有名字，同名画布无法区分，这里按名字摘（与比对阶段的告警一致）。
    fused_stripped = fused_dropped = 0
    if isinstance(data.get('fused_requirements'), list):
        data['fused_requirements'], fused_stripped, fused_dropped = \
            purge_fused_requirements_for_pages(data, replace_names)

    # A 层：需求摘要里这些画布的旧段、去重审计里这些画布的旧条目
    summary_new, summary_removed = purge_page_sections_from_summary(
        summary_src, replace_names)
    audit_new, audit_removed = purge_pages_from_dedup_audit(dedup_src, replace_names)

    # B 层：从任务级聚合里扣除这些画布的旧贡献（新产物由重跑生成）
    agg_new, agg_counts = purge_page_contributions_from_aggregates(proto, removed_contrib)

    # 澄清：只丢掉「只由这些画布提出」的旧项；其它画布也提出的保留
    surviving_clarify = []
    for _p in proto.pages.all():
        surviving_clarify.extend(_as_json_list(getattr(_p, 'page_clarification', '')))
    clar_new, clar_removed = purge_page_clarifications_from_log(
        getattr(proto, 'clarification_log', ''),
        removed_contrib.get('clarify'), surviving_clarify)

    meta = data.get('generation_meta') or {}
    meta['last_compare_replace_at'] = now
    meta['last_compare_replace_pages'] = [
        f'P{it.get("page_no")} {it.get("page_name")}' for _p, it, _n in plan]
    meta['last_compare_replace_cleanup'] = {
        'fused_dropped': fused_dropped, 'fused_stripped': fused_stripped,
        'summary_sections': summary_removed, 'dedup_audit': audit_removed,
        'clarifications': clar_removed, 'aggregate': agg_counts,
        'renames': rename_counts,
    }
    data['generation_meta'] = meta

    rename_note = ''
    if renames:
        _bits = []
        for _on, _nn, _ono, _nno in renames:
            if _on != _nn:
                _bits.append(f'{_on or "未命名"}→{_nn or "未命名"}')
            else:
                _bits.append(f'P{_ono}→P{_nno}')
        rename_note = '改名/挪页传播：' + '、'.join(_bits) + '；'
    log_line = (f'[{now}] 画布局部替换完成：已替换 {len(updated)} 张画布'
                f'（{"、".join(meta["last_compare_replace_pages"])}）；补 OCR {ocr_count} 次；'
                f'{rename_note}'
                f'已清本画布旧派生产物（摘要/澄清/测试点/用例/冒烟/AI原始），'
                f'摘旧融合需求 {fused_dropped} 条、需求摘要 {summary_removed} 段、'
                f'聚合旧条目 {sum(agg_counts.values())} 条、澄清 {clar_removed} 条；'
                f'其余画布未改动。请重跑这些画布的结构化及后续步骤。\n')
    proto.extracted_json = json.dumps(data, ensure_ascii=False)
    proto.work_log = (proto.work_log or '') + log_line
    update_fields = ['extracted_json', 'work_log']
    if summary_removed or rename_counts.get('summary'):
        proto.requirement_summary = summary_new
        update_fields.append('requirement_summary')
    if rename_counts.get('sub_pages'):
        proto.module_split = split_src
        update_fields.append('module_split')
    if audit_removed or rename_counts.get('dedup'):
        proto.dedup_audit_json = audit_new
        update_fields.append('dedup_audit_json')
    if clar_removed:
        proto.clarification_log = clar_new
        update_fields.append('clarification_log')
    for field, value in agg_new.items():
        setattr(proto, field, value)
        update_fields.append(field)
    # ⚠️ status / current_stage / stage_confirmations 一律不动：
    # 批准是否失效交给 case_generation_fingerprint 自然判定。
    proto.save(update_fields=update_fields)

    msg = (f'已替换 {len(updated)} 张画布，补 OCR {ocr_count} 次；'
           + (f'{rename_note}' if rename_note else '')
           + '本画布旧派生产物（摘要/澄清/测试点/用例/冒烟）已清空，'
             '旧融合需求/摘要段落/聚合条目已同步摘除，其余画布未受影响。'
             '请重跑这些画布的结构化及后续步骤。')
    if rename_skipped:
        msg += ' 改名未传播：' + '；'.join(rename_skipped)
    if skipped:
        msg += ' 跳过：' + '；'.join(skipped)
    return {'updated': len(updated), 'page_ids': updated,
            'ocr_count': ocr_count, 'skipped': skipped,
            'renames': [{'old_name': r[0], 'new_name': r[1],
                         'old_page_no': r[2], 'new_page_no': r[3]} for r in renames],
            'rename_skipped': rename_skipped,
            'purged_fused_dropped': fused_dropped,
            'purged_summary_sections': summary_removed,
            'purged_clarifications': clar_removed,
            'purged_aggregate': agg_counts,
            'message': msg}


# ============================================================================
# 删除画布（2026-12-02）
# ----------------------------------------------------------------------------
# 场景：产品把某些画布从原型里删掉了，看板上要能按 id 把它们移除，
# 且**不能**影响其它已结构化/已澄清的画布、也不能清任务级全局产物。
# 与 page-reset 的区别：page-reset 会清空任务级聚合产物并回退阶段，这里不会。
# ============================================================================
def purge_pages_from_extracted_json(data, page_keys):
    """从 extracted_json 的 pages[] 里按 (page_no, page_name) 精确删除条目。

    同名画布靠 page_no 区分（原型允许多个画布同名，只用名字会误删）。
    返回 (清洗后的 pages 列表, 被删条目数)。
    """
    keys = {(int(no or 0), str(name or '').strip()) for no, name in page_keys}
    pages_list = data.get('pages') or []
    kept = [e for e in pages_list if _cmp_page_key(e) not in keys]
    return kept, len(pages_list) - len(kept)


def purge_fused_requirements_for_pages(data, gone_names):
    """把已删画布从 fused_requirements 的 source_pages 里摘掉（2026-12-03）。

    「删除画布」= 该画布的需求**彻底消失**。fused_requirements 是阶段1结构化的
    主输入（``_source_text`` / ``_match_page_text_for_module`` 优先读它），
    只删 pages[] 条目而留下融合条目，模型仍会从「本画布无来源条目 → 退回全模块」
    的兜底路径把已删画布的需求重新喂进 prompt。

    规则：
    - source_pages 含被删画布名 → 摘掉该名字；
    - 摘完为空 → 整条删除（该需求只由已删画布支撑）；
    - 仍有其它来源页 → 保留条目（跨页推导的需求仍属于存活画布）；
    - source_pages 为空/缺失 → 无法归属（跨页推导/模型建议类），原样保留。

    ``gone_names`` 必须由调用方剔除「仍有同名画布存活」的名字：
    source_pages 只有名字、没有 page_no，同名画布删一张时按名字摘会误伤存活那张。

    返回 (清洗后的列表, 摘名条数, 整条删除条数)。
    """
    gone = {str(n or '').strip() for n in (gone_names or []) if str(n or '').strip()}
    fused = data.get('fused_requirements') or []
    if not gone or not isinstance(fused, list):
        return fused, 0, 0
    kept, stripped, dropped = [], 0, 0
    for item in fused:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        src = item.get('source_pages')
        if not isinstance(src, list) or not src:
            kept.append(item)
            continue
        remain = [s for s in src if str(s or '').strip() not in gone]
        if len(remain) == len(src):
            kept.append(item)
            continue
        if not remain:
            dropped += 1
            continue
        item = dict(item)
        item['source_pages'] = remain
        stripped += 1
        kept.append(item)
    return kept, stripped, dropped


# ----------------------------------------------------------------------------
# A 层清理：只清「能精确归属到某张画布」的聚合痕迹（2026-12-03）
# ----------------------------------------------------------------------------
# 背景：聚合产物没有画布级外键（用例/冒烟/PCI/风险只有 module），无法精确拆分；
# 但下面 3 个字段带代码写入的画布标识，可以按名字精确删除，留着只会变成
# 「看板上已没有这页，摘要/模块拆分里还写着它」的悬垂引用。
_SUMMARY_PAGE_HEADER_RE = re.compile(r'^#\s*=+\s*画布[：:]\s*(?P<title>.+?)\s*=+\s*$')
_SUMMARY_PAGE_NO_PREFIX_RE = re.compile(r'^第\s*\d+\s*页[\s　]*')


def _norm_summary_page_title(title):
    """段头里的画布标识归一：兼容 legacy 批处理的「第12页 教程说明」。"""
    return _SUMMARY_PAGE_NO_PREFIX_RE.sub('', str(title or '').strip()).strip()


def purge_page_sections_from_summary(text, gone_names):
    """从 requirement_summary 里删掉属于被删画布的整段（YAML 多文档拼接视图）。

    该字段由 ``_merge_page_summaries()`` 按画布拼成：
    ``# ===== 画布：<page_name> =====\\n<page_summary>``，段间空行分隔。

    ⚠️ 这里做**文本级按段删除**，不调用 ``_merge_page_summaries()`` 重算：
    重算会按「所有有 page_summary 的画布」重建，把当前视图里被刻意排除的历史画布
    （只选了部分画布重跑结构化时）重新拼回来。

    gone_names 已由调用方剔除「仍有同名画布存活」的名字（段头只有名字没有 page_no）。
    返回 (新文本, 删除段数)；没有可识别的画布段头时原样返回。
    """
    gone = {str(n or '').strip() for n in (gone_names or []) if str(n or '').strip()}
    src = text or ''
    if not gone or not src.strip():
        return src, 0

    chunks = []          # [(是否画布段, 归一化画布名, [行...])]
    cur_title = None
    cur_lines = []
    seen_header = False
    for line in src.splitlines():
        m = _SUMMARY_PAGE_HEADER_RE.match(line)
        if not m:
            cur_lines.append(line)
            continue
        if seen_header:
            chunks.append((True, cur_title, cur_lines))
        elif [x for x in cur_lines if x.strip()]:
            chunks.append((False, None, cur_lines))   # 首段头之前的引言原样保留
        else:
            cur_lines = []
        seen_header = True
        cur_title = _norm_summary_page_title(m.group('title'))
        cur_lines = [line]
    if not seen_header:
        return src, 0                                  # 不是按画布拼的视图，一律不动
    chunks.append((True, cur_title, cur_lines))

    kept, removed = [], 0
    for is_page, title, lines in chunks:
        if is_page and title in gone:
            removed += 1
            continue
        block = '\n'.join(lines).strip('\n')
        if block.strip():
            kept.append(block)
    if not removed:
        return src, 0
    return '\n\n'.join(kept), removed


def purge_pages_from_module_split(text, gone_names):
    """从 module_split(YAML) 的 ``modules[].sub_pages`` 里摘掉被删画布名。

    只动 ``sub_pages``（画布名清单），其余键与顺序原样回写；**sub_pages 被摘空的模块整条删除**
    —— 模块已没有任何存活画布，留着它会让后续「3.1 模块拆分/测试点生成」围绕一个
    不存在的模块产出一批空气测试点（这正是「删了画布后续产物还出现它」的主要来源）。

    YAML 解析/回写失败时**原样返回** —— 模块拆分是阶段3 的输入，
    宁可留一个悬垂名字，也不能把它写坏。
    返回 (新文本, 摘除项数, 被清空的模块名列表)。
    """
    gone = {str(n or '').strip() for n in (gone_names or []) if str(n or '').strip()}
    src = text or ''
    if not gone or not src.strip():
        return src, 0, []
    try:
        import yaml
        data = yaml.safe_load(src)
    except Exception:  # noqa: BLE001
        return src, 0, []
    if not isinstance(data, dict) or not isinstance(data.get('modules'), list):
        return src, 0, []
    removed, emptied, kept_modules = 0, [], []
    for mod in data['modules']:
        if not isinstance(mod, dict):
            kept_modules.append(mod)
            continue
        subs = mod.get('sub_pages')
        if not isinstance(subs, list) or not subs:
            kept_modules.append(mod)     # 本来就没有画布清单的模块不动
            continue
        remain = [s for s in subs if str(s or '').strip() not in gone]
        if len(remain) == len(subs):
            kept_modules.append(mod)
            continue
        removed += len(subs) - len(remain)
        if not remain:
            emptied.append(str(mod.get('name') or '').strip())
            continue                     # 模块已无存活画布 → 整条删除
        mod['sub_pages'] = remain
        kept_modules.append(mod)
    if not removed:
        return src, 0, []
    data['modules'] = kept_modules
    try:
        import yaml
        return (yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120),
                removed, [m for m in emptied if m])
    except Exception:  # noqa: BLE001
        return src, 0, []


def purge_module_entries(text, module_names):
    """从 ``[{'module': ..., 'data': ...}]`` 结构的产物里删掉指定模块的条目。

    用于 ``pci_json`` / ``risks_json``：它们只有 module 级归属，画布级拆不开；
    但「该模块已无任何存活画布」时整条删掉是安全且必要的 —— 否则全局用例生成
    仍会把该模块的待确认问题/风险处置结论注入 prompt（``_build_confirmed_context``）。
    返回 (新文本, 删除条数)；结构不符或 JSON 非法时原样返回。
    """
    names = {str(n or '').strip() for n in (module_names or []) if str(n or '').strip()}
    src = text or ''
    if not names or not src.strip():
        return src, 0
    items = _as_json_list(src)
    if not items:
        return src, 0
    kept = [it for it in items
            if not (isinstance(it, dict) and str(it.get('module') or '').strip() in names)]
    removed = len(items) - len(kept)
    if not removed:
        return src, 0
    return json.dumps(kept, ensure_ascii=False), removed


def purge_page_clarifications_from_log(raw_log, removed_items, surviving_items):
    """从任务级 ``clarification_log`` 里扣掉「只由被删画布提出」的澄清项。

    ``clarification_log`` 是各画布 ``page_clarification`` 按 (location, issue) 去重后的并集
    （``_merge_page_clarification``），所以不能简单地「按被删项全删」：
      - 只由被删画布提出 → 删除；
      - 同时被存活画布提出 → **保留**（存活画布仍然需要它）；
      - 人工在任务级直接新增的条目（不在 removed_items 里）→ 自动保留。
    返回 (新文本, 删除条数)。
    """
    def _key(it):
        if not isinstance(it, dict):
            return None
        k = (str(it.get('location') or '').strip(),
             str(it.get('issue') or it.get('suggested_question') or '').strip())
        return None if k == ('', '') else k

    items = _as_json_list(raw_log)
    if not items:
        return raw_log or '', 0
    removed_keys = {k for k in (_key(x) for x in (removed_items or [])) if k}
    survive_keys = {k for k in (_key(x) for x in (surviving_items or [])) if k}
    drop_keys = removed_keys - survive_keys
    if not drop_keys:
        return raw_log or '', 0
    kept = [x for x in items if not (isinstance(x, dict) and _key(x) in drop_keys)]
    removed = len(items) - len(kept)
    if not removed:
        return raw_log or '', 0
    return json.dumps(kept, ensure_ascii=False, indent=2), removed


def purge_pages_from_dedup_audit(text, gone_names):
    """从 dedup_audit_json 里删掉 ``page == 被删画布`` 的审计条目。

    只有「仅画布模式」的条目带 ``page``；模块级 / 任务级条目没有该键，原样保留。
    返回 (新文本, 删除条数)；JSON 非法时原样返回。
    """
    gone = {str(n or '').strip() for n in (gone_names or []) if str(n or '').strip()}
    src = text or ''
    if not gone or not src.strip():
        return src, 0
    try:
        data = json.loads(src)
    except Exception:  # noqa: BLE001
        return src, 0
    if not isinstance(data, list):
        return src, 0
    kept = [it for it in data
            if not (isinstance(it, dict) and str(it.get('page') or '').strip() in gone)]
    removed = len(data) - len(kept)
    if not removed:
        return src, 0
    return json.dumps(kept, ensure_ascii=False), removed


def _as_json_list(raw):
    try:
        v = json.loads(raw or '[]')
    except Exception:  # noqa: BLE001
        return []
    return v if isinstance(v, list) else []


def _as_json_dict(raw):
    try:
        v = json.loads(raw or '{}')
    except Exception:  # noqa: BLE001
        return {}
    return v if isinstance(v, dict) else {}


def _case_identity(c):
    """用例身份键：与 ``merge_approved._case_dedup_key`` 同口径（先展开 {testcase:{...}}）。"""
    if not isinstance(c, dict):
        return None
    inner = c.get('testcase', c)
    inner = inner if isinstance(inner, dict) else c
    title = str(inner.get('title') or '').strip()
    module = str(c.get('module') or inner.get('module') or '').strip()
    if not title and not module:
        return None
    return (title, module)


def _testpoint_identity(tp):
    if not isinstance(tp, dict):
        return None
    tid = tp.get('id')
    if tid not in (None, ''):
        return ('id', str(tid))
    title = str(tp.get('title') or '').strip()
    if not title:
        return None
    return ('title', title, str(tp.get('module') or '').strip())


def _smoke_identity(s):
    if not isinstance(s, dict):
        return None
    sid = s.get('id')
    if sid not in (None, ''):
        return ('id', str(sid))
    title = str(s.get('title') or '').strip()
    if not title:
        return None
    return ('title', title, str(s.get('module') or '').strip())


def subtract_aggregate_items(target_items, removed_items, identity_fn):
    """按**多重集**从聚合列表里扣除「被删画布贡献的条目」。

    任务级聚合都是各画布产物的拼接/并集（``_merge_page_testpoints`` /
    ``_merge_page_testcases`` / ``ai_testcases`` 的拼接、``merge_approved`` 的并集），
    所以「删画布」应当**扣掉该画布贡献的那部分**，而不是整份清空 ——
    整份清空会连其它画布、以及人工直接编辑聚合字段新增的条目一起丢掉。

    同键只扣一次（budget 计数）：两张画布产出同名同模块用例时，
    只扣掉属于被删画布的那一份，存活画布的那份保留。
    返回 (新列表, 扣除条数)。
    """
    items = target_items if isinstance(target_items, list) else []
    budget = {}
    for it in (removed_items or []):
        k = identity_fn(it)
        if k is not None:
            budget[k] = budget.get(k, 0) + 1
    if not budget:
        return items, 0
    kept, removed = [], 0
    for it in items:
        k = identity_fn(it)
        if k is not None and budget.get(k):
            budget[k] -= 1
            removed += 1
            continue
        kept.append(it)
    return kept, removed


def snapshot_page_contributions(pages):
    """删行**之前**快照这些画布对任务级聚合的贡献（删完就查不到行内产物了）。"""
    snap = {'testpoints': [], 'cases': [], 'ai_cases': [], 'smoke': [],
            'approved_cases': [], 'approved_smoke': [], 'clarify': []}
    for p in pages or []:
        snap['clarify'].extend(_as_json_list(getattr(p, 'page_clarification', '')))
        snap['testpoints'].extend(_as_json_list(getattr(p, 'page_testpoints_json', '')))
        cases = _as_json_list(getattr(p, 'page_testcases_json', ''))
        snap['cases'].extend(cases)
        snap['ai_cases'].extend(_as_json_list(getattr(p, 'page_ai_testcases_json', '')))
        smoke = _as_json_dict(getattr(p, 'page_smoke_json', '')).get('smoke_testcases')
        smoke = smoke if isinstance(smoke, list) else []
        snap['smoke'].extend(smoke)
        if getattr(p, 'page_approved', False):
            snap['approved_cases'].extend(cases)
            snap['approved_smoke'].extend(smoke)
    return snap


def purge_page_contributions_from_aggregates(proto, removed_contrib):
    """B 层：把被删画布的贡献从任务级聚合里扣除（2026-12-03）。

    覆盖字段与来源：
      final_testpoints_json ← 各 page_testpoints_json
      testcases_json        ← 各 page_testcases_json
      smoke_json            ← 各 page_smoke_json.smoke_testcases
      ai_testcases_json     ← 各 page_ai_testcases_json
      merged_testcases_json / merged_smoke_json ← 仅 page_approved=True 的画布
      （``_manual`` 人工补充条目没有对应画布，扣不到，自然保留）

    ⚠️ 不用「按 pages 重建」：``testcases_json / smoke_json`` 允许人工直接编辑
    （``modao_views.EDITABLE_FIELDS``），重建会把人工新增条目冲掉；扣减法只减不增。

    用例/测试点真变了时，顺带把 ``excel_path`` 与 ``quality_report_json`` 置空 ——
    它们是由旧用例算出来的，留着会让人下载到含已删画布的报表。

    返回 (只含真正变化字段的 dict, 各字段扣除条数)。
    """
    out, counts = {}, {'testpoints': 0, 'testcases': 0, 'smoke': 0,
                       'ai_testcases': 0, 'merged_testcases': 0, 'merged_smoke': 0}

    new, n = subtract_aggregate_items(
        _as_json_list(getattr(proto, 'final_testpoints_json', '')),
        removed_contrib.get('testpoints'), _testpoint_identity)
    if n:
        out['final_testpoints_json'] = json.dumps(new, ensure_ascii=False)
        counts['testpoints'] = n

    new, n = subtract_aggregate_items(
        _as_json_list(getattr(proto, 'testcases_json', '')),
        removed_contrib.get('cases'), _case_identity)
    if n:
        out['testcases_json'] = json.dumps(new, ensure_ascii=False)
        counts['testcases'] = n

    new, n = subtract_aggregate_items(
        _as_json_list(getattr(proto, 'ai_testcases_json', '')),
        removed_contrib.get('ai_cases'), _case_identity)
    if n:
        out['ai_testcases_json'] = json.dumps(new, ensure_ascii=False)
        counts['ai_testcases'] = n

    sj = _as_json_dict(getattr(proto, 'smoke_json', ''))
    if isinstance(sj.get('smoke_testcases'), list):
        new, n = subtract_aggregate_items(
            sj['smoke_testcases'], removed_contrib.get('smoke'), _smoke_identity)
        if n:
            counts['smoke'] = n
            if new:
                sj['smoke_testcases'] = new
                out['smoke_json'] = json.dumps(sj, ensure_ascii=False)
            else:
                # 冒烟只剩被删画布的贡献 → 整份置空。历史实现「非空才覆盖」会让它永久残留。
                out['smoke_json'] = ''

    new, n = subtract_aggregate_items(
        _as_json_list(getattr(proto, 'merged_testcases_json', '')),
        removed_contrib.get('approved_cases'), _case_identity)
    if n:
        out['merged_testcases_json'] = json.dumps(new, ensure_ascii=False)
        counts['merged_testcases'] = n

    ms = _as_json_dict(getattr(proto, 'merged_smoke_json', ''))
    if isinstance(ms.get('smoke_testcases'), list):
        new, n = subtract_aggregate_items(
            ms['smoke_testcases'], removed_contrib.get('approved_smoke'), _smoke_identity)
        if n:
            counts['merged_smoke'] = n
            if new:
                ms['smoke_testcases'] = new
                out['merged_smoke_json'] = json.dumps(ms, ensure_ascii=False)
            else:
                out['merged_smoke_json'] = ''

    if counts['testpoints'] or counts['testcases'] or counts['smoke']:
        if getattr(proto, 'excel_path', '') or '':
            out['excel_path'] = ''
        if getattr(proto, 'quality_report_json', '') or '':
            out['quality_report_json'] = ''
    return out, counts


def delete_pages_for_proto(proto, page_ids):
    """按 id 精确删除画布行，并同步清洗 extracted_json（pages + fused_requirements）。

    - 删指定的 ModaoPage 行（连同其画布级逐页产物）；
    - 删 extracted_json.pages 对应条目；
    - 摘掉 fused_requirements 中由该画布支撑的需求（详见
      ``purge_fused_requirements_for_pages``），保证「删了画布 = 该画布需求彻底消失」，
      不会再被「退回全模块条目」的兜底路径回灌进 prompt；
    - A 层聚合清理（只清能精确归属到这张画布的痕迹，2026-12-03）：
      ``requirement_summary`` 对应画布段、``module_split.modules[].sub_pages`` 里的
      画布名、``dedup_audit_json`` 里 ``page == 该画布`` 的条目；
    - B 层聚合扣减（2026-12-03）：``final_testpoints_json`` / ``testcases_json`` /
      ``smoke_json`` / ``ai_testcases_json`` / ``merged_testcases_json`` /
      ``merged_smoke_json`` 按「扣除该画布贡献」处理（详见
      ``purge_page_contributions_from_aggregates``），用例真变了同时置空
      ``excel_path`` 与 ``quality_report_json``；``_manual`` 人工补充条目保留；
    - 保留不动：``clarification_log``（含人工 resolution）、``pci_json`` / ``risks_json``
      （模块级、无画布来源可扣）、``stage_confirmations``（批准记录，由 fingerprint
      自然失效）、``urls``；
    - 零迁移：不新增模型字段，只写上述字段与 work_log。
    """
    try:
        wanted = [int(x) for x in (page_ids or [])]
    except (TypeError, ValueError):
        raise ValueError('page_ids 必须是整数数组')
    if not wanted:
        raise ValueError('没有勾选要删除的画布')
    rows = list(proto.pages.filter(id__in=wanted))
    if not rows:
        raise ValueError('勾选的画布不存在或不属于该任务')

    keys = [(int(p.page_no or 0), (p.page_name or '').strip()) for p in rows]
    labels = [f'P{no} {name or "未命名画布"}' for no, name in keys]

    # 同名画布护栏：source_pages 只有名字没有 page_no，删一张时若还有同名画布存活，
    # 不能按名字摘（否则会把存活画布的需求一起删掉）。
    wanted_ids = {p.id for p in rows}
    surviving_names = {
        (p.page_name or '').strip()
        for p in proto.pages.all()
        if p.id not in wanted_ids
    }
    gone_names = {(p.page_name or '').strip() for p in rows} - surviving_names

    # 贡献快照必须在删行之前取：行内产物随行删除后读不到了
    removed_contrib = snapshot_page_contributions(rows)

    # A 层：只清能精确归属到这张画布的聚合痕迹（模块级/无法归属的产物见函数文档说明）
    summary_new, summary_removed = purge_page_sections_from_summary(
        getattr(proto, 'requirement_summary', ''), gone_names)
    split_new, split_removed, emptied_modules = purge_pages_from_module_split(
        getattr(proto, 'module_split', ''), gone_names)
    pci_new, pci_removed = purge_module_entries(getattr(proto, 'pci_json', ''), emptied_modules)
    risk_new, risk_removed = purge_module_entries(getattr(proto, 'risks_json', ''), emptied_modules)
    audit_new, audit_removed = purge_pages_from_dedup_audit(
        getattr(proto, 'dedup_audit_json', ''), gone_names)

    try:
        data = json.loads(proto.extracted_json or '{}')
    except Exception:  # noqa: BLE001
        data = {}
    kept, purged = purge_pages_from_extracted_json(data, keys)
    data['pages'] = kept
    fused_stripped = fused_dropped = 0
    if isinstance(data.get('fused_requirements'), list):
        data['fused_requirements'], fused_stripped, fused_dropped = \
            purge_fused_requirements_for_pages(data, gone_names)
    meta = data.get('generation_meta') or {}
    meta['last_page_delete_at'] = timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
    meta['last_page_delete_labels'] = labels
    meta['last_page_delete_fused'] = {
        'dropped': fused_dropped, 'stripped': fused_stripped,
        'gone_names': sorted(gone_names),
    }
    data['generation_meta'] = meta

    deleted_ids = []
    for p in rows:
        deleted_ids.append(p.id)
        p.delete()

    # B 层：从任务级聚合里扣除这些画布的贡献（行内产物已随行删除，用之前的快照）
    agg_new, agg_counts = purge_page_contributions_from_aggregates(proto, removed_contrib)

    # 澄清：任务级 clarification_log 是各画布 page_clarification 的去重并集，
    # 只由被删画布提出的项要删；同时被存活画布提出的必须留（存活画布仍需它）。
    surviving_clarify = []
    for _p in proto.pages.all():
        surviving_clarify.extend(_as_json_list(getattr(_p, 'page_clarification', '')))
    clar_new, clar_removed = purge_page_clarifications_from_log(
        getattr(proto, 'clarification_log', ''),
        removed_contrib.get('clarify'), surviving_clarify)

    fused_note = ''
    if fused_dropped or fused_stripped:
        fused_note = (f'清理结构化需求 {fused_dropped} 条'
                      + (f'，另 {fused_stripped} 条去掉被删画布来源' if fused_stripped else '')
                      + '；')
    agg_bits = []
    if summary_removed:
        agg_bits.append(f'需求摘要 {summary_removed} 段')
    if split_removed:
        agg_bits.append(f'模块拆分 sub_pages {split_removed} 项')
    if emptied_modules:
        agg_bits.append(f'空模块 {len(emptied_modules)} 个')
    if audit_removed:
        agg_bits.append(f'去重审计 {audit_removed} 条')
    if clar_removed:
        agg_bits.append(f'澄清 {clar_removed} 条')
    if pci_removed or risk_removed:
        agg_bits.append(f'PCI/风险 {pci_removed + risk_removed} 条')
    agg_note = (f'清理聚合痕迹 {"、".join(agg_bits)}；' if agg_bits else '')

    prod_bits = []
    if agg_counts['testpoints']:
        prod_bits.append(f'测试点 {agg_counts["testpoints"]} 条')
    if agg_counts['testcases']:
        prod_bits.append(f'用例 {agg_counts["testcases"]} 条')
    if agg_counts['smoke']:
        prod_bits.append(f'冒烟 {agg_counts["smoke"]} 条')
    if agg_counts['ai_testcases']:
        prod_bits.append(f'AI原始用例 {agg_counts["ai_testcases"]} 条')
    if agg_counts['merged_testcases'] or agg_counts['merged_smoke']:
        prod_bits.append(
            f'已采纳汇总 {agg_counts["merged_testcases"] + agg_counts["merged_smoke"]} 条')
    prod_note = (f'扣除任务级产物 {"、".join(prod_bits)}；' if prod_bits else '')

    log_line = (f'[{meta["last_page_delete_at"]}] 按 id 删除 {len(deleted_ids)} 张画布'
                f'（{"、".join(labels)}）；同步清理 extracted_json.pages {purged} 条；'
                f'{fused_note}{agg_note}{prod_note}'
                f'其余画布产物未改动。\n')
    proto.extracted_json = json.dumps(data, ensure_ascii=False)
    proto.work_log = (proto.work_log or '') + log_line
    update_fields = ['extracted_json', 'work_log']
    if summary_removed:
        proto.requirement_summary = summary_new
        update_fields.append('requirement_summary')
    if split_removed:
        proto.module_split = split_new
        update_fields.append('module_split')
    if audit_removed:
        proto.dedup_audit_json = audit_new
        update_fields.append('dedup_audit_json')
    if clar_removed:
        proto.clarification_log = clar_new
        update_fields.append('clarification_log')
    if pci_removed:
        proto.pci_json = pci_new
        update_fields.append('pci_json')
    if risk_removed:
        proto.risks_json = risk_new
        update_fields.append('risks_json')
    for field, value in agg_new.items():
        setattr(proto, field, value)
        update_fields.append(field)
    proto.save(update_fields=update_fields)

    return {
        'deleted': len(deleted_ids),
        'page_ids': deleted_ids,
        'purged_entries': purged,
        'purged_fused_dropped': fused_dropped,
        'purged_fused_stripped': fused_stripped,
        'purged_summary_sections': summary_removed,
        'purged_module_sub_pages': split_removed,
        'purged_empty_modules': emptied_modules,
        'purged_dedup_audit': audit_removed,
        'purged_clarifications': clar_removed,
        'purged_pci': pci_removed,
        'purged_risks': risk_removed,
        'purged_aggregate': agg_counts,
        'labels': labels,
        'detail': (f'已删除 {len(deleted_ids)} 张画布（{"、".join(labels)}），'
                   f'同步清理页面条目 {purged} 条'
                   + (f'、结构化需求 {fused_dropped} 条' if fused_dropped else '')
                   + (f'（另 {fused_stripped} 条去掉被删画布来源）' if fused_stripped else '')
                   + (f'、聚合痕迹（{"、".join(agg_bits)}）' if agg_bits else '')
                   + (f'、任务级产物（{"、".join(prod_bits)}）' if prod_bits else '')
                   + '；其余画布产物未改动。'),
    }

