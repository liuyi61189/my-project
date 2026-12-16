"""TestHub AI 回归 · 业务流程函数库（流程编排新线）。

约定：
- 每个模块对应一个业务域，里面放流程入口函数 ``flow_<snake_name>(ctx)``；
- 私有辅助函数以 ``_`` 开头（同样接收 ctx），不会被当成流程入口；
- 只依赖 ``apps.ui_automation.flow_sdk.FlowContext``，**不要** import midscene 底层、
  不要写坐标/像素（坐标护栏会直接拦截）；
- 生成模板见同目录 ``GENERATION_TEMPLATE.md``：平台外生成（复制给外部 AI）与
  平台内生成（作为 system prompt）**共用这一份**，避免两套口径漂移。

CLI 试跑（dev 容器内，验证通过后再提交进仓库）::

    python manage.py run_flow_function calendar.flow_verify_week_view \\
        --device <id|udid|名称> --app-config <id|名称>
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Callable, Dict, List

FLOW_PREFIX = 'flow_'


def _iter_modules():
    for mod in pkgutil.iter_modules(__path__):
        if mod.name.startswith('_'):
            continue
        yield importlib.import_module('%s.%s' % (__name__, mod.name))


def _collect_flows() -> Dict[str, Callable]:
    """扫描本包下所有模块，收集 ``模块.函数名`` -> 函数。"""
    flows: Dict[str, Callable] = {}
    for m in _iter_modules():
        if m.__name__ == __name__:
            continue
        short_mod = m.__name__.rsplit('.', 1)[-1]
        for name, fn in inspect.getmembers(m, inspect.isfunction):
            if not name.startswith(FLOW_PREFIX):
                continue
            if getattr(fn, '__module__', None) != m.__name__:
                continue
            if not list(inspect.signature(fn).parameters):
                continue
            flows['%s.%s' % (short_mod, name)] = fn
    return flows


def list_flows() -> List[str]:
    """列出所有可发现的流程入口（``模块.函数名``，按名称排序）。"""
    return sorted(_collect_flows().keys())


def resolve_flow(ref: str) -> Callable:
    """按名字取流程入口。

    支持三种写法：
    - ``calendar.flow_verify_week_view``（推荐）
    - ``ai_flows.calendar.flow_verify_week_view``
    - ``flow_verify_week_view``（在全部模块里唯一时）
    """
    ref = (ref or '').strip()
    if not ref:
        raise LookupError('未指定业务函数名')
    if ref.startswith('ai_flows.'):
        ref = ref[len('ai_flows.'):]
    flows = _collect_flows()
    if ref in flows:
        return flows[ref]
    matches = [fn for key, fn in flows.items() if key.rsplit('.', 1)[-1] == ref]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise LookupError(
            '业务函数名 %r 不唯一，请用 模块.函数 形式：%s'
            % (ref, ', '.join(sorted(flows))))
    raise LookupError(
        '找不到业务函数 %r。可用：%s' % (ref, ', '.join(sorted(flows)) or '(空)'))
