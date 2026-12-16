"""TestHub AI 回归 · 流程编排业务函数 SDK（FlowContext）。

「流程编排」是一条与现有「AI 用例（AICase + BusinessAction + steps）」**完全并行**
的新线路（2026-12-16 起）：
  - 业务函数用自然语言拆解后由 AI/人写成 Python：
        def flow_xxx(ctx: FlowContext) -> None
    放在 ``apps/ui_automation/ai_flows/`` 下；
  - 流程控制（if/for/try）由 Python 代码自己决定，不再用声明式 steps；
  - 原子操作只依赖本文件的 ``FlowContext``：ai_tap/ai_input/ai_act/ai_swipe/
    ai_wait_for/ai_query/ai_assert/get/check/skip；
  - 生成模板见 ``ai_flows/GENERATION_TEMPLATE.md``（平台内生成与平台外生成共用）。

平台支持：Android（包 ``MidsceneAppEngine``）与 iOS（包 ``MidsceneIOSEngine`` 的
JSON-RPC 服务，需 WDA 就绪）——由执行时传入的引擎类型自动分派（driver 层），
**业务函数本身与平台无关**。与旧线的关系：不改 AICase / BusinessAction /
MidsceneAppEngine.run()。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional

from .midscene_engine import (
    MidsceneAppEngine,
    _guard_semantic_prompt,
    _resolve_template,
)


class FlowError(Exception):
    """业务函数执行期的可读错误（参数错误、元素库找不到元素等）。"""


class FlowAssertionError(FlowError, AssertionError):
    """断言失败（ctx.check / ctx.ai_assert / ai_wait_for 超时）。"""


class FlowSkipped(FlowError):
    """业务函数主动跳过（ctx.skip）—— 不是失败。"""


def _strip_code_fence(text: str) -> str:
    t = (text or '').strip()
    if t.startswith('```'):
        t = re.sub(r'^```[a-zA-Z]*\s*', '', t)
        t = re.sub(r'\s*```$', '', t)
    return t.strip()


#: ai_swipe 方向 → 自然语言手势（Android 走 ai_action；iOS 走 Node 的 swipe RPC）
SWIPE_PROMPTS = {
    'up': '在屏幕中部从下往上滑动',
    'down': '在屏幕中部从上往下滑动',
    'left': '在屏幕中部从右往左滑动',
    'right': '在屏幕中部从左往右滑动',
}


# ======================= 平台 Driver =======================

class _AndroidDriver:
    """Android：包现有的 MidsceneAppEngine（midscene Python 包）。"""

    platform = 'android'

    def __init__(self, engine):
        self.engine = engine
        self.context = engine.context

    def log(self, fmt: str, *args):
        self.engine._log(fmt, *args)

    def ensure_ready(self):
        if self.engine._page is None:
            self.engine.connect()
        return self.engine._page

    @property
    def page(self):
        return self.ensure_ready()

    def reset_to_home(self):
        self.engine.reset_to_home()

    def tap(self, target: str):
        self.page.ai_tap(target)

    def input(self, target: str, value: str):
        self.page.ai_input(target, value)

    def action(self, prompt: str):
        self.page.ai_action(prompt)

    def swipe(self, direction: str, times: int = 1,
              from_ratio=None, to_ratio=None):
        prompt = SWIPE_PROMPTS[direction]
        if times > 1:
            prompt = '%s，连续滑动 %d 次' % (prompt, times)
        self.page.ai_action(prompt)

    def query(self, prompt: str):
        return self.page.ai_query(prompt)

    def assert_visual(self, prompt: str):
        return self.page.ai_assert(prompt)

    def wait_for(self, prompt: str, timeout_ms: int):
        _ = self.page
        self.engine._wait_for(prompt, timeout_ms)

    def guard(self, where: str):
        self.engine._guard_foreground(where)

    def count(self, prompt: str):
        self.engine._count_model_use(prompt or '')

    def store_context(self, key: str, value: Any):
        try:
            self.engine.context[key] = value
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        pass  # Android 引擎连接由后续调用复用，无显式 close


class _IOSDriver:
    """iOS：包现有的 MidsceneIOSEngine（@midscene/ios Node JSON-RPC + WDA）。

    ⚠️ 差异（相对 Android）：
      - 必须先 ``start()`` 建 WDA 会话；结束时 ``close()`` 销毁（CLI 已自动处理）；
      - 复位用 ``reset_to_home(bundle_id)``（只用 launch 唤前台，不 kill 进程）；
      - 没有前台包名守卫（guard 为空实现）；
      - 没有独立 swipe RPC：``ai_swipe`` 同样走 ``aiAct`` 由视觉模型执行手势；
      - aiQuery 返回 ``{'result': ...}``，失败类断言由 RPC 抛 RuntimeError。
    """

    platform = 'ios'

    def __init__(self, engine):
        self.engine = engine
        self.context = {}

    def log(self, fmt: str, *args):
        self.engine._log(fmt, *args)

    def ensure_ready(self):
        if not getattr(self.engine, '_session_id', None):
            self.engine.start()
        return self.engine

    @property
    def page(self):
        return self.ensure_ready()

    def _sid(self) -> str:
        return self.engine._session_id

    def reset_to_home(self, bundle_id: str = ''):
        self.engine.reset_to_home(bundle_id or '')

    def tap(self, target: str):
        """优先按元素树文本精确定位（tapByText，不调模型）；未命中再退回视觉 aiTap。

        Node 侧 tapByText 支持「底部导航栏最左侧的『万年历』标签」这类方位描述：
        会拆候选文案 + 按方位词推断 region（如 底部→最低区域），
        避免视觉模型在密集图标上点偏（2026-12-16 实测：把「万年历」tab 点成了
        顶部切换按钮，误开「日历模式切换」浮层）。
        """
        try:
            self.page._rpc('tapByText', {
                'sessionId': self._sid(), 'text': target}, timeout=60)
            return
        except Exception as exc:  # noqa: BLE001
            self.log('[flow] iOS tapByText 未命中，退回视觉 aiTap：%s', str(exc)[:100])
        self.page._rpc('aiTap', {'sessionId': self._sid(), 'prompt': target})

    def input(self, target: str, value: str):
        self.page._rpc('aiInput', {
            'sessionId': self._sid(), 'prompt': target, 'value': value})

    def action(self, prompt: str):
        self.page._rpc('aiAct', {'sessionId': self._sid(), 'prompt': prompt})

    def swipe(self, direction: str, times: int = 1,
              from_ratio=None, to_ratio=None):
        """iOS 走 Node 服务的 swipe RPC：单次受控滑动（不触发 AI 多步滚动）。

        from_ratio / to_ratio 可选（屏幕比例 (x, y)，0~1）：用于页面只有某个区域
        响应手势的场景（如万年历日历网格区域）。
        """
        for _ in range(max(1, int(times or 1))):
            params = {'sessionId': self._sid(), 'direction': direction}
            if from_ratio and to_ratio:
                params['from'] = [float(from_ratio[0]), float(from_ratio[1])]
                params['to'] = [float(to_ratio[0]), float(to_ratio[1])]
            self.page._rpc('swipe', params, timeout=60)

    def query(self, prompt: str):
        res = self.page._rpc('aiQuery', {'sessionId': self._sid(), 'prompt': prompt})
        if isinstance(res, dict):
            return res.get('result')
        return res

    def assert_visual(self, prompt: str):
        return self.page._rpc('aiAssert', {'sessionId': self._sid(), 'prompt': prompt})

    def wait_for(self, prompt: str, timeout_ms: int):
        timeout_ms = int(timeout_ms or 15000)
        self.page._rpc(
            'aiWaitFor',
            {'sessionId': self._sid(), 'prompt': prompt, 'timeoutMs': timeout_ms},
            timeout=max(60, timeout_ms / 1000.0 + 30))

    def guard(self, where: str):
        pass  # iOS 侧暂无前台包名守卫；需要时可在 _rpc 层取 WDA 当前应用补上

    def count(self, prompt: str):
        pass  # iOS 的 token 统计走 llm_proxy 旁路，无需引擎内计数

    def store_context(self, key: str, value: Any):
        self.context[key] = value

    def close(self):
        try:
            self.engine.close()
        except Exception:  # noqa: BLE001
            pass


def _make_driver(engine):
    from .midscene_ios_engine import MidsceneIOSEngine
    if isinstance(engine, MidsceneIOSEngine):
        return _IOSDriver(engine)
    return _AndroidDriver(engine)


# ======================= 业务函数上下文 =======================

class FlowContext:
    """一次业务函数执行期间的操作上下文（只暴露业务语义操作）。

    Args:
        engine: MidsceneAppEngine（Android）或 MidsceneIOSEngine（iOS）
        params: 业务流程参数字典（CLI --param k=v），用 ctx.param('k') 读取
    """

    _QUERY_TYPES = ('string', 'number', 'boolean', 'json')

    def __init__(self, engine, params: Optional[Dict[str, Any]] = None):
        self.engine = engine
        self.params: Dict[str, Any] = dict(params or {})
        self.vars: Dict[str, Any] = {}
        self._driver = _make_driver(engine)

    # ---------------- 生命周期（run_flow_function / CLI 用） ----------------
    def begin(self):
        return self._driver.ensure_ready()

    def reset(self):
        self._driver.reset_to_home()

    def close(self):
        try:
            self._driver.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 内部工具 ----------------
    @property
    def _page(self):
        return self._driver.page

    @property
    def platform(self) -> str:
        return self._driver.platform

    def _log(self, fmt: str, *args):
        self._driver.log(fmt, *args)

    def _count(self, prompt: str):
        self._driver.count(prompt or '')

    def _check_prompt(self, text: str, where: str):
        """坐标护栏：自然语言里写死像素/坐标会直接报错（换机型必失效）。"""
        _guard_semantic_prompt(text, where)

    def _guard(self, where: str):
        """操作后校验仍在目标 App 前台；跑到别的 App 会拉回并抛 AssertionError。"""
        self._driver.guard(where)

    def _element_hint(self, name: str) -> str:
        """按元素库里的名字取定位提示；找不到直接报错（不静默降级）。"""
        from django.db.models import Q
        from .models import Element

        platform = self._driver.platform
        qs = Element.objects.filter(name=name, is_enabled=True).filter(
            Q(platform=platform) | Q(platform='') | Q(platform__isnull=True))
        el = qs.order_by('-is_unique', 'id').first()
        if el is None:
            raise FlowError(
                '元素库里找不到元素「%s」（platform=%s）；'
                '请先在元素拾取器/元素库创建该元素，或改用 prompt 文案定位。'
                % (name, platform))
        if qs.count() > 1:
            self._log('[flow] 元素「%s」有多个同名记录，已取 id=%s', name, el.id)
        return el.name or name

    @staticmethod
    def _parse_query_value(raw: Any, typ: str) -> Any:
        """把 ai_query 的原始返回按 type 归一化；解析不了就报错而不是猜。"""
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raise FlowError('ai_query 返回为空（模型没给出结果）')
        if typ == 'string':
            if isinstance(raw, str):
                return raw.strip()
            if isinstance(raw, (dict, list)):
                return json.dumps(raw, ensure_ascii=False)
            return str(raw).strip()
        if typ == 'json':
            if isinstance(raw, (dict, list)):
                return raw
            text = _strip_code_fence(str(raw))
            try:
                return json.loads(text)
            except Exception as exc:  # noqa: BLE001
                raise FlowError('ai_query(json) 返回不是合法 JSON: %r' % (raw,)) from exc
        if typ == 'number':
            if isinstance(raw, bool):
                return int(raw)
            if isinstance(raw, (int, float)):
                return raw
            m = re.search(r'-?\d+(?:\.\d+)?', str(raw))
            if not m:
                raise FlowError('ai_query(number) 返回里没有数字: %r' % (raw,))
            text = m.group(0)
            num = float(text)
            return int(num) if num.is_integer() and '.' not in text else num
        # boolean：模型常回「是」「true」「是，处于高亮选中状态」等，统一归一化
        if isinstance(raw, bool):
            return raw
        t = _strip_code_fence(str(raw)).strip().strip('。.!！').lower()
        if t in ('true', '1', 'yes', 'y', '是', '对', '成立', '有', '真'):
            return True
        if t in ('false', '0', 'no', 'n', '否', '不', '没有', '不成立', '假'):
            return False
        if t.startswith(('true', 'yes', '是', '对', '成立')):
            return True
        if t.startswith(('false', 'no', '否', '不')):
            return False
        raise FlowError(
            'ai_query(boolean) 无法解析返回值: %r（prompt 里应要求「只回答 true 或 false」）'
            % (raw,))

    # ---------------- 业务原子操作 ----------------
    def ai_tap(self, prompt: str = '', *, hint: Optional[str] = None,
               element: Optional[str] = None) -> None:
        """点击控件。

        - prompt: 控件文案描述（如「右上角的『今』按钮」）
        - hint: 定位提示，优先于 prompt（对应现有引擎的 selector_hint）
        - element: 元素库中的元素名（先查元素库，找不到直接报错）
        """
        if element:
            target = hint or self._element_hint(element)
        else:
            target = hint or prompt
        if not (target or '').strip():
            raise FlowError('ai_tap 需要 prompt / hint / element 至少一个非空')
        self._check_prompt(target, 'ai_tap')
        self._log('[flow] ai_tap: %s%s', target,
                  '（element=%s）' % element if element else '')
        self._driver.tap(target)
        self._count(target)
        self._guard('ai_tap(%s)' % str(target)[:60])

    def ai_input(self, prompt: str, value: str, *, hint: Optional[str] = None) -> None:
        """在输入框输入文本。prompt 描述输入框（如「账号输入框」）。"""
        if not (prompt or '').strip():
            raise FlowError('ai_input 需要 prompt（要输入的控件描述）')
        target = hint or prompt
        self._check_prompt(target, 'ai_input')
        value = _resolve_template('' if value is None else str(value),
                                  self._driver.context)
        self._log('[flow] ai_input: %s <- %r', target, value)
        self._driver.input(target, value)
        self._count(prompt)
        self._guard('ai_input(%s)' % str(target)[:60])

    def ai_act(self, prompt: str) -> None:
        """自然语言多步操作（单动作表达不了时才用）。"""
        if not (prompt or '').strip():
            raise FlowError('ai_act 需要 prompt')
        self._check_prompt(prompt, 'ai_act')
        self._log('[flow] ai_act: %s', prompt)
        self._driver.action(prompt)
        self._count(prompt)
        self._guard('ai_act(%s)' % str(prompt)[:60])

    def ai_swipe(self, direction: str, *, times: int = 1,
                 from_ratio=None, to_ratio=None) -> None:
        """滑动屏幕。direction: 'up' / 'down' / 'left' / 'right'。

        - Android 走 ai_action 自然语言手势（midscene Python SDK 无独立 swipe）；
        - iOS 走 Node 服务的 swipe RPC（单次受控坐标滑动，不触发 AI 多步滚动）；
        - from_ratio / to_ratio 可选起止点（屏幕比例 (x, y)，0~1，不是像素坐标）：
          页面只有某个区域响应手势时指定，如 `from_ratio=(0.5, 0.18), to_ratio=(0.5, 0.42)`。
        """
        d = (direction or '').strip().lower()
        if d not in SWIPE_PROMPTS:
            raise FlowError('ai_swipe 的 direction 只能是 up/down/left/right，收到 %r'
                            % (direction,))
        try:
            times = max(1, int(times or 1))
        except (TypeError, ValueError):
            raise FlowError('ai_swipe 的 times 必须是正整数')
        self._log('[flow] ai_swipe: %s%s%s', d,
                  ' x%d' % times if times > 1 else '',
                  '（%s→%s）' % (tuple(from_ratio), tuple(to_ratio))
                  if from_ratio and to_ratio else '')
        self._driver.swipe(d, times=times, from_ratio=from_ratio, to_ratio=to_ratio)
        if self._driver.platform == 'android':
            prompt = SWIPE_PROMPTS[d]
            if times > 1:
                prompt = '%s，连续滑动 %d 次' % (prompt, times)
            self._count(prompt)
        self._guard('ai_swipe(%s)' % d)

    def ai_wait_for(self, prompt: str, *, timeout_ms: int = 15000) -> None:
        """等到条件/元素出现再继续；超时抛 FlowAssertionError。"""
        if not (prompt or '').strip():
            raise FlowError('ai_wait_for 需要 prompt（要等什么出现）')
        self._check_prompt(prompt, 'ai_wait_for')
        self._log('[flow] ai_wait_for: %s（超时 %s ms）', prompt, timeout_ms)
        try:
            self._driver.wait_for(prompt, timeout_ms)
        except FlowAssertionError:
            raise
        except AssertionError as exc:
            raise FlowAssertionError('等待超时：%s（%s）' % (prompt, exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise FlowAssertionError('等待失败：%s（%s）' % (prompt, exc)) from exc
        self._guard('ai_wait_for(%s)' % str(prompt)[:60])

    def ai_query(self, key: str, prompt: str, *, type: str = 'string') -> Any:
        """从页面提取一个状态值并存入上下文，返回按 type 转换后的 Python 值。

        - key 用于后续 ctx.get(key)；会同步写入 driver 上下文（Android 兼容 ${{key}}）
        - type: 'string' / 'number' / 'boolean' / 'json'
        """
        key = (key or '').strip()
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', key or ''):
            raise FlowError('ai_query 的 key 必须是英文字母/数字/下划线: %r' % (key,))
        if type not in self._QUERY_TYPES:
            raise FlowError('ai_query 的 type 只能是 %s: %r'
                            % ('/'.join(self._QUERY_TYPES), type))
        if not (prompt or '').strip():
            raise FlowError('ai_query 需要 prompt（要问页面什么状态）')
        self._check_prompt(prompt, 'ai_query')
        self._log('[flow] ai_query %s(%s): %s', key, type, prompt)
        raw = self._driver.query(prompt)
        self._count(prompt)
        value = self._parse_query_value(raw, type)
        self.vars[key] = value
        self._driver.store_context(key, value)
        self._log('[flow] ai_query -> %s = %r', key, value)
        return value

    def ai_assert(self, prompt: str) -> None:
        """视觉断言（只用于不好量化的判断；能 ai_query 的优先用 ctx.check）。"""
        if not (prompt or '').strip():
            raise FlowError('ai_assert 需要 prompt')
        self._check_prompt(prompt, 'ai_assert')
        self._log('[flow] ai_assert: %s', prompt)
        try:
            res = self._driver.assert_visual(prompt)
        except FlowAssertionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise FlowAssertionError('视觉断言未通过：%s（%s）' % (prompt, exc)) from exc
        self._count(prompt)
        # Android：不成立就抛异常，成立返回 None；iOS：返回 {'pass': True}
        if res is False or (isinstance(res, dict) and res.get('pass') is False):
            raise FlowAssertionError('视觉断言未通过：%s' % prompt)
        if isinstance(res, str) and res.strip().lower() in ('false', 'no', '0', '否'):
            raise FlowAssertionError('视觉断言未通过：%s（返回：%s）'
                                     % (prompt, res.strip()))
        self._log('[flow] ai_assert 通过')

    # ---------------- 上下文 / 断言 / 跳过 ----------------
    def get(self, key: str, default: Any = None) -> Any:
        """取 ctx.ai_query 存下的值（找不到时退回 driver 上下文）。"""
        if key in self.vars:
            return self.vars[key]
        return self._driver.context.get(key, default)

    def param(self, key: str, default: Any = None) -> Any:
        """取业务流程参数（CLI --param k=v）。"""
        return self.params.get(key, default)

    def check(self, cond: Any, msg: str = '') -> None:
        """值断言：cond 为假立即抛 FlowAssertionError（带 msg）。"""
        if cond:
            return
        raise FlowAssertionError(msg or '值断言未通过')

    def skip(self, reason: str = '') -> None:
        """主动跳过本流程（结果记 skipped，不是失败）。"""
        raise FlowSkipped(reason or '流程被跳过')


def run_flow_function(engine, func, *,
                      params: Optional[Dict[str, Any]] = None,
                      reset: bool = True) -> Dict[str, Any]:
    """执行一个业务函数：连接/建会话 → 复位 → 调函数 → 汇总结果（不向外抛异常）。

    engine 可为 MidsceneAppEngine（Android）或 MidsceneIOSEngine（iOS）。
    返回 {'status': 'passed'|'failed'|'skipped', 'error', 'values', 'traceback', 'logs'}。
    """
    import traceback

    ctx = FlowContext(engine, params=params)
    result: Dict[str, Any] = {
        'status': 'passed', 'error': None, 'values': {},
        'traceback': None, 'logs': getattr(engine, 'logs', []),
    }
    try:
        ctx.begin()
        if reset:
            ctx.reset()
        func(ctx)
    except FlowSkipped as exc:
        result['status'] = 'skipped'
        result['error'] = str(exc)
        ctx._log('[flow] 跳过：%s', exc)
    except Exception as exc:  # noqa: BLE001
        result['status'] = 'failed'
        result['error'] = str(exc)
        result['traceback'] = traceback.format_exc()
        ctx._log('[flow] 失败：%s', exc)
    finally:
        result['values'] = dict(ctx.vars)
        result['logs'] = getattr(engine, 'logs', [])
        ctx.close()
    return result
