"""
纯 Airtest 录制引擎（直连设备 ADB，无需 Appium Server）

与 AppiumTestEngine 保持相同接口，使现有录制视图（start_recording / recording_page /
record_action / generate_recording_case）可以无缝切换到 Airtest 驱动：

  - connect()                      建立设备连接
  - activate_app(pkg)              唤起 App
  - disconnect()                   断开
  - dump_page_elements()           返回与 smart_locator.dump_page_elements 同 schema 的控件列表
  - get_screenshot_base64()        返回截图 base64，供 _get_screenshot_base64 复用
  - execute_step(step_data)        在真机真实执行某一步，返回 {success, error}

连接地址：
  - Android: Android://{adb_host}:{adb_port}/{serial}
            默认 adb_host=host.docker.internal，adb_port=5037（宿主机 adb server 需对容器可达）。
  - iOS    : iOS:///{wda_url}
            其中 wda_url 为设备端 WDA(WebDriverAgent) 经 iproxy/tidevice/wdaproxy 代理后的
            HTTP 地址，如 http://host.docker.internal:8100 或 http://192.168.1.10:8100。
            iOS 真机无需 adb，不依赖宿主 adb server。
"""
import base64
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

import cv2
import numpy as np
from django.conf import settings

#: adb"热"缓存：serial -> 最后成功时间（进程内 + 文件双写）。
#:
#: 为什么用文件（2026-12-14）：容器经 Docker 代理到宿主 adb server，
#: **空闲后的首次连接实测卡 ~96s**（宿主本地 adb 同刻 0.08s ⇒ 不是设备问题）。
#: 而每次 `docker restart` 都会清空进程内缓存 ⇒ 每次部署后第一轮必然白等 96s。
#: 落盘后，5 分钟内重启也走 10s 快路径。
_ADB_WARM = {}
_ADB_WARM_FILE = '/tmp/testhub_adb_warm.json'


