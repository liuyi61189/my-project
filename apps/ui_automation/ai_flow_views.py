# -*- coding: utf-8 -*-
"""AI 流程编排（流程编排新线）的 HTTP 接口。

新线与现有 AI 用例（``ai-cases/``）、公共步骤库（``business-actions/``）**完全并行**，
不改动它们的表和执行逻辑：

- ``GET  ai-flows/functions/``            业务函数库：自动发现 ``ai_flows/`` 下的 ``flow_xxx(ctx)``
- ``GET  ai-flows/generation-template/``  生成模板（与平台外生成共用同一份文件）
- ``POST ai-flows/generate/``             自然语言 → 生成业务函数代码草稿（只生成不落库）

试跑入口（v1）：dev 容器内 CLI
``python manage.py run_flow_function <模块.函数> --device ... --app-config ...``。
平台内执行（子进程沙箱 + 运行记录）在后续阶段接入。
"""
from __future__ import annotations

import ast
import inspect
import logging
import os
import re
import textwrap

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

logger = logging.getLogger(__name__)

_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'ai_flows', 'GENERATION_TEMPLATE.md')
_TEMPLATE_REL = 'apps/ui_automation/ai_flows/GENERATION_TEMPLATE.md'


def _flow_function_dict(name, fn):
    """把一个业务函数整理成前端列表需要的结构。"""
    module_name, _, func_name = name.rpartition('.')
    try:
        doc = inspect.getdoc(fn) or ''
    except Exception:  # noqa: BLE001
        doc = ''
    try:
        code = inspect.getsource(fn)
    except Exception:  # noqa: BLE001
        code = ''
    src = (inspect.getsourcefile(fn) or '').replace('\\', '/')
    if '/apps/' in src:
        rel = 'apps/' + src.split('/apps/', 1)[-1]
    else:
        rel = os.path.basename(src)
    return {
        'name': name,
        'module': module_name,
        'func_name': func_name,
        'file': rel,
        'doc': doc,
        'code': code,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def flow_functions(request):
    """业务函数库（只读，自动发现 ai_flows/ 下的 flow_xxx(ctx)）。"""
    from .ai_flows import list_flows, resolve_flow

    results = []
    for name in list_flows():
        try:
            fn = resolve_flow(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning('[AI 流程] 解析业务函数 %s 失败: %s', name, exc)
            continue
        results.append(_flow_function_dict(name, fn))
    return Response({'results': results, 'count': len(results)})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def generation_template(request):
    """共用生成模板原文（平台外生成直接复制，平台内生成也读这份文件）。"""
    try:
        with open(_TEMPLATE_PATH, 'r', encoding='utf-8') as f:
            text = f.read()
    except OSError as exc:
        logger.warning('[AI 流程] 读取生成模板失败: %s', exc)
        return Response({'error': '读取生成模板失败：%s' % exc},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    return Response({
        'template': text,
        'chars': len(text),
        'path': _TEMPLATE_REL,
    })


def _extract_python_code(content: str) -> str:
    """从模型输出里抠出 Python 代码块（兼容 ```python 围栏 / 无围栏）。"""
    text = (content or '').strip()
    m = re.search(r'```(?:python|py)?\s*\n(.*?)```', text, re.DOTALL | re.IGNORECASE)
    if m:
        return textwrap.dedent(m.group(1)).strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    return text.strip()


def _static_check_code(code: str):
    """轻量静态检查（只提示不拦截）：语法、入口函数、import、time.sleep。"""
    warnings = []
    if not code.strip():
        return ['模型没有返回代码']
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return ['代码存在语法错误：%s（第 %s 行）' % (exc.msg, exc.lineno)]

    flow_funcs = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith('flow_')
    ]
    if not flow_funcs:
        warnings.append('没有找到入口函数 def flow_xxx(ctx)（入口函数名必须以 flow_ 开头）')
    elif not flow_funcs[0].args.args or flow_funcs[0].args.args[0].arg != 'ctx':
        warnings.append('入口函数 %s 的第一个参数应为 ctx' % flow_funcs[0].name)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            warnings.append('第 %s 行出现 import：业务函数不应 import 任何库' % node.lineno)
        if (isinstance(node, ast.Attribute) and node.attr == 'sleep') or (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == 'sleep'):
            warnings.append('第 %s 行出现 sleep：等待请用 ctx.ai_wait_for(...)' % node.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'print':
            warnings.append('第 %s 行出现 print：日志由 SDK 自动记录' % node.lineno)
    return warnings


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_flow_function(request):
    """自然语言 → 生成 Python 业务函数代码草稿（只生成、不落库）。

    入参：description（必填）、app_name（可选）。
    使用 ``GENERATION_TEMPLATE.md`` 作为 system prompt，与平台外生成共用同一份规则。
    """
    description = (request.data.get('description') or '').strip()
    if not description:
        return Response({'error': '请填写需求描述（自然语言）'},
                        status=status.HTTP_400_BAD_REQUEST)
    app_name = (request.data.get('app_name') or '').strip()

    try:
        with open(_TEMPLATE_PATH, 'r', encoding='utf-8') as f:
            template = f.read()
    except OSError as exc:
        logger.warning('[AI 流程] 读取生成模板失败: %s', exc)
        return Response({'error': '读取生成模板失败：%s' % exc},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    from apps.requirement_analysis.models import AIModelConfig

    # 与 generate-steps 同口径：按角色优先级挑一个启用的模型配置
    config = None
    for role in ('midscene_vision', 'writer', 'analyzer'):
        config = AIModelConfig.objects.filter(role=role, is_active=True).first()
        if config:
            break
    if config is None:
        return Response(
            {'error': '未配置可用于生成业务函数的模型：请在「模型配置」里启用 '
                      'midscene_vision / writer / analyzer 任一角色'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE)

    app_hint = ('被测应用：%s\n' % app_name) if app_name else ''
    user_prompt = (
        '%s请严格按模板要求，为下面这段回归流程拆解步骤并生成业务函数：\n"""\n%s\n"""\n\n'
        '只输出一个 Python 代码块（入口函数 def flow_xxx(ctx)）。'
        % (app_hint, description))

    try:
        from langchain_openai import ChatOpenAI

        llm = ChatOpenAI(
            model=config.model_name,
            api_key=config.api_key,
            base_url=config.base_url,
            temperature=0.0,
        )
        resp = llm.invoke([
            {'role': 'system', 'content': template},
            {'role': 'user', 'content': user_prompt},
        ])
        content = getattr(resp, 'content', '') or ''
        if isinstance(content, list):
            content = ''.join(
                c.get('text', '') if isinstance(c, dict) else str(c) for c in content)
    except Exception as exc:  # noqa: BLE001
        logger.warning('[AI 流程] 生成业务函数失败: %s', exc)
        return Response({'error': '生成失败：%s' % exc},
                        status=status.HTTP_502_BAD_GATEWAY)

    code = _extract_python_code(content)
    warnings = _static_check_code(code)
    return Response({
        'success': True,
        'code': code,
        'warnings': warnings,
        'model': config.model_name,
        'message': '已生成业务函数草稿（未落库）。人工确认后请放入仓库 ai_flows/，并在 dev 用 CLI 试跑',
    })
