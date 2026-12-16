import logging
import os
import sys

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class UiAutomationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.ui_automation'
    verbose_name = 'UI自动化测试'

    def ready(self):
        """进程启动时清理「僵尸执行」。

        本项目的 UI 执行（playwright/selenium/appium/airtest/midscene）全部跑在
        **当前进程的 daemon 线程**里（没有 Celery worker）。进程一旦重启，线程立即消失，
        但库里那条记录仍然停在 running —— 前端会永远轮询「执行中…」且毫无反馈，
        用户看到的现象就是「跑着没反应了」。

        2026-12-14 实例：执行 #145（用例 47、airtest、92 步）在步骤 45/92 时，
        为了加载 airtest_engine.py / views.py 的改动重启了后端容器 → 线程被杀，
        状态永久停在 running。

        因此在本进程启动时（此刻必然没有任何执行线程在跑）把遗留的未结束记录
        判定为「被中断」，保留已完成步骤的证据，并给出可读原因。

        ⚠️ 判据成立的前提是**单进程部署**（docker_start.py 只起一个 runserver）。
        若将来改成 gunicorn 多 worker 或多机部署，必须换成「心跳时间字段」判据，
        否则 A worker 启动会把 B worker 正在跑的任务标成失败。
        """
        if os.environ.get('TESTHUB_SKIP_STALE_EXEC_CLEANUP') == '1':
            return
        # ⚠️ 只在真正的服务进程（manage.py runserver）里清理！
        # `ready()` 对**每个** django.setup() 的进程都会执行：docker exec python -c、
        # manage.py shell/migrate、临时脚本…… 任何一次查询都可能把
        # runserver 里正在跑的执行误标成 error（2026-12-14 执行 #153 就这样被
        # 我自己的查询脚本误杀了）。
        if not any('runserver' in str(a) for a in sys.argv[1:]):
            return
        try:
            from django.utils import timezone

            Model = self.get_model('TestCaseExecution')
            stale = list(
                Model.objects.filter(status__in=['pending', 'running'])
                .only('id', 'status', 'execution_logs')
            )
            if not stale:
                return

            now = timezone.now()
            for obj in stale:
                obj.status = 'error'
                obj.finished_at = now
                obj.error_message = '执行被中断：后端服务重启导致执行线程丢失，请重新执行'
                obj.execution_logs = (obj.execution_logs or '') + (
                    '\n[中断] 后端服务重启，执行线程已丢失，本次执行未跑完（已完成步骤的结果保留）')
                obj.save(update_fields=['status', 'finished_at', 'error_message', 'execution_logs'])

            ids = ', '.join(str(o.id) for o in stale)
            print('[执行清理] 已把 %d 条遗留的 running/pending 执行标记为 error：%s'
                  % (len(stale), ids))
            logger.warning('[执行清理] 启动时清理遗留执行 %d 条：%s', len(stale), ids)
        except Exception as exc:  # noqa: BLE001
            # 表尚未建立（docker_start.py 里的 migrate/manage.py 调用会先触发 ready）、
            # 只读库等场景都只应跳过，绝不能阻断启动。
            logger.debug('[执行清理] 跳过：%s', exc)