def _load_warm(key):
    ts = _ADB_WARM.get(key)
    if ts:
        return ts
    try:
        import json
        with open(_ADB_WARM_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        ts = float(data.get(key) or 0)
        if ts:
            _ADB_WARM[key] = ts
        return ts
    except Exception:
        return 0.0


def _mark_warm(key):
    ts = time.time()
    _ADB_WARM[key] = ts
    try:
        import json
        data = {}
        try:
            with open(_ADB_WARM_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
        data[key] = ts
        with open(_ADB_WARM_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f)
    except Exception:
        pass



class AirtestRecordingEngine:
    """Airtest 移动端录制引擎（Android）"""

    # 标记，供 smart_locator.dump_page_elements 分派
    engine_type = 'airtest'

    #: dump 结果 TTL（秒）。同一时刻只有一个真实 dump，其余调用复用。
    #:
    #: 为什么必须缓存（2026-12-14 录制卡死排查）：
    #:   录制期间有三路并发在抢同一个 UiAutomation/Poco 连接 ——
    #:     ① 前端 2s 轮询 recording_page（dump + 截图）
    #:     ② 用户点镜像 record_action（执行 + dump + 截图）
    #:     ③ getevent 线程每检测到一个手势就 _find_element_at（又一次 dump）
    #:   一次 dump 在真机上要 0.5~2s，一旦某次调用比轮询间隔还慢，
    #:   下一轮请求就开始叠加；叠加又让每次 dump 更慢 ⇒ 正向反馈，
    #:   表现为"录到几十步后越来越慢，最后彻底卡死"。
    #:   缓存 + 串行化把并发收敛成"同一时刻只有一路在访问设备"。
    DUMP_CACHE_TTL = 0.8

    #: 抢锁最长等待（秒）。等不到就直接返回缓存/空列表，**绝不无限阻塞** ——
    #: 阻塞住的是 HTTP 请求线程，前端会一直转圈，看起来就是"卡死"。
    #: 取 0.8s：比一次真实 dump 短得多，意味着"设备正忙就先用旧数据"，
    #: 宁可界面晚一个轮询周期更新，也不让请求排队。
    IO_LOCK_TIMEOUT = 0.8

    def __init__(self, serial=None, platform='android', app_package='',
                 adb_host=None, adb_port=None, wda_url=None, new_command_timeout=600):
        self.serial = serial
        self.platform = (platform or 'android').lower()
        self.app_package = app_package or ''
        # adb_host 可能两种形态：纯 IP("192.168.8.95") 或 "IP:端口"(如 "192.168.8.95:5037")。
        # 若已含端口则拆出 host 与 port，避免 _build_uri 拼出 "IP:port:port" 非法地址。
        _raw_host = adb_host or getattr(settings, 'AIRTEST_ADB_HOST', 'host.docker.internal')
        _raw_port = adb_port if adb_port is not None else getattr(settings, 'AIRTEST_ADB_PORT', 5037)
        if ':' in str(_raw_host):
            _parts = str(_raw_host).rsplit(':', 1)
            if _parts[1].isdigit():
                self.adb_host = _parts[0]
                self.adb_port = int(_parts[1])
            else:
                self.adb_host = _raw_host
                self.adb_port = int(_raw_port)
        else:
            self.adb_host = _raw_host
            self.adb_port = int(_raw_port)
        # iOS WDA 地址（http://host:port），Airtest 模式连 iOS 时使用
        self.wda_url = wda_url or getattr(settings, 'AIRTEST_IOS_WDA_URL', 'http://127.0.0.1:8100')
        self.new_command_timeout = new_command_timeout
        self.device = None
        self.poco = None
        self.display_size = (1080, 2400)  # 兜底，connect 后会被真实值覆盖
        # 兼容现有录制辅助函数对 engine.driver.get_screenshot_base64 的调用
        self.driver = self

        # 设备访问串行化 + dump 缓存（见 DUMP_CACHE_TTL 说明）。
        # 用 RLock：execute_step 内部会再调 dump/截图，同线程重入不能自锁死。
        self._io_lock = threading.RLock()
        self._alive = False              # 保活线程开关（disconnect 置 False）
        self._poco_broken = False        # Poco dump 超时后置 True：本会话不再用 Poco
        self._keepalive_thread = None
        self._dump_cache = (0.0, None)   # (时间戳, 控件列表)
        self._shot_cache = (0.0, '')     # (时间戳, 截图 base64)







    # ==================== 连接管理 ====================

    def _build_uri(self):
        if self.platform == 'ios':
            # Airtest iOS URI 形如 iOS:///http://host:port（三段斜杠）。
            # 支持直接传入 iOS:// 开头或纯 http:// 开头的 wda_url。
            wda = (self.wda_url or '').strip()
            if wda.startswith('iOS://'):
                return wda
            if wda.startswith('http'):
                return f"iOS:///{wda}"
            # 兜底：当作 host:port
            return f"iOS:///{wda}"
        base = f"Android://{self.adb_host}:{self.adb_port}"
        return f"{base}/{self.serial}" if self.serial else f"{base}/"

    #: Poco 初始化最长等待（秒）。
    #:
    #: 为什么必须有超时（2026-12-14 线上实测，执行记录一直 running 十几分钟）：
    #:   `AndroidUiautomationPoco(...)` 会往设备装 pocoservice 并用
    #:   `am instrument` 启动它，然后**阻塞等待服务就绪**。MIUI/HyperOS 上
    #:   「USB 调试（安全设置）」未开、或设备弹了安装/权限确认框没人点，
    #:   这一步就会**永远阻塞**——日志停在 `javacap ... Capture server listening`，
    #:   之后没有 Poco 成功/失败任何输出，执行记录卡在 running，手机也毫无反应。
    #:   超时后降级为 uiautomator dump（本引擎的 dump/点击/截图都有 adb 兜底路径），
    #:   宁可功能少一点，也不能让整条执行挂死。
    POCO_INIT_TIMEOUT = 20

    #: 是否启用 Poco（Android）。默认 **False**（原因见 connect() 内说明）。
    #: 需要时可 `AIRTEST_ENABLE_POCO=1` 环境变量打开。
    POCO_ENABLED = str(os.environ.get('AIRTEST_ENABLE_POCO', '')).lower() in ('1', 'true', 'yes')

    #: adb 可执行文件候选（容器自带 platform-tools）
    ADB_BIN_CANDIDATES = ('/opt/platform-tools/adb', 'adb')

    def _adb_bin(self):
        for cand in self.ADB_BIN_CANDIDATES:
            if os.path.exists(cand):
                return cand
            found = shutil.which(cand)
            if found:
                return found
        return 'adb'

    def _adb_raw(self, args, timeout=15):
        """直接调用 adb 可执行文件（不经过 Airtest 封装，便于加超时）。

        为什么绕开 Airtest 的 `device.shell`（2026-12-14 实测）：
          设备授权弹窗/休眠时，`adb shell` 可能卡 **100 秒以上**后才返回
          （实测 `adb shell echo hi` 128s，紧接着 `wm size` 0.21s）。
          Airtest 的封装没有超时，一路阻塞；这里用 subprocess timeout 兜住。
        """
        cmd = [self._adb_bin(), '-H', str(self.adb_host), '-P', str(self.adb_port or 5037)]
        if self.serial:
            cmd += ['-s', str(self.serial)]
        cmd += list(args)
        return subprocess.run(cmd, capture_output=True, timeout=timeout)

    #: adb 通道"热"状态的保留时长（秒）。热态下探测只等 ADB_PROBE_TIMEOUT。
    ADB_WARM_TTL = 300
    ADB_PROBE_TIMEOUT = 10
    #: 冷启动时允许的最长首条 shell 等待。
    #:
    #: ⚠️ 2026-12-14 修正：原先我把"首条 adb 慢"归因于屏幕熄灭/USB 挂起，**这是错的**
    #:   （用户指出屏幕全程未熄）。复测：屏幕常亮、空闲 90s/60s 后首条 shell
    #:   仅 **0.08s / 0.06s**。真正规律是——**每次卡顿都伴随我们自己遗留的
    #:   未返回 adb 会话**（超时/被放弃的 Poco instrument、hung 的 `input tap`）。
    #:   所以：超时必须清理设备端残留 + 动作可重试，而不是靠"等设备醒"。
    #: 冷态长等待上限（秒）。实测容器→宿主 adb 空闲后首连约 96s，故给 130。
    ADB_COLD_TIMEOUT = 130
    #: 保活间隔（秒）：低成本探活，顺带让 adb 会话不被动回收。
    ADB_KEEPALIVE_INTERVAL = 20

    #: shell 超时后要清掉的设备端残留命令（本地进程被 kill 后，设备端仍在跑）。
    #: ⚠️ 不要加 'instrument'：那是 Poco 自己的测试进程，杀掉会让 Poco 反复重启。
    LEFTOVER_KILL_PATTERNS = ('input tap', 'input swipe', 'monkey')

    def _probe_once(self, timeout):
        """单次探测 adb（设备能执行 shell）。返回 (ok, 原因)。"""
        try:
            r = self._adb_raw(['shell', 'echo', 'poco-ok'], timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, 'adb shell 超过 %ds 无返回' % timeout
        except Exception as exc:  # noqa: BLE001
            return False, 'adb 调用失败: %s' % exc
        out = (r.stdout or b'').decode('utf-8', 'replace')
        if 'poco-ok' in out:
            return True, ''
        err = (r.stderr or b'').decode('utf-8', 'replace').strip()
        return False, (err or out.strip() or 'adb 无输出')[:200]

    #: 单条 adb shell 动作的超时（秒）。`input tap`/swipe 正常 <0.3s，
    #: 给 15s 足够覆盖唤醒抖动；超时按"该步失败"返回，不再永久挂住。
    SHELL_ACTION_TIMEOUT = 15

    def _shell(self, cmd, timeout=None):
        """执行一条设备 shell 命令（带超时）。

        ⚠️ 为什么不能直接用 `self._shell(...)`（2026-12-14 实测）：
          Airtest 的封装**没有超时**。设备熄屏/首次唤醒时 `adb shell` 首条
          要 96~128 秒（实测），`device.shell` 就一直阻塞 ⇒ 执行记录卡在
          "步骤 N" 那行不往下走（用户看到"第 13 步卡住"），线程永不返回。
        """
        if self.platform == 'ios':
            return self.device.shell(cmd)
        try:
            r = self._adb_raw(['shell', cmd], timeout=timeout or self.SHELL_ACTION_TIMEOUT)
            return (r.stdout or b'').decode('utf-8', 'replace')
        except subprocess.TimeoutExpired:
            # 本地 adb 客户端被 kill，但**设备端命令还在跑**（`input tap` 会挂住），
            # 后续命令就会排在它后面一起变慢。必须主动清掉再报错。
            self._kill_leftovers()
            raise RuntimeError('adb 命令超时（%ss）：%s' % (timeout or self.SHELL_ACTION_TIMEOUT, cmd))

    def _kill_leftovers(self):
        """清掉设备端卡住的 shell 命令（超时后调用，避免拖慢后续步骤）。"""
        if self.platform == 'ios':
            return
        for pat in self.LEFTOVER_KILL_PATTERNS:
            try:
                self._adb_raw(['shell', 'pkill', '-f', pat], timeout=6)
            except Exception:
                pass

    def probe_adb(self):
        """探测 adb 通道是否就绪。返回 (ok, 原因)。

        两段式（2026-12-14 实测校准）：
          ① 热态（5 分钟内成功过）→ 只等 10s；
          ② 冷态 → 先快速试 10s，失败再来**一次长等待**（`ADB_COLD_TIMEOUT`）。
        为什么必须给 130s：容器经 Docker 代理访问宿主 adb server，
        **空闲后的首次连接实测会卡 ~96s**（宿主机本地 adb 同刻只 0.08s，
        所以不是设备问题）。之前用 6 次×10s 重试，每次都在卡死连接上重来、
        永远等不到它自己恢复，反而必然失败。
        热态用文件持久化，容器重启后 5 分钟内仍然走快路径。
        """
        key = str(self.serial or '')
        warm = (time.time() - _load_warm(key)) < self.ADB_WARM_TTL
        if warm:
            ok, why = self._probe_once(self.ADB_PROBE_TIMEOUT)
            if ok:
                _mark_warm(key)
                return True, ''
            print('[Airtest] adb 热态探测未响应（%s），改走冷态长等待…' % why, flush=True)
        else:
            ok, why = self._probe_once(self.ADB_PROBE_TIMEOUT)
            if ok:
                _mark_warm(key)
                return True, ''
            print('[Airtest] adb 首次探测无响应（%s）——容器到宿主 adb 首次连接'
                  '实测可能卡 ~96s，继续等待，最长 %ds…'
                  % (why, self.ADB_COLD_TIMEOUT), flush=True)

        ok, why2 = self._probe_once(self.ADB_COLD_TIMEOUT)
        if ok:
            _mark_warm(key)
            print('[Airtest] adb 已连通（长等待后恢复）', flush=True)
            return True, ''
        return False, why2

    #: Poco 的设备端服务包名（超时/残留时必须强制停掉）
    POCO_SERVICE_PKGS = ('com.netease.open.pocoservice',
                         'com.netease.poco.uiautomator')

    def _reset_poco_service(self):
        """强制停掉设备端 pocoservice / 卡住的 monkey。

        为什么必须做（2026-12-14 找到了"Poco 初始化特别慢"的真凶）：
          上一次 Poco 初始化超时后，我们只是**放弃线程**，设备上的
          `com.netease.open.pocoservice` 进程还在（实测 `ps -A` 可见）。
          下次初始化会挂在这个僵尸进程/旧 instrument 上 ⇒ 又超时；
          而且它会拖慢 `screencap`（实测截图 30s 超时、raw 33.7s）。
          清理后同一台设备实测：connect 3.76s、Poco **就绪**、
          screenshot 0.43s、dump 0.11s、activate 0.49s（总计 4.84s）。
        """
        for pkg in self.POCO_SERVICE_PKGS:
            try:
                self._adb_raw(['shell', 'am', 'force-stop', pkg], timeout=10)
            except Exception:
                pass
        try:
            # 只清 monitor/monkey 这类会阻塞 shell 的残留，不影响正常命令
            self._adb_raw(['shell', 'pkill', '-f', 'monkey'], timeout=8)
        except Exception:
            pass

    def wake_up(self):
        """点亮屏幕并尝试解锁（无密码时）。

        为什么必须做（2026-12-14 实测，同一台设备前后差 100 倍）：
          熄屏/锁屏状态下 `adb exec-out screencap -p` 会**阻塞几十秒到超时**
          （实测 >60s 超时；raw `screencap` 也要 33.7s），
          `uiautomator dump`、`am start`、Poco 服务启动同样会异常慢。
          执行 `input keyevent 224`(WAKEUP) + `wm dismiss-keyguard` 之后，
          `screencap -p` 稳定 **0.57s**。这正是"Poco 初始化特别慢"的真实原因。
        """
        if self.platform == 'ios':
            return
        for args in (['shell', 'input', 'keyevent', '224'],
                     ['shell', 'wm', 'dismiss-keyguard'],
                     # ⭐⭐ 关键：USB 连接期间保持常亮。
                     # 熄屏后设备 USB 会挂起，**下一条 adb 命令要等 60~128 秒**
                     # （实测 echo 60.89s；随后命令又 0.06s）。
                     # 加这行后空闲 60s 再测首条 shell = 0.06s。
                     ['shell', 'svc', 'power', 'stayon', 'usb']):
            try:
                self._adb_raw(args, timeout=10)
            except Exception:
                pass

    def start_keepalive(self):
        """后台保活：定期 `adb shell true`，防止设备中途休眠导致后续命令卡住。"""
        if self.platform == 'ios' or self._keepalive_thread is not None:
            return

        def _loop():
            while self._alive:
                time.sleep(self.ADB_KEEPALIVE_INTERVAL)
                if not self._alive:
                    break
                try:
                    self._adb_raw(['shell', 'true'], timeout=20)
                except Exception:
                    pass

        self._keepalive_thread = threading.Thread(target=_loop, daemon=True)
        self._keepalive_thread.start()

    def connect(self):
        """连接设备（Android 直连宿主机 adb；iOS 连 WDA HTTP 地址）"""
        from airtest.core.api import connect_device

        print(f"[Airtest] 正在连接设备 {self._build_uri()}", flush=True)

        if self.platform != 'ios':
            # ⭐ 先探 adb：设备"未授权/休眠"时，后面每一步都会各自超时，
            #   看起来就是「Poco 初始化很慢」——实际是 adb 通道根本没通。
            #   探不通就**立即**失败并给出可操作提示，不浪费 45s+15s+15s。
            ok, why = self.probe_adb()
            if not ok:
                raise RuntimeError(
                    '设备 adb 无响应（%s）。请检查：① 手机上点「允许 USB 调试」授权弹窗；'
                    '② 小米/红米等需在开发者选项里开启「USB 调试（安全设置）」；'
                    '③ 电脑上执行 adb kill-server 后重新连接设备。' % why)
            print('[Airtest] adb 通道正常', flush=True)
            self._alive = True
            self.start_keepalive()   # 防止执行中途设备再休眠
            # ⭐ 先点亮/解锁：熄屏锁屏时 screencap / uiautomator / Poco 启动
            #   都会慢到超时（实测 screencap >60s vs 唤醒后 0.57s）
            self.wake_up()
            print('[Airtest] 已尝试唤醒设备（keyevent 224 + dismiss-keyguard）', flush=True)

        self.device = connect_device(self._build_uri())
        print('[Airtest] 设备连接成功，开始初始化 Poco', flush=True)

        # 屏幕尺寸走 `wm size`（实测 0.2s）。
        # ⚠️ 不要访问 `device.display_info`：它会**懒加载 Airtest 屏幕代理**，
        #   push minicap → `mv: bad '/data/local/tmp/minicap'` 失败 → javacap 兜底，
        #   线上实测这一坨花了 **4 分钟以上**（10:38:48 开始 → 10:43:19 才有 javacap 日志），
        #   而录制/执行只用到尺寸数值，没必要付这个代价。
        if self.platform != 'ios':
            try:
                r = self._adb_raw(['shell', 'wm', 'size'], timeout=8)
                m = re.search(r'(\d+)\s*x\s*(\d+)',
                              (r.stdout or b'').decode('utf-8', 'replace'))
                if m:
                    self.display_size = (int(m.group(1)), int(m.group(2)))
                    print('[Airtest] 屏幕分辨率 %dx%d' % self.display_size, flush=True)
            except Exception:
                pass

        # 初始化 Poco（best-effort，失败则退化为 uiautomator dump 坐标操作）。
        # 放进独立线程 + join 超时：真卡死时主线程能继续，不至于整条执行挂住。
        self.poco = None
        holder = {}

        # android 侧**默认不启用 Poco**（`AIRTEST_ENABLE_POCO=1` 才开）。
        #
        # 2026-12-14 实测结论：该设备的 pocoservice 会**自行重启**
        # （日志里反复 `am start pocoservice/.TestActivity` + `am instrument`），
        # 重启期间 `input tap` 会被卡 >15s ⇒ 步骤超时、执行卡住。
        # 而本引擎的点击/断言/定位**本来就只用坐标 + uiautomator dump**
        # （dump 实测 0.10~0.42s，197 个控件），Poco 只提供"更漂亮的 dump"，
        # 收益远小于它带来的重启风险 ⇒ 默认关掉，需要时用环境变量开。
        if self.platform != 'ios' and not self.POCO_ENABLED:
            self._reset_poco_service()   # 顺手清掉上一版残留的 pocoservice
            print('[Airtest] Poco 已禁用（AIRTEST_ENABLE_POCO 未开启），使用 uiautomator dump',
                  flush=True)
            if self.app_package:
                self._start_app_with_timeout(self.app_package)
            return True

        # ⭐ 先清理设备端残留的 pocoservice（上次超时留下的僵尸会拖死本次初始化）
        if self.platform != 'ios':
            self._reset_poco_service()

        def _init_poco():
            try:
                if self.platform == 'ios':
                    from poco.drivers.ios import iosPoco
                    holder['poco'] = iosPoco()
                else:
                    from poco.drivers.android.uiautomation import AndroidUiautomationPoco
                    holder['poco'] = AndroidUiautomationPoco(
                        self.device, use_airtest_input=True, screenshot_each_action=False
                    )
            except Exception as exc:  # noqa: BLE001
                holder['error'] = exc

        t = threading.Thread(target=_init_poco, daemon=True)
        t.start()
        t.join(self.POCO_INIT_TIMEOUT)
        if t.is_alive():
            print('[Airtest] Poco 初始化超时 %.0fs，降级为 uiautomator dump 方式'
                  '（常见原因：设备「USB调试(安全设置)」未开启，或设备上有安装/权限确认框）'
                  % self.POCO_INIT_TIMEOUT, flush=True)
            # 清掉这次留下的僵尸服务，否则下次初始化还会挂在它上面（拖到又一次超时）
            self._reset_poco_service()
        elif holder.get('error') is not None:
            print(f"[Airtest] Poco 初始化失败（将 fallback 到 uiautomator dump）: "
                  f"{holder['error']}", flush=True)
        else:
            self.poco = holder.get('poco')
            print('[Airtest] Poco 初始化成功', flush=True)

        # 启动被测 App（best-effort，加超时）。
        # ⚠️ 2026-12-14 线上二次踩坑：这里同样会**无限阻塞** ——
        #    `start_app` 走 `monkey`/`am start`，设备熄屏、锁屏、或 MIUI
        #    弹了「USB 调试」授权框没点时，adb shell 一直不返回。
        #    表现：日志停在「Poco 初始化超时…降级」这一行，之后既没
        #    「✓ 连接成功」也没有任何步骤日志，前端一直显示执行中。
        #    调用方（views.run_airtest_test）后面还会再调一次 activate_app，
        #    所以这里超时直接放弃也不会漏掉启动动作。
        if self.app_package:
            self._start_app_with_timeout(self.app_package)
        return True

    #: 启动 App 的最长等待（秒）
    START_APP_TIMEOUT = 15

    def _start_app_with_timeout(self, package_name, timeout=None):
        """带超时的启动 App，返回是否已发出启动命令。"""
        timeout = timeout or self.START_APP_TIMEOUT
        box = {}

        def _run():
            try:
                box['ok'] = bool(self.device.start_app(package_name))
            except Exception as exc:  # noqa: BLE001
                box['error'] = exc

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            print('[Airtest] 启动 App「%s」超时 %.0fs（设备可能熄屏/锁屏或有授权框），跳过'
                  % (package_name, timeout), flush=True)
            return False
        if box.get('error') is not None:
            print('[Airtest] 启动 App 失败: %s' % box['error'], flush=True)
            return False
        return True

    #: 启动后等待主界面就绪的最长时间（秒）。冷启动实测 4~6s，留足余量。
    APP_READY_TIMEOUT = 20

    def _wait_app_ready(self, timeout=None, min_elements=5):
        """启动应用后等主界面**真正渲染完成**，再执行后续步骤。

        为什么必须有（2026-12-14 用例 #60）：launch_app 只负责"发出启动命令"，
        App 冷启动要 4~6s，而下一步的 wait_time 只有 1s —— 第 2 步就在闪屏页/
        加载页上盲点，整条用例从第 2 步起全部错位。固定 sleep 赌不过启动耗时
        （冷/热启动差好几倍），所以用锚点等待：
          ① 前台 Activity/窗口属于目标包名（排除桌面、系统弹窗）；
          ② dump 出的控件数 ≥ min_elements（首页内容真的渲染出来了）。
        超时则打印警告并继续（后续步骤靠元素定位兜底），不让整个执行卡死。
        """
        if self.platform == 'ios' or not self.app_package:
            return True
        timeout = timeout or self.APP_READY_TIMEOUT
        deadline = time.time() + timeout
        skipped_ads = 0
        while time.time() < deadline:
            # ① 前台检查：mResumedActivity（通用）+ mCurrentFocus（部分版本）
            try:
                focus = self._shell(
                    'dumpsys activity activities 2>/dev/null | grep -E '
                    '"mResumedActivity|mCurrentFocus" ; '
                    'dumpsys window windows 2>/dev/null | grep mCurrentFocus')
                if isinstance(focus, bytes):
                    focus = focus.decode('utf-8', 'ignore')
            except Exception:
                focus = ''
            if self.app_package not in (focus or ''):
                time.sleep(0.8)
                continue
            # ①b 闪屏/开屏广告 activity 检测：类名含 splash/welcome 等关键字
            #    ⇒ 主界面还没到。dump 会穿透全屏 overlay 看到底下的主页控件
            #    （2026-12-15 执行162：万年历闪屏+开屏广告期间判据①②全部
            #    "满足"，前 4 步在闪屏/广告上盲操作，第 8 步起整条用例错位），
            #    所以控件数判据对覆盖层失效，只能靠 activity 名识别。
            #    识别到时顺带点掉「跳过」按钮，尽量让主界面快点出来。
            if self._is_splash_activity(focus):
                if self._try_skip_ad() is not None:
                    skipped_ads += 1
                time.sleep(0.8)
                continue
            # ② 首页控件已渲染（闪屏页通常控件很少甚至 dump 失败）
            try:
                els = self.dump_page_elements(force=True)
            except Exception:
                els = []
            if len(els) >= min_elements:
                time.sleep(0.5)  # 渲染完成后稍作缓冲，让动画/异步内容落位
                print('[Airtest] 应用主界面就绪（控件 %d 个%s）'
                      % (len(els), '，已跳过 %d 次广告' % skipped_ads if skipped_ads else ''),
                      flush=True)
                return True
            self._try_skip_ad()
            time.sleep(0.8)
        print('[Airtest] 等待应用主界面就绪超时 %ds（前台或控件数未满足），继续执行'
              % timeout, flush=True)
        return False

    #: 闪屏/开屏广告 activity 类名关键字（匹配 mResumedActivity / mCurrentFocus
    #: 行里 `包名/类名` 的类名部分）。不匹配时行为退化为原判据，不会更差。
    SPLASH_ACTIVITY_RE = re.compile(
        r'splash|welcome|advert|adactivity|launch_?ad|ad_?launch', re.I)

    #: 广告「跳过」按钮识别：text「跳过」「跳过 1」/resource-id 含 skip 等
    SKIP_TEXT_RE = re.compile(r'^跳过\s*\d*$')
    SKIP_ID_RE = re.compile(r'skip|jump_|ad_close|close_ad|advert', re.I)

    def _is_splash_activity(self, focus_text):
        """前台是否为闪屏/广告类 activity（按类名关键字判断）。"""
        for line in (focus_text or '').splitlines():
            if self.app_package not in line:
                continue
            seg = line.split(self.app_package, 1)[1].lstrip('/')
            name = seg.split()[0] if seg.split() else ''
            if name and self.SPLASH_ACTIVITY_RE.search(name):
                return True
        return False

    def _try_skip_ad(self):
        """找并点击当前页面的广告「跳过」按钮，返回点击坐标或 None。"""
        try:
            for el in self.dump_page_elements(force=True):
                text = str(el.get('text') or el.get('chinese_name') or '').strip()
                val = str(el.get('value') or '')
                short = val.split(':id/')[-1].lower()
                if not (self.SKIP_TEXT_RE.match(text)
                        or (el.get('clickable') and self.SKIP_ID_RE.search(short))):
                    continue
                cx, cy = el.get('center_x'), el.get('center_y')
                if cx is None or cy is None:
                    continue
                self._shell('input tap %d %d' % (int(cx), int(cy)))
                print('[Airtest] 检测到开屏广告/闪屏，已点击「%s」(%d,%d)'
                      % (text or short, cx, cy), flush=True)
                return (int(cx), int(cy))
        except Exception as e:
            print('[Airtest] 广告跳过检测异常（忽略）: %s' % e, flush=True)
        return None

    def activate_app(self, package_name):
        """唤起 App（与 Appium 引擎同名方法，供 start_recording 统一调用）。

        同样带超时：录制的冷启动预检、每条用例执行都会调它，
        设备一熄屏就会卡在这里（见 `_start_app_with_timeout` 说明）。
        """
        if package_name:
            self._start_app_with_timeout(package_name)

    def disconnect(self):
        """断开（Airtest 会话无需显式 quit，置空即可）。

        顺带把 `svc power stayon usb` 关掉，避免把设备长期留在常亮状态。
        """
        self._alive = False
        self._keepalive_thread = None
        if self.platform != 'ios':
            try:
                self._adb_raw(['shell', 'svc', 'power', 'stayon', 'false'], timeout=8)
            except Exception:
                pass
        self.device = None
        self.poco = None

    # ==================== 截图 / 层级 ====================

    def get_screenshot_base64(self, max_age=0.0):
        """Airtest snapshot() 返回 numpy 数组，用 cv2 编码为 PNG base64。
        
        fallback: 若 snapshot() 失败则走 adb shell screencap -p 确保一定能拿到截图。

        Args:
            max_age: 允许复用多久以内的截图（秒）。0 = 必须新截。
                录制轮询传正值可避免"轮询在截图、用户点击也在截图"互相排队
                （截图是单次最重的设备操作，也最容易把 HTTP 线程堵死）。

        Returns:
            base64 字符串；拿不到时抛 RuntimeError（调用方 `_get_screenshot_base64`
            会吞掉并返回空串，不阻断录制）。
        """
        if max_age > 0:
            ts, cached = self._shot_cache
            if cached and time.time() - ts < max_age:
                return cached
        lock = self._io_lock
        if not lock.acquire(timeout=self.IO_LOCK_TIMEOUT):
            ts, cached = self._shot_cache
            if cached:
                return cached  # 拿旧的也比把请求拖死强
            raise RuntimeError('设备忙（另一路截图/操作未返回），本次截图跳过')
        try:
            # 轮询取图（max_age>0）走**单次短超时**：正常 screencap 0.3~0.6s，
            # 熄屏/通道拥塞时原来会 30s×2 = 持锁 60 秒，而用户点镜像的
            # record_action 是 blocking 排队的 ⇒ 表现为"点了没反应、越点越死"。
            # 宁可这一轮没图（沿用旧图），也不能把 _io_lock 按分钟占住。
            out = self._shot_base64_locked(
                attempts=1 if max_age > 0 else 2,
                timeout=5 if max_age > 0 else 30,
            )
            self._shot_cache = (time.time(), out)
            return out
        finally:
            lock.release()

    def _shot_base64_locked(self, attempts=2, timeout=10):
        """真实截图（调用方必须已持有 self._io_lock）。

        Args:
            attempts: 尝试次数。录制轮询传 1（拿不到就算了，别拖住锁）。
            timeout: 单次 adb screencap 超时。默认 10s：
                执行链路最坏 10s×2=20s（熄屏时先 wake_up 再试），而不是原来
                30s×2=60s —— 那 60 秒里 `_io_lock` 被占住，录制点镜像、
                轮询、自动捕获反查全部只能干等，用户看到的就是"卡住没反应"。
                截图本来 0.3~0.6s，10s 已经非常宽松。

        ⚠️ 顺序**必须**是"先 adb exec-out screencap"，不能先 snapshot()
        （2026-12-14 实测）：`device.snapshot()` 会触发 Airtest 屏幕代理懒初始化
        （push minicap → `mv: bad ...` 失败 → javacap 兜底），首张截图要多等
        **4 分钟以上**。`exec-out screencap -p` 直接拿到 PNG 字节，
        实测 0.3~0.6s，且不会 init 那套代理；exec-out 也不做 CRLF 转换，
        比 `shell screencap -p` 更安全。
        """
        if self.platform != 'ios':
            # Android **只用** adb screencap，绝不再退回 snapshot()。
            # 2026-12-14 实测：screencap 超时(12s) 后回退 snapshot()，
            # 后者触发 minicap/javacap 初始化，单张截图 **229 秒**。
            attempts = max(1, int(attempts or 1))
            for attempt in range(attempts):
                try:
                    r = self._adb_raw(['exec-out', 'screencap', '-p'], timeout=timeout)
                    data = r.stdout or b''
                    if data[:8] == b'\x89PNG\r\n\x1a\n':
                        return base64.b64encode(data).decode('utf-8')
                except Exception:
                    pass
                # 首次失败/超时多半是熄屏：唤醒后再试一次（单次模式不唤醒）
                if attempt == 0 and attempts > 1:
                    self.wake_up()
                time.sleep(0.3)
            raise RuntimeError('截图失败：adb screencap %d 次均超时/无 PNG 返回'
                               '（设备可能熄屏或 adb 通道拥塞）' % attempts)
        # iOS：只能用 Airtest 原生 snapshot()
        try:
            img = self.device.snapshot()
            if isinstance(img, np.ndarray):
                ok, buf = cv2.imencode('.png', img)
                if ok:
                    return base64.b64encode(buf).decode('utf-8')
            # 部分版本返回 PIL Image
            import io
            b = io.BytesIO()
            img.save(b, 'PNG')
            return base64.b64encode(b.getvalue()).decode('utf-8')
        except Exception:
            pass

        raise RuntimeError('截图失败:screencap 与 snapshot() 均不可用')

    def dump_page_elements(self, force=False):
        """取当前页面控件列表（带串行化 + TTL 缓存）。

        Args:
            force: True 时绕过缓存、强制真实 dump。
                ⚠️ 只有"轮询等元素出现"这类**必须看到最新状态**的循环才传 True
                （见 `_resolve_element_coords`）；录制面板刷新不该传，
                否则缓存形同虚设、又回到多路并发抢设备的老问题。

        为什么加锁与缓存（2026-12-14 录制卡死排查）：
            录制期间三路并发共用同一个 Poco/UiAutomation 连接（前端轮询、
            用户点镜像记录、getevent 手势反查控件）。一次 dump 要 0.5~2s，
            一旦比轮询间隔（2s）还慢，请求就开始叠加；叠加让每次 dump 更慢，
            形成正向反馈 ⇒ 录到几十步后彻底卡死。
            这里用 RLock 把并发收敛成单路，并用 TTL 缓存让相邻调用共享结果。
        """
        now = time.time()
        ts, cached = self._dump_cache
        if not force and cached is not None and now - ts < self.DUMP_CACHE_TTL:
            return cached

        lock = self._io_lock
        if not lock.acquire(timeout=self.IO_LOCK_TIMEOUT):
            # 设备正被其它线程占用（截图/上一步操作未返回）：
            # 直接给上次结果，**绝不排队等待** —— 等待会把 HTTP 线程一起堵住，
            # 前端看到的就是"界面转圈卡死"。
            return cached or []
        try:
            out = self._dump_page_elements_locked()
            self._dump_cache = (time.time(), out)
            return out
        finally:
            lock.release()

    #: 单次 Poco dump 的超时（秒）。正常 0.1~0.5s。
    #:
    #: 为什么必须加（2026-12-14 实测：重放到第 10 步就停住）：
    #:   日志显示 Poco 在**自行重启服务**（`am start pocoservice/.TestActivity` +
    #:   `am instrument ... InstrumentedTestAsLauncher`），而 `poco.dump()` 的 RPC
    #:   **没有超时**，一旦服务端不回包就永久阻塞 ⇒ 步骤永远不结束。
    #:   超时后本次会话永久关闭 Poco（`_poco_broken`），全部走 uiautomator dump，
    #:   功能不受影响（dump 0.1s、点击用坐标）。
    POCO_DUMP_TIMEOUT = 8

    #: 最近一次"元素定位失败、回退录制坐标"的警告文本（None=无）。
    #: 由 _resolve_element_coords 写入、execute_step 读取并带进步骤结果，
    #: 最终出现在执行日志里 —— 用户据此定位第一处页面偏移。
    _last_locator_fallback = None

    def _poco_dump_with_timeout(self):
        """带超时的 `poco.dump()`；超时则关闭 Poco 并返回 None。"""
        box = {}

        def _run():
            try:
                box['tree'] = self.poco.dump()
            except Exception as exc:  # noqa: BLE001
                box['error'] = exc

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(self.POCO_DUMP_TIMEOUT)
        if t.is_alive():
            self._poco_broken = True
            print('[Airtest] Poco dump 超时 %ds（服务端无响应，常见于 Poco 自行重启服务），'
                  '本次会话改用 uiautomator dump' % self.POCO_DUMP_TIMEOUT, flush=True)
            self.poco = None
            self._kill_leftovers()
            return None
        if box.get('error') is not None:
            raise box['error']
        return box.get('tree')

    def _dump_page_elements_locked(self):
        """真实 dump（调用方必须已持有 self._io_lock）。"""
        if self.poco is not None and not self._poco_broken:
            try:
                tree = self._poco_dump_with_timeout()
                tree = tree or {}
                root = tree.get('root', tree) if isinstance(tree, dict) else tree
                w, h = self.display_size
                out = []
                seen = set()

                def walk(node):
                    if not isinstance(node, dict):
                        return
                    payload = node.get('payload', {}) or {}
                    rid = (payload.get('resourceId') or payload.get('name') or '').strip()
                    text = (payload.get('text') or '').strip()
                    typ = payload.get('type') or payload.get('name') or ''
                    visible = payload.get('visible', True)
                    touchable = payload.get('touchable', False)
                    pos = payload.get('pos')
                    size = payload.get('size')

                    cx = cy = x1 = y1 = x2 = y2 = None
                    bstr = ''
                    if pos and size and w and h:
                        sw, sh = size[0], size[1]
                        x1 = int((pos[0] - sw / 2) * w)
                        y1 = int((pos[1] - sh / 2) * h)
                        x2 = int((pos[0] + sw / 2) * w)
                        y2 = int((pos[1] + sh / 2) * h)
                        cx = int((x1 + x2) / 2)
                        cy = int((y1 + y2) / 2)
                        bstr = f"[{x1},{y1}][{x2},{y2}]"

                    if rid:
                        strategy = 'id'
                        value = rid
                        label = text or rid.split(':id/')[-1]
                    elif text and visible:
                        strategy = 'xpath'
                        value = f"//*[@text='{text}']"
                        label = text
                    else:
                        strategy = None

                    if strategy and visible:
                        key = (strategy, value, bstr)
                        if key not in seen:
                            seen.add(key)
                            out.append({
                                'chinese_name': label,
                                'strategy': strategy,
                                'value': value,
                                'text': text,
                                'class_name': typ,
                                'clickable': bool(touchable),
                                'bounds': bstr,
                                'center_x': cx,
                                'center_y': cy,
                            })

                    for child in node.get('children', []) or []:
                        walk(child)

                walk(root)
                if out:
                    return out
            except Exception as exc:
                print(f"[Airtest] Poco dump 失败，fallback 到 uiautomator: {exc}", flush=True)
        return self._dump_via_uiautomator()

    def _dump_via_uiautomator(self):
        """通过 adb shell uiautomator dump 解析当前页面控件（Poco 不可用时的 fallback）。

        适用于远程 ADB / 容器环境 Poco 服务无法正常初始化的场景。
        """
        out = []
        try:
            if self.platform == 'ios':
                self._shell('uiautomator dump /sdcard/window_dump.xml')
                raw = self._shell('cat /sdcard/window_dump.xml')
                if isinstance(raw, bytes):
                    raw = raw.decode('utf-8', errors='ignore')
            else:
                # 走 adb + subprocess 超时：dump 本身 1~3s，但 adb 通道卡死时
                # 无超时的 `device.shell` 会一直挂着（2026-12-14 实测 echo 128s）。
                # ⚠️ 超时不能太长：录制期间 dump 是持 _io_lock 执行的，25s 挂住 =
                # 轮询连续 busy 14 次（28 秒）→ 前端弹「设备已 28 秒无响应」，
                # 而其实设备活着、步骤也在录（2026-12-14 第二次实测）。
                # dump 偶发挂住时宁可放弃这次反查（降级坐标），8s 足够正常 dump 用。
                self._adb_raw(['shell', 'uiautomator', 'dump', '/sdcard/window_dump.xml'],
                              timeout=8)
                r = self._adb_raw(['exec-out', 'cat', '/sdcard/window_dump.xml'], timeout=6)
                raw = (r.stdout or b'').decode('utf-8', errors='ignore')
            if not raw or not raw.strip().startswith('<'):
                return out
            root = ET.fromstring(raw)
            seen = set()

            def _bounds_to_center(b):
                # bounds="[x1,y1][x2,y2]"
                import re as _re
                m = _re.findall(r'\[(\d+),(\d+)\]', b or '')
                if len(m) >= 2:
                    x1, y1 = int(m[0][0]), int(m[0][1])
                    x2, y2 = int(m[1][0]), int(m[1][1])
                    return x1, y1, x2, y2, (x1 + x2) // 2, (y1 + y2) // 2
                return None, None, None, None, None, None

            def walk(node):
                if node.tag not in ('node', 'hierarchy'):
                    return
                if node.tag == 'node':
                    rid = (node.get('resource-id') or '').strip()
                    text = (node.get('text') or '').strip()
                    content = (node.get('content-desc') or '').strip()
                    typ = node.get('class') or ''
                    clickable = node.get('clickable') == 'true'
                    enabled = node.get('enabled') == 'true'
                    visible = not (node.get('enabled') == 'false' and node.get('scrollable') == 'false')
                    x1, y1, x2, y2, cx, cy = _bounds_to_center(node.get('bounds'))
                    if cx is None:
                        return
                    # content-desc 作为文本兜底（如 ImageButton 没有 text）
                    display_text = text or content
                    if rid:
                        strategy = 'id'
                        value = rid
                        label = display_text or rid.split(':id/')[-1]
                    elif display_text and visible:
                        strategy = 'xpath'
                        value = f"//*[@text='{display_text}']"
                        label = display_text
                    else:
                        strategy = None
                    if strategy and visible:
                        bstr = f"[{x1},{y1}][{x2},{y2}]"
                        key = (strategy, value, bstr)
                        if key not in seen:
                            seen.add(key)
                            out.append({
                                'chinese_name': label,
                                'strategy': strategy,
                                'value': value,
                                'text': display_text,
                                'class_name': typ,
                                'clickable': clickable and enabled,
                                'bounds': bstr,
                                'center_x': cx,
                                'center_y': cy,
                            })
                for child in node:
                    walk(child)

            walk(root)
        except Exception as exc:
            print(f"[Airtest] uiautomator dump fallback 也失败: {exc}", flush=True)
        return out

    # ==================== 步骤执行 ====================

    def _dispatch(self, action_type, element, input_value):
        """按 action_type 执行设备动作（不含日志/截图，便于整体重试一次）。"""
        if action_type in ('click', 'tap'):
            self._do_click(element)
        elif action_type == 'double_tap':
            self._do_double_tap(element)
        elif action_type == 'long_press':
            self._do_long_press(element)
        elif action_type in ('fill', 'input'):
            self._do_input(element, input_value)
        elif action_type == 'clear':
            self._do_clear(element)
        elif action_type == 'swipe':
            self._do_swipe(element, input_value)
        elif action_type == 'scroll':
            self._do_scroll(element, input_value)
        elif action_type == 'screenshot':
            # 截图走 adb screencap（snapshot 会触发 minicap/javacap，极慢）
            self.get_screenshot_base64()
        elif action_type == 'wait':
            time.sleep(float(input_value or 1))
        elif action_type == 'back':
            self._shell('input keyevent 4')
        elif action_type == 'home':
            self._shell('input keyevent 3')
        elif action_type == 'launch_app':
            if self.app_package:
                self._start_app_with_timeout(self.app_package)
                # ⭐ 启动后等主界面就绪再继续：否则第 2 步就在闪屏页盲点，
                #    整条用例从第 2 步起全部错位（2026-12-14 用例 #60 实测）
                self._wait_app_ready()
        elif action_type == 'close_app':
            if self.app_package:
                self.device.stop_app(self.app_package)
        elif action_type in ('assert', 'getText'):
            # 统一用 dump+坐标判定元素是否存在，避免依赖 Poco 选择器语义
            try:
                self._resolve_element_coords(element)
            except Exception:
                raise AssertionError(f"断言元素不存在: {element.get('value') or element.get('name')}")
        else:
            raise ValueError(f"不支持的操作类型: {action_type}")

    def execute_step(self, step_data: dict) -> dict:
        """在真机真实执行一步，返回 {success, error}"""
        result = {'success': False, 'error': None, 'screenshot': None}
        try:
            action_type = (step_data.get('action_type') or '').lower()
            element = step_data.get('element') or {}
            input_value = step_data.get('input_value', '') or ''
            wait_time = step_data.get('wait_time', 0) or 0

            if wait_time > 0:
                time.sleep(wait_time / 1000.0)

            # 点击有效性校验：点击前抓一份控件树签名，点击后对比。
            # 2026-12-15 用例 #60 步骤 24：点击 weather_forecast_view 定位成功、
            # 接口成功，但页面根本没切到天气 tab —— "定位成功"抓不住这类
            # 点击无效果，只能靠前后对比。
            before_sig = None
            if action_type in ('click', 'tap'):
                try:
                    before_sig = self._page_signature()
                except Exception:
                    before_sig = None

            try:
                self._dispatch(action_type, element, input_value)
            except Exception as first_err:  # noqa: BLE001
                # 一次重试：卡顿多由"上一轮遗留的卡住会话"造成，
                # 先清设备端残留、再唤醒，重试一次通常就能过
                # （单纯靠"等"没意义，实测空闲 90s 后首条 shell 本来就只有 0.08s）。
                print('[Airtest] 步骤失败，清理残留后重试一次: %s' % first_err, flush=True)
                self._kill_leftovers()
                self.wake_up()
                self._dispatch(action_type, element, input_value)

            # 动作已改变界面 ⇒ 旧 dump/截图必须作废（否则下一步读到上一页的控件）
            self._dump_cache = (0.0, None)
            self._shot_cache = (0.0, '')
            result['success'] = True

            # 点击有效性：前后控件树完全一致 ⇒ 点击没产生任何效果。
            # 缓冲 0.6s 让页面切换动画落地，避免把"正在加载"误判成无变化。
            if before_sig is not None:
                try:
                    time.sleep(0.6)
                    after_sig = self._page_signature()
                    if after_sig is not None and after_sig == before_sig:
                        self._last_locator_fallback = (
                            '⚠ 点击后页面无变化：点击可能落在无效区域或目标未响应，'
                            '页面已偏离录制预期')
                        print('[Airtest] ' + self._last_locator_fallback, flush=True)
                except Exception:
                    pass

            # 元素定位失败、回退了录制坐标 ⇒ 页面可能已偏移，把警告带出去
            warn = getattr(self, '_last_locator_fallback', None)
            if warn:
                result['warning'] = warn
                self._last_locator_fallback = None
            # 每步成功后自动截屏，返回 base64 供前端逐步查看
            try:
                b64 = self.get_screenshot_base64()
                result['screenshot'] = f'data:image/png;base64,{b64}' if b64 else None
            except Exception:
                result['screenshot'] = None
        except Exception as e:
            result['success'] = False
            result['error'] = str(e)
            # 失败时自动截屏，返回 base64 供前端展示
            try:
                b64 = self.get_screenshot_base64()
                result['screenshot'] = f'data:image/png;base64,{b64}' if b64 else None
            except Exception:
                result['screenshot'] = None
        return result

    # ---- 具体操作（坐标走 input tap/swipe，与 uiautomator 同坐标系；rid 优先用 Poco） ----

    def _resource_id(self, element):
        if not element:
            return None
        # LocatorStrategy.name 存的是大写 'ID'，必须 lower 后比较
        strategy = str(element.get('locator_strategy') or '').strip().lower()
        return element.get('value') if strategy == 'id' else None

    def _locate_by_dump(self, element, timeout, interval=0.8):
        """轮询 dump 当前页面，按 element 的定位串匹配控件坐标。

        匹配成功返回 (cx, cy)；超时抛 ValueError。这是"等元素出现"的路径，
        必须每次 force dump（吃缓存永远看不到刚渲染出来的元素）。
        等待期间若被权限/更新/活动类弹窗挡住，自动点掉后继续等
        （最多 2 次）——弹窗不是页面偏移，不产生警告。
        """
        locator_value = element.get('value') or element.get('locator_value') or ''
        name = element.get('name') or ''
        candidates = []
        if locator_value:
            candidates.append(locator_value)
        if name and name != locator_value:
            candidates.append(name)

        deadline = time.time() + timeout
        popups_handled = 0
        while time.time() < deadline:
            matched = self._match_dump_element(
                self.dump_page_elements(force=True), candidates)
            if matched:
                return matched
            # 目标还没出现：先看是不是被弹窗挡住了
            if popups_handled < 2 and self._handle_popups() is not None:
                popups_handled += 1
                time.sleep(1.0)  # 弹窗关闭动画 + 页面切换
                continue
            time.sleep(interval)
        raise ValueError(f"未找到目标元素（等待 {int(timeout)}s 仍未出现）: {locator_value or name}")

    def _page_signature(self):
        """页面签名 = 控件树签名 + 前台焦点窗口（用于点击有效性对比）。

        只比控件树会误伤"点击输入框仅获焦"这类不改变树的点击——
        键盘弹出会改变 mCurrentFocus，所以把焦点窗口并入签名。
        dump 失败/为空返回 None（调用方跳过对比）。
        """
        try:
            els = self.dump_page_elements(force=True)
        except Exception:
            return None
        if not els:
            return None
        tree = tuple(sorted(
            (str(e.get('strategy')), str(e.get('value')), str(e.get('text')), str(e.get('bounds')))
            for e in els))
        try:
            focus = self._shell('dumpsys window windows 2>/dev/null | grep mCurrentFocus')
            if isinstance(focus, bytes):
                focus = focus.decode('utf-8', 'ignore')
        except Exception:
            focus = ''
        return (tree, (focus or '').strip())

    @staticmethod
    def _match_dump_element(els, candidates):
        """在 dump 元素列表里按定位串匹配，返回 (cx, cy) 或 None。"""
        for el in els:
            el_value = el.get('value') or ''
            el_strategy = el.get('strategy') or ''
            el_name = el.get('chinese_name') or el.get('text') or ''
            # 文本 xpath 值（//*[@text='x']）→ 提取 'x' 与控件 text 比对
            el_text = ''
            if el_strategy == 'xpath' and 'text=' in el_value:
                m = re.search(r"text='([^']*)'", el_value)
                if m:
                    el_text = m.group(1)
            matched = False
            for cand in candidates:
                if not cand:
                    continue
                if cand == el_value or cand == el_name or cand == el_text:
                    matched = True
                    break
                # resourceId 常写成短 id（clConfirmContainer）而 dump 出来是完整 id
                # （com.youloft.calorie:id/clConfirmContainer），允许互相包含/后缀匹配。
                cand_short = cand.split(':id/')[-1] if ':id/' in cand else cand.split('/')[-1]
                el_short = el_value.split(':id/')[-1] if ':id/' in el_value else el_value.split('/')[-1]
                if cand_short and el_short and (cand_short == el_short or
                                                 cand_short in el_value or
                                                 el_short in cand):
                    matched = True
                    break
            if matched and el.get('center_x') is not None and el.get('center_y') is not None:
                return int(el['center_x']), int(el['center_y'])
        return None

    # ---- 弹窗自动处理（2026-12-15）----
    #
    # 权限/更新/活动弹窗挡住目标元素 ≠ 页面偏移。识别到弹窗就点掉，
    # 点掉后定位成功 **不产生偏移警告、不触发「偏移即终止」**。
    # 白名单刻意收窄：
    #  - 允许类：权限弹窗必须放行，否则自动化走不下去；
    #  - 关闭类：只点中性按钮（以后再说/取消/关闭），**不放「确定」「好」**
    #    —— 那类按钮可能推进业务流程甚至触发"退出确认"。

    #: 弹窗「允许」类按钮文本（权限弹窗）
    POPUP_ALLOW_RE = re.compile(r'^(允许|仅本次允许|使用应用时允许|始终允许|同意|同意并继续)$')
    #: 弹窗中性「关闭」类按钮文本
    POPUP_DISMISS_RE = re.compile(
        r'^(我知道了|知道了|以后再说|下次再说|稍后再说|暂不(?:升级|更新)?|稍后|关闭|取消|拒绝|不允许|跳过|忽略)$')
    #: 弹窗按钮 resource-id 白名单（Android 权限控制器 + 常见 app 弹窗关闭键）
    POPUP_ALLOW_ID_RE = re.compile(r'permission_allow|btn_allow|allow_btn|btn_agree', re.I)
    POPUP_DISMISS_ID_RE = re.compile(
        r'iv_close|btn_close|close_btn|btn_cancel|dialog_close|btn_know|btn_later|btn_dismiss', re.I)

    def _handle_popups(self, els=None):
        """检测并点掉权限/更新/活动类弹窗。返回所点按钮描述，无弹窗返回 None。"""
        if els is None:
            try:
                els = self.dump_page_elements(force=True)
            except Exception:
                return None
        for group in (self.POPUP_ALLOW_RE, self.POPUP_DISMISS_RE):
            for el in els:
                text = str(el.get('text') or el.get('chinese_name') or '').strip()
                val = str(el.get('value') or '')
                short = val.split(':id/')[-1]
                hit_text = bool(group.match(text))
                if group is self.POPUP_ALLOW_RE:
                    hit_id = bool(self.POPUP_ALLOW_ID_RE.search(short))
                else:
                    hit_id = bool(el.get('clickable') and self.POPUP_DISMISS_ID_RE.search(short))
                if not (hit_text or hit_id):
                    continue
                cx, cy = el.get('center_x'), el.get('center_y')
                if cx is None or cy is None:
                    continue
                self._shell('input tap %d %d' % (int(cx), int(cy)))
                print('[Airtest] 自动处理弹窗：点击「%s」(%d,%d)' % (text or short, cx, cy), flush=True)
                return text or short
        return None

    def _resolve_element_coords(self, element, timeout=None, interval=0.8):
        """把 element 解析成屏幕坐标 (cx, cy)。

        ⚠️ 2026-12-14 起改为**元素定位优先**：
        原实现只要 element 带坐标就短路成"盲点坐标"——页面一旦偏移（广告、弹窗、
        加载慢），后续步骤全在错误页面上继续点且全部"成功"（用例 #60 第 25 步起
        连续 13 步点错页面）。现在：带 id/xpath 定位的元素先按元素找（轮询等出现），
        找不到时回退到录制坐标，但**通过 self._last_locator_fallback 带出警告**，
        让执行日志里能看到第一处页面偏移。
        """
        if not element:
            raise ValueError('目标元素为空')
        cx, cy = element.get('center_x'), element.get('center_y')
        locator_value = element.get('value') or element.get('locator_value') or ''
        # ⚠️ views 传来的 locator_strategy 是 LocatorStrategy.name，库里存的是
        # **大写 'ID'**；直接 `in ('id','xpath')` 永远 False —— 元素定位因此
        # 从未生效过（2026-12-14 用例 #60 第 20 步起仍盲点的根因）。统一 lower。
        strategy = str(element.get('locator_strategy') or '').strip().lower()

        # 坐标步骤（录制时无控件信息）不是定位目标：「170,343」这类值不是 xpath，
        # 走 dump 定位只会白等并误报"页面可能已偏移"（2026-12-14 用例 #60 第 1 步）。
        # 历史脏数据（坐标被建成 strategy='xpath' 的 Element）靠这层在运行时纠正。
        if strategy == 'coordinate' or re.match(r'^\s*\d+\s*,\s*\d+\s*$', str(locator_value)):
            if cx is not None and cy is not None:
                return int(cx), int(cy)

        has_locator = strategy in ('id', 'xpath') and bool(locator_value)

        if has_locator:
            self._last_locator_fallback = None
            t = timeout if timeout is not None else min(
                getattr(settings, 'AIRTEST_ELEMENT_TIMEOUT', 15), 6)
            try:
                return self._locate_by_dump(element, timeout=t, interval=interval)
            except ValueError as exc:
                if cx is None or cy is None:
                    raise  # 没有坐标兜底（导入的纯逻辑元素）：如实失败
                self._last_locator_fallback = (
                    '⚠ 页面可能已偏移：元素「%s」未在当前页面找到（%s），已回退到录制坐标 (%s, %s)'
                    % (locator_value, exc, cx, cy))
                print('[Airtest] ' + self._last_locator_fallback, flush=True)

        if cx is not None and cy is not None:
            return int(cx), int(cy)

        timeout = timeout if timeout is not None else getattr(
            settings, 'AIRTEST_ELEMENT_TIMEOUT', 15)
        return self._locate_by_dump(element, timeout=timeout, interval=interval)

    def _image_template_path(self, element):
        """图像模板元素 -> 模板图绝对路径；找不到返回 None。
        locator_value/value 可能是相对路径(airtest_templates/xxx.png)或纯文件名(tpl.png)。"""
        if not element:
            return None
        value = str(element.get('value') or element.get('locator_value') or '')
        if not value:
            return None
        from django.conf import settings
        media_root = str(getattr(settings, 'MEDIA_ROOT', ''))
        # 相对路径（airtest_templates/xxx.png）
        if 'airtest_templates' in value:
            p = os.path.join(media_root, value)
            return p if os.path.isfile(p) else None
        # 纯文件名：从 MEDIA_ROOT/airtest_templates 下递归找
        base = os.path.join(media_root, 'airtest_templates')
        if os.path.isdir(base):
            for root, _, files in os.walk(base):
                if value in files:
                    return os.path.join(root, value)
        return None

    def _is_image_element(self, element):
        """图像模板元素（touch(Template(...)) 导入）无 UI 控件可 dump 匹配。
        优先尝试 Airtest 图像识别；模板图缺失时跳过。"""
        if not element:
            return False
        # locator_strategy 可能是字符串（含大写 'ID'/'IMAGE'），统一 lower
        strategy = str(element.get('locator_strategy') or '').strip().lower()
        value = element.get('value') or ''
        if strategy == 'image':
            return True
        if ('.png' in str(value).lower() or (element.get('name') or '').startswith('图像')):
            if element.get('center_x') is None and element.get('center_y') is None:
                return True
        return False

    def _do_click(self, element):
        if self._is_image_element(element):
            # 方案C：Airtest 图像识别点击；找不到模板图或识别失败则跳过
            if self._image_click(element):
                return
            return
        # 统一走 _resolve_element_coords：带 id/xpath 的元素**先按元素在当前页面定位**
        # （页面偏移时点的是元素真实位置，且找不到会带出 ⚠ 警告）；
        # 纯坐标元素（无 locator）直接用录制坐标。
        # 避免 Poco(rid).click() 的语义问题（直接传字符串匹配的是 name 而非 resourceId）。
        cx, cy = self._resolve_element_coords(element)
        self._shell(f'input tap {int(cx)} {int(cy)}')

    def _image_click(self, element):
        """Airtest 图像识别：截屏 + 模板匹配，点击命中位置。返回是否执行了点击。"""
        tpl_path = self._image_template_path(element)
        if not tpl_path or not os.path.isfile(tpl_path):
            return False
        try:
            from airtest.core.api import Template
            import cv2
            screen = self.device.snapshot()  # numpy 数组
            pos = Template(tpl_path).match_in(screen)
            if pos:
                self._shell(f'input tap {int(pos[0])} {int(pos[1])}')
                return True
            # 兼容旧 Airtest：match_in 返回 (x, y, w, h)
            if len(pos) >= 2:
                cx = int(pos[0] + pos[2] / 2) if len(pos) >= 4 else int(pos[0])
                cy = int(pos[1] + pos[3] / 2) if len(pos) >= 4 else int(pos[1])
                self._shell(f'input tap {int(cx)} {int(cy)}')
                return True
        except Exception:
            return False
        return False

    def _do_double_tap(self, element):
        if self._is_image_element(element):
            self._image_click(element)
            return
        cx, cy = self._resolve_element_coords(element)
        self._shell(f'input tap {int(cx)} {int(cy)}')
        time.sleep(0.08)
        self._shell(f'input tap {int(cx)} {int(cy)}')

    def _do_long_press(self, element):
        if self._is_image_element(element):
            self._image_click(element)
            return
        cx, cy = self._resolve_element_coords(element)
        self._shell(f'input swipe {int(cx)} {int(cy)} {int(cx)} {int(cy)} 800')

    def _do_input(self, element, text):
        cx, cy = self._resolve_element_coords(element)
        self._shell(f'input tap {int(cx)} {int(cy)}')
        time.sleep(0.3)
        self.device.text(text, enter=False)

    def _do_clear(self, element):
        cx, cy = self._resolve_element_coords(element)
        self._shell(f'input tap {int(cx)} {int(cy)}')
        time.sleep(0.2)
        # 全选后删除，比连续按 DEL 更稳
        self._shell('input keyevent 29 112')  # KEYCODE_A, KEYCODE_FORWARD_DEL
        for _ in range(30):
            self._shell('input keyevent 112')

    def _swipe_points(self, element, direction, ratio):
        # 优先把 direction(即 record_action 传入的 input_value) 解析为坐标 "x1,y1,x2,y2"。
        # 录制时前端两点滑动传的就是 "sx,sy,ex,ey"，必须按坐标滑动而非忽略。
        if direction:
            parts = str(direction).split(',')
            if len(parts) == 4:
                try:
                    return (int(parts[0]), int(parts[1])), (int(parts[2]), int(parts[3]))
                except ValueError:
                    pass
        w, h = self.display_size
        cx = element.get('center_x') or (w // 2)
        cy = element.get('center_y') or (h // 2)
        offset = int(min(w, h) * ratio)
        direction = (direction or 'up').lower()
        start = (cx, cy)
        if direction == 'up':
            end = (cx, cy - offset)
        elif direction == 'down':
            end = (cx, cy + offset)
        elif direction == 'left':
            end = (cx - offset, cy)
        elif direction == 'right':
            end = (cx + offset, cy)
        else:
            end = (cx, cy - offset)
        return start, end

    def _do_swipe(self, element, direction):
        pts = self._swipe_points(element, direction, 0.3)
        self._swipe_anchor_guard(element, pts)
        self._shell(f'input swipe {int(pts[0][0])} {int(pts[0][1])} {int(pts[1][0])} {int(pts[1][1])} 400')

    def _do_scroll(self, element, direction):
        pts = self._swipe_points(element, direction, 0.6)
        self._swipe_anchor_guard(element, pts)
        self._shell(f'input swipe {int(pts[0][0])} {int(pts[0][1])} {int(pts[1][0])} {int(pts[1][1])} 400')

    SWIPE_ANCHOR_TOLERANCE = 100  # px；录制起点与元素现位置超过该距离视为页面偏移

    def _swipe_anchor_guard(self, element, pts):
        """滑动/滚动前的元素锚点校验（2026-12-14 用例 #60 步骤 17 教训）。

        _do_swipe/_do_scroll 原本完全不经过元素定位——录制坐标串直接滑。
        弹窗类布局一旦与录制时不同（步骤 16 打开「日历模式切换」后弹窗内
        「佛历」位置变化），起点 (970,1925) 落在「轻触返回」热区，弹窗被
        静默关闭，后续步骤全部在错误页面上"成功"。
        与点击链路语义对齐：带 id/xpath 定位的滑动先确认元素还在；
        找不到或位置偏差过大时通过 _last_locator_fallback 警告现形，
        **不盲改手势坐标**（锚点自动改写对列表容器类元素是错的）。
        """
        if not element or not pts:
            return
        (x1, y1), _end = pts
        locator_value = str(element.get('value') or element.get('locator_value') or '')
        strategy = str(element.get('locator_strategy') or '').strip().lower()
        if strategy not in ('id', 'xpath') or not locator_value:
            return
        try:
            ex, ey = self._resolve_element_coords(element)
        except ValueError:
            # 可能被权限/更新/活动弹窗挡住：点掉弹窗后重试一次定位——
            # 弹窗导致的"找不到"不是页面偏移，不应触发警告
            ex = ey = None
            if self._handle_popups() is not None:
                try:
                    ex, ey = self._resolve_element_coords(element, timeout=3)
                except ValueError:
                    ex = ey = None
        if ex is None:
            cx, cy = element.get('center_x'), element.get('center_y')
            if cx is not None and cy is not None:
                self._last_locator_fallback = (
                    '⚠ 页面可能已偏移：元素「%s」未在当前页面找到，已按录制坐标滑动 (%s, %s)'
                    % (locator_value, x1, y1))
                print('[Airtest] ' + self._last_locator_fallback, flush=True)
            return
        deviation = ((ex - x1) ** 2 + (ey - y1) ** 2) ** 0.5
        if deviation > self.SWIPE_ANCHOR_TOLERANCE:
            self._last_locator_fallback = (
                '⚠ 页面可能已偏移：元素「%s」现位于 (%s, %s)，与录制滑动起点 (%s, %s) 相差 %dpx'
                % (locator_value, ex, ey, x1, y1, int(deviation)))
            print('[Airtest] ' + self._last_locator_fallback, flush=True)

    # ==================== 自动捕获（镜像点击 + 焦点辅助） ====================
    #
    # 重要：无 root 的 Android 10+ 因 SELinux 限制，adb 无法读取 /dev/input/event*，
    # 无法"被动监听真机触摸"。这正是 Airtest IDE 录制也不是靠监听手机触摸，
    # 而是靠在 IDE 的**设备镜像窗口上用鼠标点击**来录制。
    #
    # 因此本平台采用与 Airtest IDE 完全一致的方案：
    #   主路径 —— 前端"手机镜像截图"上点击控件即自动记录一步（见 TestCaseManager.vue 的
    #            onScreenshotClick：点击坐标 → 反查 Poco 控件 → 自动 record_action）。
    #   辅助   —— 后台线程仅做"焦点/输入"辅助检测（捕获用户在真机输入框打字等
    #            镜像点击覆盖不到的场景），普通点击交由前端镜像点击负责，避免重复记录。

    def start_auto_capture(self, callback):
        """启动后台多信号轮询线程。callback(step_dict) 在检测到用户操作时调用。

        兼容无 root 的 Android 10+ 设备，无需读取 /dev/input/event*。
        """
        import threading, time as _time, hashlib, re
        print(f"[AUTO-CAP] ====== start_auto_capture 被调用 (poco={'OK' if self.poco else 'None'}) ======", flush=True)

        # ⚠️ 2026-12-14 回归修复：
        # 这里原来写的是「poco 为 None 就直接 return False」，等于把**不依赖 Poco** 的
        # getevent 触摸监听一并掐掉了 —— 而 `POCO_ENABLED` 默认就是 False（见 connect()），
        # 于是「在手机上操作即自动录制」100% 失效，前端只看到“已录 0 步”。
        # 只有 iOS 既没有 adb getevent、又没有 Poco 焦点轮询时才真的无从捕获。
        if self.poco is None and self.platform == 'ios':
            print('[AUTO-CAP] 跳过：iOS 且 Poco 不可用，自动捕获不可用', flush=True)
            return False

        self._auto_stop = False
        self._getevent_active = False
        self._getevent_proc = None
        self._getevent_thread = None
        COOLDOWN = 2.0        # 同一操作最小间隔(秒)
        POLL_INTERVAL = 0.8   # 轮询间隔(秒)

        # ===================== 信号采集器 =====================

        def _get_focused_node():
            """返回当前 focusable && focused 的叶子节点，或 None"""
            try:
                root = self.poco()
                stack = list(root.children())
                while stack:
                    node = stack.pop(0)
                    try:
                        a = node.attr or {}
                    except Exception:
                        continue
                    try:
                        ch = node.children()
                        if ch:
                            stack.extend(ch)
                    except Exception:
                        pass
                    if not a.get('focusable'):
                        continue
                    if a.get('focused'):
                        pos = None
                        try:
                            p = a.get('pos')
                            if p and len(p) == 2:
                                w2, h2 = self.display_size
                                pos = (int(p[0] * w2), int(p[1] * h2))
                        except Exception:
                            pass
                        return {
                            'text': str(a.get('text') or ''),
                            'name': str(a.get('name') or a.get('text') or a.get('type', '?')),
                            'type': str(a.get('type') or ''),
                            'pos': pos,
                        }
            except Exception:
                pass
            return None

        def _get_current_activity():
            """获取当前前台 Activity 名，或 None"""
            try:
                out = self._shell('dumpsys activity activities | grep mResumedActivity')
                if out:
                    m = re.search(r'(\S+/\S+)\s', out.strip())
                    if m:
                        return m.group(1)
            except Exception:
                pass
            return None

        def _build_ui_fingerprint():
            """构建当前 UI 树的轻量指纹：可见控件的 (resourceId前缀, text前20字, 可见区域) 集合 hash"""
            try:
                # 走带超时的封装：`poco.dump()` 原生 RPC 无超时（服务端不回包就永久阻塞）
                dump = self._poco_dump_with_timeout()
                if not dump:
                    return None
                root = dump.get('root', dump) if isinstance(dump, dict) else dump
                parts = []
                _collect_fp_parts(root, parts, depth=0)
                raw = '|'.join(parts)
                if raw:
                    return hashlib.md5(raw.encode('utf-8', errors='ignore')).hexdigest()[:16]
            except Exception:
                pass
            return None

        def _get_all_texts():
            """收集所有有 text 的控件的 text 拼接，用于检测全局文本变化"""
            try:
                dump = self._poco_dump_with_timeout()
                if not dump:
                    return ''
                root = dump.get('root', dump) if isinstance(dump, dict) else dump
                texts = []
                _collect_texts(root, texts)
                return '||'.join(texts)
            except Exception:
                return ''

        def _collect_fp_parts(node, parts, depth=0):
            if not isinstance(node, dict):
                return
            p = node.get('payload') or {}
            if p.get('visible') and depth < 20:
                rid = (p.get('resourceId') or '')[:40]
                txt = str(p.get('text') or '')[:20]
                bnd = p.get('bounds') or ()
                parts.append(f'{rid}:{txt}:{bnd}')
            for c in (node.get('children') or []):
                _collect_fp_parts(c, parts, depth + 1)

        def _collect_texts(node, texts):
            if not isinstance(node, dict):
                return
            p = node.get('payload') or ''
            if isinstance(p, dict):
                t = (p.get('text') or '').strip()
                if t and p.get('visible'):
                    texts.append(t)
            for c in (node.get('children') or []):
                _collect_texts(c, texts)

        # ===================== 步骤发射器 =====================

        def _emit(action_type, description, el_info=None, input_value=''):
            """构造并发射步骤字典"""
            el = el_info or {
                'locator_strategy': 'coordinate',
                'value': '0,0',
                'name': '',
                'center_x': None,
                'center_y': None,
            }
            step = {
                'step_number': 1,
                'action_type': action_type,
                'element': el,
                'input_value': input_value,
                'wait_time': 0,
                'assert_type': '',
                'assert_value': '',
                'description': f'自动捕获: {description}',
                'center_x': el.get('center_x'),
                'center_y': el.get('center_y'),
            }
            try:
                callback(step)
            except Exception:
                pass

        # ===================== 状态机 & 主循环 =====================

        state = {
            'focus_name': '', 'focus_text': '', 'last_emit': 0.0,
        }

        def _loop():
            while not self._auto_stop:
                _time.sleep(POLL_INTERVAL)
                if self._auto_stop:
                    break

                try:
                    now = _time.time()
                    cooled = now - state['last_emit'] > COOLDOWN
                    if not cooled:
                        continue

                    # ---- 采集焦点信号（仅用于捕获输入框等可聚焦控件的操作）----
                    # 注意：普通点击(按钮/列表项)由前端"镜像点击即录制"覆盖，
                    # 后台线程不做被动触摸监听（无 root Android 10+ 不可行）。
                    cur_focus = _get_focused_node()
                    emitted = False

                    # ====== 信号A: 焦点切换 → 点击到可聚焦控件（如输入框获焦）======
                    # 注：若真机被动监听(getevent)已启用，点击由 getevent 记录，
                    # 此处仅同步焦点状态供信号B(输入)判断，避免重复记录 click。
                    focus_name = cur_focus['name'] if cur_focus else ''
                    focus_changed = bool(focus_name and focus_name != state.get('focus_name', ''))
                    if focus_changed and not self._getevent_active:
                        cx, cy = cur_focus['pos'] or (None, None)
                        desc = focus_name
                        if len(desc) > 42:
                            desc = desc[:40] + '..'
                        _emit('click', f'点击 [{desc}]', {
                            'locator_strategy': 'poco_text',
                            'value': focus_name,
                            'name': focus_name,
                            'center_x': cx,
                            'center_y': cy,
                        })
                        state['last_emit'] = now
                        emitted = True
                    if focus_changed:
                        state['focus_name'] = focus_name
                        state['focus_text'] = cur_focus['text'] if cur_focus else ''

                    # ====== 信号B: 焦点不变但文本增长 → 输入 ======
                    if cur_focus and focus_name == state.get('focus_name', '') \
                            and not emitted:
                        cur_txt = cur_focus['text']
                        prev_txt = state.get('focus_text', '')
                        if cur_txt and cur_txt != prev_txt \
                                and len(cur_txt) > len(prev_txt):
                            new_part = cur_txt[len(prev_txt):]
                            cx, cy = cur_focus['pos'] or (None, None)
                            _emit('input', f'输入 [{focus_name}] → "{new_part}"', {
                                'locator_strategy': 'poco_text',
                                'value': focus_name,
                                'name': focus_name,
                                'center_x': cx,
                                'center_y': cy,
                            }, input_value=new_part)
                            state['focus_text'] = cur_txt
                            state['last_emit'] = now
                            emitted = True

                    # ---- 更新状态快照 ----
                    if cur_focus:
                        state['focus_text'] = cur_focus['text']

                except Exception as e:
                    try:
                        self._auto_error = str(e)
                    except Exception:
                        pass
                    _time.sleep(1.0)

        # ===================== 真机被动触摸监听（adb getevent，仅 Android）=====================
        # 无 root Android 10+ 多数设备仍可用 `adb shell getevent` 读取触摸屏事件
        # （本机已验证小米 houji 可读 /dev/input/event7），实现"真机点击→自动记录"。
        # iOS 无 adb，不走 getevent，自动捕获依赖前端镜像点击 + Poco 焦点轮询。
        print("[AUTO-CAP] start_auto_capture: 准备启动 _getevent_loop 线程...", flush=True)
        getevent_started = False
        if self.platform != 'ios':
            # 触摸节点探测放在主线程（一次 getevent -p，通常 <1s）：
            # 探测失败就不要谎报"自动捕获已启用"，前端据此显示降级文案。
            node, max_x, max_y = self._detect_touch_node()
            if node:
                try:
                    gt = threading.Thread(
                        target=self._getevent_loop,
                        args=(callback, node, max_x, max_y),
                        daemon=True,
                    )
                    gt.start()
                    self._getevent_thread = gt
                    getevent_started = True
                    print(f"[AUTO-CAP] 触摸监听线程已启动: node={node}, max={max_x}x{max_y}",
                          flush=True)
                except Exception as e:
                    print(f"[AUTO-CAP] start_auto_capture: 启动 _getevent_loop 失败: {e}",
                          flush=True)
            else:
                print('[AUTO-CAP] 未探测到触摸屏节点（getevent -p 输出里没有 '
                      'INPUT_PROP_DIRECT + 0035/0036），自动捕获不可用', flush=True)
        else:
            print("[AUTO-CAP] iOS 设备跳过 getevent（无 adb），自动捕获仅依赖镜像点击+焦点轮询", flush=True)

        # 焦点/输入轮询只在 Poco 可用时才有意义（Poco 关闭时 dump 只能靠 uiautomator，
        # 每 0.8s 一次空转 + 抛异常；触摸手势由 getevent 线程负责）
        if self.poco is not None:
            t = threading.Thread(target=_loop, daemon=True)
            t.start()
            self._auto_thread = t
        else:
            print('[AUTO-CAP] Poco 不可用，跳过焦点轮询线程（getevent 触摸监听仍然生效）',
                  flush=True)
        return True if (getevent_started or self.poco is not None) else False

    def stop_auto_capture(self):
        """停止轮询监听与真机触摸监听"""
        self._auto_stop = True
        try:
            if getattr(self, '_getevent_proc', None) is not None:
                self._getevent_proc.terminate()
        except Exception:
            pass
        self._getevent_active = False
        self._getevent_thread = None
        self._auto_thread = None

    # ==================== 真机被动触摸监听（adb getevent）====================

    def _detect_touch_node(self):
        """通过 `adb shell getevent -p` 找出触摸屏节点与坐标轴最大值。

        返回 (node_path, max_x, max_y)；找不到返回 (None, 0, 0)。
        """
        import subprocess, re
        print("[AUTO-CAP] _detect_touch_node: 开始执行 getevent -p...", flush=True)
        try:
            out = subprocess.run(
                ['adb', '-H', self.adb_host, '-P', str(self.adb_port), '-s', self.serial,
                 'shell', 'getevent', '-p'],
                capture_output=True, text=True, timeout=10,
            ).stdout or ''
        except Exception:
            return None, 0, 0
        blocks = re.split(r'(?=add device )', out)
        for blk in blocks:
            # 触摸屏特征：含 ABS_MT 位置轴(0035=ABS_MT_POSITION_X 的 EV_ABS 代码) 且标记为 INPUT_PROP_DIRECT。
            # 注意 getevent -p 输出的是轴代码 0035/0036，而非符号名 ABS_MT_POSITION_X。
            if '0035' not in blk or 'INPUT_PROP_DIRECT' not in blk:
                continue
            m_node = re.search(r'add device \d+:\s*(\S+)', blk)
            mx = re.search(r'0035\s*:\s*value\s*\d+.*?max\s*(\d+)', blk)
            my = re.search(r'0036\s*:\s*value\s*\d+.*?max\s*(\d+)', blk)
            if m_node and mx and my:
                return m_node.group(1), int(mx.group(1)), int(my.group(1))
        return None, 0, 0

    def _parse_getevent_line(self, line):
        """解析 `getevent -lt` 一行，提取 ABS_MT 事件名/值/时间戳。

        仅关注 ABS_MT_TRACKING_ID / ABS_MT_POSITION_X / ABS_MT_POSITION_Y。
        TRACKING_ID 抬起时为 0xffffffff，转成有符号 -1 供 TouchEventParser 判定 UP。
        """
        import re
        m = re.match(r'\[\s*([\d.]+)\]\s+\S+:\s+\S+\s+(ABS_MT_\w+)\s+([0-9a-fA-F]+)', line)
        if not m:
            return None
        name = m.group(2)
        if name not in ('ABS_MT_TRACKING_ID', 'ABS_MT_POSITION_X', 'ABS_MT_POSITION_Y'):
            return None
        val = int(m.group(3), 16)
        if name == 'ABS_MT_TRACKING_ID' and val > 0x7fffffff:
            val -= 0x100000000
        return {'name': name, 'value': val, 'ts': float(m.group(1))}

    def _getevent_loop(self, callback, node=None, max_x=0, max_y=0):
        """后台线程：被动监听真机触摸，识别手势后回调记录步骤。

        node/max_x/max_y 由 `start_auto_capture` 预先探测后传入（探测失败时留空，
        这里再兜底探一次，保证被单独调用时也能工作）。

        实现：用 `adb shell cat <touch_node>` 以**二进制**方式直读 /dev/input/event* 节点。
        `cat` 走 read/write 系统调用、无 stdio 缓冲，事件逐字节即时送达，规避了
        `getevent -lt` 经 adb shell（非 PTY）时 stdout 全缓冲、触摸事件卡住不输出的问题。
        解析 Linux `struct input_event`（64-bit 小端：timeval 16B + type 2B + code 2B + value 4B）。
        """
        import subprocess, struct, sys, time as _t
        print("[AUTO-CAP] ====== _getevent_loop 开始 ======", flush=True)
        if not node:
            node, max_x, max_y = self._detect_touch_node()
        if not node:
            print("[AUTO-CAP] 未找到触摸屏节点，自动捕获不可用!", flush=True)
            return
        print(f"[AUTO-CAP] 触摸节点: {node}, max={max_x}x{max_y}", flush=True)
        sw, sh = self.display_size
        parser = TouchEventParser(sw, sh, max_x or 4095, max_y or 4095)

        # 64-bit ARM 小端 input_event 布局
        EVENT_FMT = '<qqHHl'          # tv_sec(8) tv_usec(8) type(2) code(2) value(4)
        EVENT_SIZE = struct.calcsize(EVENT_FMT)   # = 24
        # ABS 轴代码 → TouchEventParser 期望的事件名
        CODE_NAME = {
            57: 'ABS_MT_TRACKING_ID',   # 0x39
            53: 'ABS_MT_POSITION_X',     # 0x35
            54: 'ABS_MT_POSITION_Y',     # 0x36
        }
        try:
            proc = subprocess.Popen(
                ['adb', '-H', self.adb_host, '-P', str(self.adb_port), '-s', self.serial,
                 'shell', 'cat', node],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as e:
            print(f"[AUTO-CAP] 启动 cat {node} 失败: {e}", flush=True)
            return
        self._getevent_proc = proc
        self._getevent_active = True
        print(f"[AUTO-CAP] 触摸监听已启动(二进制): node={node}, max={max_x}x{max_y}, event_size={EVENT_SIZE}", flush=True)
        buf = b''
        bytes_read = 0
        ev_count = 0
        try:
            while not self._auto_stop:
                try:
                    chunk = proc.stdout.read(4096)
                except Exception as e:
                    print(f"[AUTO-CAP] read exception: {e}", flush=True)
                    break
                if not chunk:
                    break  # EOF / 进程退出
                buf += chunk
                bytes_read += len(chunk)
                while len(buf) >= EVENT_SIZE:
                    tv_sec, tv_usec, etype, ecode, evalue = struct.unpack(EVENT_FMT, buf[:EVENT_SIZE])
                    buf = buf[EVENT_SIZE:]
                    if etype != 3:        # 仅处理 EV_ABS
                        continue
                    name = CODE_NAME.get(ecode)
                    if not name:
                        continue
                    ts = tv_sec + tv_usec / 1e6
                    ev_count += 1
                    g = parser.feed(name, evalue, ts)
                    if g:
                        print(f"[AUTO-CAP] *** 手势检测: type={g['type']} pos=({g.get('x1')},{g.get('y1')}) dur={g.get('duration_ms')}ms ***", flush=True)
                        step = self._gesture_to_step(g)
                        if step:
                            print(f"[AUTO-CAP] *** 步骤生成: action={step.get('action_type')} desc={str(step.get('description',''))[:60]} ***", flush=True)
                            try:
                                callback(step)
                                print(f"[AUTO-CAP] *** callback 成功 ***", flush=True)
                            except Exception as cb_err:
                                print(f"[AUTO-CAP] callback 异常: {cb_err}", flush=True)
                        else:
                            print(f"[AUTO-CAP] _gesture_to_step 返回 None (手势被丢弃)", flush=True)
            if ev_count > 0:
                print(f"[AUTO-CAP] 解析循环结束: 共解析 {ev_count} 个 EV_ABS MT 事件, {bytes_read} 字节", flush=True)
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            self._getevent_active = False
            print(f"[AUTO-CAP] 触摸监听已停止 (共读取 {bytes_read} 字节)", flush=True)

    def _gesture_to_step(self, g):
        """手势 dict → record_action 同构的 step dict"""
        gtype = g['type']
        x1, y1 = int(g['x1']), int(g['y1'])
        el = self._find_element_at(x1, y1)
        # 手势点命中的控件名：让录制出来的步骤是「点击 [万年历]」而不是「点击 (102,232)」
        el_name = ''
        if el:
            el_name = (el.get('chinese_name') or el.get('name') or el.get('text') or '').strip()

        if gtype == 'tap':
            action_type = 'click'
            desc = f'点击 [{el_name}]' if el_name else f'自动捕获: 点击 ({x1},{y1})'
        elif gtype == 'long_press':
            action_type = 'long_press'
            desc = f'长按 [{el_name}]' if el_name else f'自动捕获: 长按 ({x1},{y1})'
        elif gtype == 'swipe':
            action_type = 'swipe'
            x2, y2 = int(g['x2']), int(g['y2'])
            desc = (f'滑动 [{el_name}] ({x1},{y1})->({x2},{y2})' if el_name
                    else f'自动捕获: 滑动 ({x1},{y1})->({x2},{y2})')
        else:
            return None

        if not desc:
            desc = f'自动捕获: {gtype} ({x1},{y1})'

        element = el or {'center_x': x1, 'center_y': y1,
                         'locator_strategy': 'coordinate',
                         'value': f'{x1},{y1}',
                         'name': f'坐标({x1},{y1})'}

        # 手势本身已经改变界面（点击跳转/弹窗、滑动滚动）：旧控件树里的坐标全部失效。
        # 必须作废缓存，保证**下一个手势**重新 dump 到当前页面 ——
        # 否则下一步反查会沿用旧树：运气好退化坐标，运气差命中旧位置上的错误控件。
        self._dump_cache = (0.0, None)

        return {
            'step_number': 1,
            'action_type': action_type,
            'element': element,
            'input_value': '',
            'wait_time': 0,
            'assert_type': '',
            'assert_value': '',
            'description': desc,
            'center_x': x1,
            'center_y': y1,
        }

    def _match_element_at(self, elements, px, py):
        """在控件列表里找**包含** (px,py) 且面积最小的控件（= 最内层可点控件）。"""
        best = None
        best_area = float('inf')
        import re
        for el in elements or []:
            ex, ey = el.get('center_x'), el.get('center_y')
            if ex is None or ey is None:
                continue
            b = el.get('bounds', '')
            if not b:
                continue
            m = re.match(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', b)
            if not m:
                continue
            x1i, y1i, x2i, y2i = [int(m.group(i)) for i in range(1, 5)]
            if not (x1i <= px <= x2i and y1i <= py <= y2i):
                continue
            area = (x2i - x1i) * (y2i - y1i)
            if area < best_area:
                best_area = area
                _label = el.get('chinese_name') or el.get('text') or ''
                best = {
                    'locator_strategy': el.get('strategy'),
                    'value': el.get('value'),
                    'name': _label,
                    # 描述/元素名用得上，避免步骤只显示"坐标(x,y)"
                    'chinese_name': _label,
                    'text': el.get('text') or '',
                    'class_name': el.get('class_name') or '',
                    # 控件中心：执行点比手势点更稳（长按/点击整个控件）
                    'center_x': ex,
                    'center_y': ey,
                }
        return best

    def _find_element_at(self, px, py):
        """在像素坐标处反查最匹配的控件（Poco 或 uiautomator dump 均可）。

        ⚠️ 这里**不能**再写 `if self.poco is None: return None`：
        `POCO_ENABLED` 默认是 False（见 connect()），而 `dump_page_elements`
        在 Poco 关闭时会走 uiautomator dump 兜底 —— 早退等于把兜底能力全废掉，
        导致"真机手动操作录制出来的步骤只能是坐标"（2026-12-14）。
        """
        try:
            # ① 先吃近 1.5 秒的控件树：同页连点不必反复 dump（真机一次 1~3s）
            _ts, _cached = self._dump_cache
            if _cached and time.time() - _ts < 1.5:
                hit = self._match_element_at(_cached, px, py)
                if hit:
                    return hit
            # ② 缓存没命中 ⇒ 控件树可能是上一页的（刚滑动/跳转），或控件刚渲染出来。
            #    必须强制真 dump 一次再判，否则会白白退化成"坐标(x,y)"。
            #    2026-12-14 实例：滑动 [month_container] 后紧接点右上角「完成」，
            #    因为沿用了滑动前的旧树而只录到坐标。
            return self._match_element_at(
                self.dump_page_elements(force=True), px, py)
        except Exception:
            return None


def build_airtest_script(steps, app_package='', serial='', adb_host='host.docker.internal',
                         adb_port=5037, platform='android', wda_url='http://127.0.0.1:8100',
                         display_size=None):
    """把录制步骤生成为可直接 `airtest run` 的 Python 脚本

    坐标为设备像素（与录制时一致），resource-id 用 poco 定位，文本元素用坐标 touch。
    支持 Android（adb）与 iOS（WDA）两种连接方式。
    """
    platform = (platform or 'android').lower()
    w, h = display_size or (1080, 2400)
    if platform == 'ios':
        wda = (wda_url or '').strip()
        if wda.startswith('iOS://'):
            uri = wda
        elif wda.startswith('http'):
            uri = f"iOS:///{wda}"
        else:
            uri = f"iOS:///{wda}"
    else:
        uri = f"Android://{adb_host}:{adb_port}/{serial}" if serial else f"Android://{adb_host}:{adb_port}/"

    L = []
    L.append("# -*- encoding=utf-8 -*-")
    L.append("from airtest.core.api import *")
    if platform == 'ios':
        L.append("from poco.drivers.ios import iosPoco")
    else:
        L.append("from poco.drivers.android.uiautomation import AndroidUiautomationPoco")
    L.append("")
    L.append("auto_setup(__file__)")
    L.append(f'dev = connect_device("{uri}")')
    if platform == 'ios':
        L.append("poco = iosPoco()")
    else:
        L.append("poco = AndroidUiautomationPoco(dev, use_airtest_input=True, screenshot_each_action=False)")
    L.append("")
    if app_package:
        L.append(f'dev.start_app("{app_package}")')
        L.append("sleep(1.5)")
        L.append("")

    def esc(s):
        return str(s).replace('\\', '\\\\').replace('"', '\\"')

    def rid_of(el):
        if not el:
            return None
        return el.get('value') if el.get('locator_strategy') == 'id' else None

    for st in steps:
        at = (st.get('action_type') or '').lower()
        el = st.get('element') or {}
        iv = st.get('input_value', '') or ''
        rid = rid_of(el)
        cx, cy = el.get('center_x'), el.get('center_y')
        desc = st.get('description', '') or at

        if at == 'launch_app':
            continue
        elif at in ('click', 'tap'):
            if rid:
                L.append(f'poco("{esc(rid)}").click()  # {desc}')
            elif cx is not None and cy is not None:
                L.append(f'touch(({cx}, {cy}))  # {desc}')
        elif at == 'double_tap':
            if rid:
                L.append(f'poco("{esc(rid)}").double_click()  # {desc}')
            elif cx is not None and cy is not None:
                L.append(f'touch(({cx}, {cy})); touch(({cx}, {cy}))  # {desc}')
        elif at == 'long_press':
            if rid:
                L.append(f'poco("{esc(rid)}").long_click()  # {desc}')
            elif cx is not None and cy is not None:
                L.append(f'dev.long_click(({cx}, {cy}), duration=1.0)  # {desc}')
        elif at in ('fill', 'input'):
            if rid:
                L.append(f'poco("{esc(rid)}").set_text("{esc(iv)}")  # {desc}')
            elif cx is not None and cy is not None:
                L.append(f'touch(({cx}, {cy}))  # {desc}')
                L.append(f'text("{esc(iv)}", enter=False)')
        elif at == 'clear':
            if rid:
                L.append(f'poco("{esc(rid)}").set_text("")  # {desc}')
            else:
                L.append(f'# {desc}（请手动清空输入框）')
        elif at == 'swipe':
            start, end = _script_swipe(el, iv, w, h, 0.3)
            L.append(f'swipe({start}, {end})  # {desc}')
        elif at == 'scroll':
            start, end = _script_swipe(el, iv, w, h, 0.6)
            L.append(f'swipe({start}, {end})  # {desc}')
        elif at == 'wait':
            L.append(f'sleep({int((st.get("wait_time") or 1000) / 1000)}  # {desc})')
        elif at == 'screenshot':
            L.append(f'snapshot(msg="{esc(desc)}")')
        elif at == 'back':
            L.append('keyevent("BACK")')
        elif at == 'home':
            L.append('keyevent("HOME")')
        elif at in ('assert', 'getText'):
            if rid:
                L.append(f'# {at}: poco("{esc(rid)}").exists()  # {desc}')
            else:
                L.append(f'# {at}: {desc}')
        else:
            L.append(f'# 未处理操作: {at} ({desc})')

    return "\n".join(L)


def _script_swipe(el, input_value, w, h, ratio):
    if input_value:
        parts = str(input_value).split(',')
        if len(parts) == 4:
            try:
                return (int(parts[0]), int(parts[1])), (int(parts[2]), int(parts[3]))
            except ValueError:
                pass
    cx = el.get('center_x') or (w // 2)
    cy = el.get('center_y') or (h // 2)
    offset = int(min(w, h) * ratio)
    direction = (input_value or 'up').lower()
    start = (cx, cy)
    if direction == 'up':
        end = (cx, cy - offset)
    elif direction == 'down':
        end = (cx, cy + offset)
    elif direction == 'left':
        end = (cx - offset, cy)
    elif direction == 'right':
        end = (cx + offset, cy)
    else:
        end = (cx, cy - offset)
    return start, end


# ==================== 自动捕获（adb getevent 触摸监听） ====================


class TouchEventParser:
    """解析 adb getevent -tl 输出，识别 tap / swipe / long_press 手势"""

    ABS_MT_TRACKING_ID = 'ABS_MT_TRACKING_ID'
    ABS_MT_POSITION_X = 'ABS_MT_POSITION_X'
    ABS_MT_POSITION_Y = 'ABS_MT_POSITION_Y'

    def __init__(self, screen_w, screen_h, max_x=4095, max_y=4095):
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.max_x = max_x
        self.max_y = max_y
        self.reset()

    def reset(self):
        self.touching = False
        self.start_x = self.start_y = None
        self.last_x = self.last_y = None
        self.down_time = None
        self.positions = []

    def _scale_x(self, raw):
        return int(raw * self.screen_w / self.max_x)

    def _scale_y(self, raw):
        return int(raw * self.screen_h / self.max_y)

    def feed(self, event_name, value, ts=None):
        """喂入一行 getevent -tl 解析结果。返回手势 dict 或 None。"""
        now = ts or time.monotonic()
        gesture = None

        if event_name == self.ABS_MT_TRACKING_ID:
            if value >= 0:
                self.touching = True
                self.down_time = now
                self.positions = []
            else:
                if self.touching and self.start_x is not None:
                    dur = int((now - (self.down_time or now)) * 1000)
                    dx = abs((self.last_x or 0) - (self.start_x or 0))
                    dy = abs((self.last_y or 0) - (self.start_y or 0))
                    dist = (dx ** 2 + dy ** 2) ** 0.5

                    if dist < 30 and dur < 300:
                        gtype = 'tap'
                    elif dur >= 500 and dist < 30:
                        gtype = 'long_press'
                    else:
                        gtype = 'swipe'

                    gesture = {
                        'type': gtype,
                        'x1': self.start_x,
                        'y1': self.start_y,
                        'x2': self.last_x or self.start_x,
                        'y2': self.last_y or self.start_y,
                        'duration_ms': dur,
                    }
                self.reset()
                return gesture

        elif not self.touching:
            return None
        elif event_name == self.ABS_MT_POSITION_X:
            x = self._scale_x(value)
            if self.start_x is None:
                self.start_x = x
            self.last_x = x
            if self.down_time is not None:
                self.positions.append((now, x, self.last_y or 0))
        elif event_name == self.ABS_MT_POSITION_Y:
            y = self._scale_y(value)
            if self.start_y is None:
                self.start_y = y
            self.last_y = y
            if self.down_time is not None:
                self.positions.append((now, self.last_x or 0, y))

        return gesture
