"""日历回归 · 参考业务函数（转写自 2026-12-16 对话里的「周视图测试」TS 脚本）。

来源模板：``apps/ui_automation/ai_flows/GENERATION_TEMPLATE.md``
试跑：
  Android：``python manage.py run_flow_function calendar.flow_verify_week_view --device <id> --app-config 1``
  iOS：    ``python manage.py run_flow_function calendar.flow_verify_week_view --device 2 --app-config 4``

说明（2026-12-16 iOS 真机实测修正）：
  - 万年历 App 的滑动手势对区域敏感：上滑收起月→周从内容区起手；下滑展开周→月、
    左右切周要在日历行区域起手，否则会滑进信息流/打开每日一言全屏页，
    因此下滑与左右滑动用 from_ratio/to_ratio 指定日历区域。
  - 当前周默认高亮选中的是「今天」，不是本周第一天（切到其它周才选中该周首日）；
    原 TS 脚本「默认选中首日」的断言与真实 UI 不符，这里改为断言默认选中今天。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型提示；执行时由 CLI/平台注入 FlowContext
    from apps.ui_automation.flow_sdk import FlowContext

# 万年历 iOS 真机实测：日历网格在屏幕上部（y≈18%~42%），下滑/左右滑动必须在该区域起手
_CAL_DOWN_FROM = (0.5, 0.18)
_CAL_DOWN_TO = (0.5, 0.42)
_CAL_LEFT_FROM = (0.75, 0.20)
_CAL_LEFT_TO = (0.25, 0.20)
_CAL_RIGHT_FROM = (0.25, 0.20)
_CAL_RIGHT_TO = (0.75, 0.20)


def flow_verify_week_view(ctx: "FlowContext") -> None:
    """步骤拆解：
    0. 前置归一化：若当前是周视图（只显示一行日期），下滑展开为月视图
    1. 从月视图上滑进入周视图，等待周视图出现
    2. 左右滑动切换周（左滑 1 次、右滑 2 次）
    3. 提取「高亮选中的日期是否是今天」并断言默认选中今天
    4. 点击非当天日期，再点右上角「今」回到本周并断言
    5. 打开年月日期选择器，选一个非今天日期并确定，等待周视图刷新
    6. 下滑恢复月视图（整月网格），等待恢复完成
    """
    _ensure_month_view(ctx)
    _open_week_view(ctx)
    _swipe_weeks(ctx)

    today_selected = ctx.ai_query(
        'today_selected',
        '周视图中被高亮选中的日期是否是今天？只回答 true 或 false',
        type='boolean',
    )
    ctx.check(today_selected, '周视图应默认选中今天')

    ctx.ai_tap('周视图横排日期中非当天的任意日期')
    ctx.ai_tap('右上角的「今」按钮')
    ctx.ai_assert('周视图已回到包含今天的那一周')

    _open_date_picker(ctx)
    ctx.ai_act('在日期选择器中选择一个非今天的日期，点击确定')
    ctx.ai_wait_for('周视图刷新为所选日期所在的周')

    _back_to_month_view(ctx)


def _ensure_month_view(ctx: "FlowContext") -> None:
    """前置归一化：若当前是周视图（只显示一行日期），先下滑展开为月视图。

    注意：不要在这里点底部「万年历」标签 —— 2026-12-16 实测该 App 在日历页
    顶部时再点已选中的「万年历」标签，会弹出「日历模式切换」浮层挡住页面。
    """
    in_week_view = ctx.ai_query(
        'in_week_view',
        '当前日历区域是否只显示一行日期（周视图，而不是整月多行网格）？只回答 true 或 false',
        type='boolean',
    )
    if in_week_view:
        ctx.ai_swipe('down', from_ratio=_CAL_DOWN_FROM, to_ratio=_CAL_DOWN_TO)
        ctx.ai_wait_for('日历区域展开为月视图：显示整月多行日期网格')


def _open_week_view(ctx: "FlowContext") -> None:
    ctx.ai_swipe('up')
    ctx.ai_wait_for('周视图已展开：日历区域只显示当前这一周的一行日期（7 天）')


def _swipe_weeks(ctx: "FlowContext") -> None:
    ctx.ai_swipe('left', from_ratio=_CAL_LEFT_FROM, to_ratio=_CAL_LEFT_TO)
    ctx.ai_swipe('right', from_ratio=_CAL_RIGHT_FROM, to_ratio=_CAL_RIGHT_TO)
    ctx.ai_swipe('right', from_ratio=_CAL_RIGHT_FROM, to_ratio=_CAL_RIGHT_TO)


def _open_date_picker(ctx: "FlowContext") -> None:
    ctx.ai_tap('顶部中间的「年月日期选择器」')


def _back_to_month_view(ctx: "FlowContext") -> None:
    ctx.ai_swipe('down', from_ratio=_CAL_DOWN_FROM, to_ratio=_CAL_DOWN_TO)
    ctx.ai_wait_for('日历区域展开为月视图：显示整月多行日期网格')
