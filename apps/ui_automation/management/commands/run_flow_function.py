"""CLI：试跑一个 AI 回归业务函数（流程编排新线）。

真机验证通过后再把业务函数提交进 ``apps/ui_automation/ai_flows/`` 仓库。

示例（dev 容器内）::

    python manage.py run_flow_function calendar.flow_verify_week_view \
        --device 9 --app-config 3

    python manage.py run_flow_function ai_flows.calendar.flow_verify_week_view \
        --device 192.168.8.71:5555 --app-config 万年历 \
        --param account=demo --model-source legacy

    # iOS 设备（需 WDA 就绪，AppDevice.wda_host/wda_port 已配置）：
    python manage.py run_flow_function calendar.flow_verify_week_view \
        --device 2 --app-config 4

    python manage.py run_flow_function          # 不带 flow：列出全部可发现业务函数
"""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections


class Command(BaseCommand):
    help = '试跑一个 AI 回归业务函数（ai_flows/ 下的 flow_xxx），真机执行并打印实时日志'

    def add_arguments(self, parser):
        parser.add_argument(
            'flow', nargs='?',
            help='业务函数，如 calendar.flow_verify_week_view；省略则列出全部可用函数')
        parser.add_argument('--device', help='AppDevice 的 id / udid / 名称')
        parser.add_argument('--app-config', help='AppConfig 的 id / 名称')
        parser.add_argument(
            '--param', action='append', default=[],
            help='业务流程参数 key=value，可重复（业务函数用 ctx.param 读取）')
        parser.add_argument(
            '--model-source', default='legacy', choices=['legacy', 'ai_mode'],
            help='视觉模型来源：legacy=AIModelConfig(midscene_vision)，ai_mode=AI 智能模式配置'
                 '（iOS 首次拉起 Node 服务时生效）')
        parser.add_argument('--workspace', default='', help='工作目录（默认 media/midscene）')
        parser.add_argument('--no-reset', action='store_true', help='不先复位/拉起被测应用')

    # ---------------- 解析辅助 ----------------
    @staticmethod
    def _resolve_device(ref: str):
        from apps.ui_automation.models import AppDevice

        if not ref:
            raise CommandError('缺少 --device（AppDevice 的 id / udid / 名称）')
        qs = AppDevice.objects.all()
        dev = qs.filter(id=int(ref)).first() if ref.isdigit() else None
        if dev is None:
            dev = qs.filter(udid=ref).first()
        if dev is None:
            matches = list(qs.filter(name=ref))
            if len(matches) > 1:
                raise CommandError('设备名称 %r 不唯一，请用 id 或 udid' % ref)
            dev = matches[0] if matches else None
        if dev is None:
            raise CommandError('找不到设备 %r（可用 id / udid / 名称）' % ref)
        return dev

    @staticmethod
    def _resolve_app_config(ref: str):
        from apps.ui_automation.models import AppConfig

        if not ref:
            raise CommandError('缺少 --app-config（AppConfig 的 id / 名称）')
        qs = AppConfig.objects.all()
        cfg = qs.filter(id=int(ref)).first() if ref.isdigit() else None
        if cfg is None:
            matches = list(qs.filter(name=ref))
            if len(matches) > 1:
                raise CommandError('应用配置名称 %r 不唯一，请用 id' % ref)
            cfg = matches[0] if matches else None
        if cfg is None:
            raise CommandError('找不到应用配置 %r（可用 id / 名称）' % ref)
        return cfg

    @staticmethod
    def _parse_params(items):
        params = {}
        for raw in items or []:
            if '=' not in raw:
                raise CommandError('--param 必须是 key=value 形式，收到 %r' % raw)
            key, _, value = raw.partition('=')
            key = key.strip()
            if not key:
                raise CommandError('--param 的 key 不能为空: %r' % raw)
            # 尽量还原 bool/number/json；解析不了就当字符串
            text = value.strip()
            if text in ('true', 'false'):
                params[key] = (text == 'true')
                continue
            try:
                params[key] = json.loads(text)
            except Exception:  # noqa: BLE001
                params[key] = value
        return params

    def _build_ios_engine(self, device, app_config, model_source):
        """构造 iOS 引擎：MidsceneIOSEngine（@midscene/ios Node RPC + WDA）。"""
        from apps.ui_automation.midscene_ios_engine import MidsceneIOSEngine

        wda_host = (getattr(device, 'wda_host', '') or '').strip()
        wda_port = getattr(device, 'wda_port', None) or 8100
        if not wda_host:
            raise CommandError(
                'iOS 设备「%s」未配置 WDA 主机：请在「设备管理」里填写 WDA主机'
                '（手机 USB 所在电脑的 IP，如 192.168.8.71）' % device.name)

        model_config = None
        if model_source == 'ai_mode':
            from apps.ui_automation.models import (
                AiModeModelConfig, get_active_ai_mode_config)
            cfg, err = get_active_ai_mode_config(AiModeModelConfig.ROLE_VISION)
            if not cfg:
                raise CommandError(err or 'AI 智能模式未配置视觉模型')
            model_config = cfg.as_runtime_config()

        engine = MidsceneIOSEngine(
            wda_host=wda_host,
            wda_port=wda_port,
            model_config=model_config,
            default_bundle_id=(app_config.package_name or ''),
        )
        # iOS 引擎的 _log 不回调 log_sink：包一层把每行实时打到终端
        orig_log = engine._log

        def _tee_log(fmt, *args, _orig=orig_log, _eng=engine):
            _orig(fmt, *args)
            if _eng.logs:
                self.stdout.write(_eng.logs[-1])

        engine._log = _tee_log
        return engine

    # ---------------- 入口 ----------------
    def handle(self, *args, **options):
        from apps.ui_automation.ai_flows import list_flows, resolve_flow
        from apps.ui_automation.flow_sdk import run_flow_function
        from apps.ui_automation.midscene_engine import MidsceneAppEngine

        if not options.get('flow'):
            flows = list_flows()
            if not flows:
                self.stdout.write('ai_flows/ 下还没有可发现的业务函数（flow_xxx）')
                return
            self.stdout.write('可用业务函数（%d 个）:' % len(flows))
            for name in flows:
                self.stdout.write('  ' + name)
            return

        try:
            func = resolve_flow(options['flow'])
        except LookupError as exc:
            raise CommandError(str(exc))

        device = self._resolve_device(options.get('device'))
        app_config = self._resolve_app_config(options.get('app_config'))
        params = self._parse_params(options.get('param'))
        platform = (device.platform or '').strip().lower()
        if platform == 'android':
            close_old_connections()
            engine = MidsceneAppEngine(
                app_config=app_config,
                device=device,
                workspace=options.get('workspace') or None,
                model_source=options['model_source'],
                log_sink=lambda line: self.stdout.write(line),
            )
        elif platform == 'ios':
            close_old_connections()
            engine = self._build_ios_engine(device, app_config, options['model_source'])
        else:
            raise CommandError(
                'FlowContext 暂不支持 platform=%r 的设备（当前支持 android / ios）'
                % device.platform)
        self.stdout.write(
            '[run_flow_function] %s | device=%s[%s](%s) | app_config=%s(%s) | params=%s'
            % (options['flow'], device.name, platform, device.udid,
               app_config.name, app_config.platform, params or '{}'))

        try:
            result = run_flow_function(
                engine, func, params=params, reset=not options.get('no_reset'))
        finally:
            close_old_connections()

        if result.get('values'):
            self.stdout.write('[run_flow_function] 提取的上下文值: %s' % result['values'])

        status = result.get('status')
        if status == 'skipped':
            self.stdout.write(self.style.WARNING(
                '[run_flow_function] 结果：skipped — %s' % (result.get('error') or '')))
            return
        if status != 'passed':
            if options.get('verbosity', 1) >= 2 and result.get('traceback'):
                self.stderr.write(result['traceback'])
            raise CommandError('业务函数执行失败：%s' % (result.get('error') or '未知错误'))

        self.stdout.write(self.style.SUCCESS('[run_flow_function] 结果：passed'))
