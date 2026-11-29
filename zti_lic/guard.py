# -*- coding: utf-8 -*-
"""授权门禁：入口调用的就是这里的两个函数。

    check(product)    只查询，不弹窗、不退出 —— 业务代码和测试用
    require(product)  门禁 —— 三个入口 main() 开头各加一行

设计约束（对应 README 与 01 文档的红线）
---------------------------------------
1. 跳过开关由 require 自己判断，入口不用各写一遍；
2. 不依赖 tkinter（ai_api 是 headless 的），UI 由 ui 模块按需降级；
3. 任何异常都不能把堆栈甩给用户，失败一律给中文人话；
4. 只读不改用户数据 —— 授权失败绝不删除 out/ 和项目 JSON。

1.3：没有试用期
---------------
只有一份有效的购买授权才能使用。没有授权 → 激活界面，不提供"先试用 7 天"：

    · 试用会释放完整手写字体，等于给破解者一个合法入口；
    · 试用记录纯本地，删掉就能重置，挡不住想白用的人；
    · 与其做一个会被绕过的试用，不如把资源花在密钥绑定上。

字体解锁失败（没授权、环境被调试、代码被改）不会阻断启动：渲染器回退到
开源字体，程序照常打开。这是"静默降级"策略，见 fonts.py 的三道闸门。
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import time as _time

from . import license as lic, machine, store
from ._pubkey import PUBLIC_KEY
from .errors import LicenseError, Reason, message_for

__all__ = [
    "Status",
    "check",
    "require",
    "is_bypassed",
    "EXIT_CODE",
    "BYPASS_FLAGS",
]

# 授权失败时的进程退出码（与正常错误 1 区分，便于批处理判断）
EXIT_CODE = 3

# 默认放行的自检开关。
#
# --smoke 只构建一次窗口就退出，不产出任何东西，放行是安全的。
#
# 不放行（需 ZTI_QA=1）的是 --selftest / --ai-smoke：这两个会真的加载 PDF、
# 生成手写作答、跑 AI 作答，等于"免授权出成品"。它们不在任何硬性要求里，
# 所以默认关掉。
#
# --self-test 虽然也属于自检，但它是 README 硬性要求 #2 明确要求"不能被授权挡住"
# 的条目（M6 的 28 项回归靠它），所以在 ai_api 的入口上单独放行，
# 见下面 ai_api 的接入说明。这个取舍记录在 设计.md 的"已知取舍"一节。
BYPASS_FLAGS = ("--smoke",)
QA_ENV = "ZTI_QA"
QA_FLAGS = ("--selftest", "--ai-smoke")


class Status:
    """一次授权检查的结果。

    故意不用 dataclass：`import dataclasses` 在冷启动下要 20ms 左右，
    而本包在三个 exe 的启动路径上，不值得为一个数据结构付这个钱。
    """

    __slots__ = ("product", "licensed", "machine_code", "payload", "reason",
                 "message", "license_error", "doc", "needs_seal")

    def __init__(self, product: str, licensed: bool = False,
                 machine_code: str = "", payload: dict | None = None,
                 reason: Reason = Reason.OK, message: str = "",
                 license_error: LicenseError | None = None,
                 doc: dict | None = None, needs_seal: bool = False):
        self.product = product
        self.licensed = licensed
        self.machine_code = machine_code
        self.payload = payload
        self.reason = reason
        self.message = message
        self.license_error = license_error
        self.doc = doc
        self.needs_seal = needs_seal

    @property
    def usable(self) -> bool:
        return bool(self.licensed)

    def describe(self) -> str:
        if self.licensed:
            serial = (self.payload or {}).get("serial") or ""
            expires = (self.payload or {}).get("expires_at")
            tail = "，有效期至 %s" % expires if expires else "，永久有效"
            if serial:
                return "已授权（%s）%s" % (serial, tail)
            return "已授权%s" % tail
        return self.message or message_for(self.reason)

    def __repr__(self) -> str:
        return "Status(%r, licensed=%r, reason=%r)" % (
            self.product, self.licensed,
            getattr(self.reason, "value", self.reason))


def _needs_seal(doc: dict | None) -> bool:
    """这份授权是否缺字体封套（1.2 旧授权升级后要走补发流程）。"""
    try:
        from . import _seal, fonts
        if not fonts.is_sealed_build():
            return False
        kid = fonts.blob_kid()
        if kid is None:
            return False
        seal = (doc or {}).get("seal")
        if not _seal.is_seal(seal):
            return True
        return seal.get("kid") != kid
    except Exception:
        return False


def check(product: str, app_version: str | None = None,
          today: _dt.date | None = None) -> Status:
    """查询某产品的授权状态。**不会弹窗、不会联网、也不会退出进程。**

    可能抛出的异常都在内部收敛掉了；返回值里 reason 说明具体状态。
    """
    status = Status(product=product)
    try:
        status.machine_code = machine.machine_code()
    except Exception as exc:                     # 指纹采集异常不该让程序起不来
        status.reason = Reason.INTERNAL
        status.message = "无法读取本机硬件信息：%s" % exc
        return status

    # 时钟回拨：判定用的"今天"不会早于见过的最晚日期
    effective = today
    try:
        from . import _clock
        effective = _clock.effective_today(today)
    except Exception:
        effective = today or _dt.date.today()

    try:
        doc = store.load_license()
        payload = lic.validate(doc, product=product,
                               machine_code=status.machine_code,
                               public_key=PUBLIC_KEY,
                               app_version=app_version,
                               today=effective)
        status.doc = doc
        status.payload = payload
        status.needs_seal = _needs_seal(doc)
        status.licensed = True
        status.reason = Reason.OK
        return status
    except LicenseError as exc:
        status.license_error = exc
        status.reason = exc.reason
        status.message = exc.message
    except Exception as exc:                     # 兜底：绝不让堆栈冒到界面
        status.reason = Reason.INTERNAL
        status.message = "授权校验出现内部错误：%s" % exc
        status.license_error = LicenseError(Reason.INTERNAL, status.message)

    # 没有授权文件时，用"未激活"而不是"内部错误"引导用户去激活
    if status.reason == Reason.OK:
        status.reason = Reason.NO_LICENSE
        status.message = message_for(Reason.NO_LICENSE)
    return status


def should_bypass(argv, bypass_flags) -> bool:
    """判断本次启动是否应当跳过授权。

    规则：
      - bypass_flags 里的开关（默认只有 --smoke）→ 放行；
      - QA_FLAGS 里的开关只有在环境变量 ZTI_QA=1 时才放行，
        否则照常要授权 —— 避免把"能免费出成品"的命令行开关变成后门。

    argv 为 None 时读真实的 sys.argv[1:]，因为入口都是
    `def main(argv=None)` + `sys.exit(main())` 这种写法。
    """
    if argv is None:
        argv = sys.argv[1:]
    args = list(argv)
    if any(flag in args for flag in (bypass_flags or ())):
        return True
    if any(flag in args for flag in QA_FLAGS):
        return os.environ.get(QA_ENV) == "1"
    return False


def _unseal_fonts(product: str, status: Status | None = None,
                  app_version: str | None = None) -> None:
    """解锁手写字体（授权通过之后才调用）。

    失败不阻断启动：字体缺失时渲染器会自动回退到开源字体，
    程序还能用（只是字迹不对），比直接崩掉好。原因写进调试日志供排查。
    """
    try:
        _trace("unseal enter")
        from . import _console, fonts
        _trace("unseal fonts imported sealed=%r" % fonts.is_sealed_build())
        try:
            _console.debug_log(
                "fonts: 入口 frozen=%r meipass=%r sealed=%r root=%r"
                % (getattr(sys, "frozen", False), getattr(sys, "_MEIPASS", None),
                   fonts.is_sealed_build(), fonts.fonts_root()))
        except Exception:
            pass
        if not fonts.is_sealed_build():
            return
        doc = status.doc if status is not None else None
        if doc is None and status is None:
            # --smoke 等跳过授权的场景：如果本机本来就有有效授权，顺手解锁
            try:
                probe = check(product, app_version=app_version)
                if probe.doc is not None:
                    doc = probe.doc
            except Exception:
                doc = None
        started = _time.perf_counter()
        fonts.ensure_unsealed(doc, product=product, app_version=app_version)
        _console.debug_log("fonts: 已解锁，耗时 %.1f ms"
                           % ((_time.perf_counter() - started) * 1000))
    except Exception as exc:
        try:
            from . import _console
            _console.debug_log("fonts: 解锁失败 %r" % (exc,))
        except Exception:
            pass


def _refresh_seal(product: str, status: Status,
                  app_version: str | None) -> Status:
    """旧授权缺封套时，联网补一份（不打扰用户）。"""
    if not status.needs_seal:
        return status
    from . import sealrefresh
    try:
        sealrefresh.refresh_seal(status.doc)
    except Exception as exc:
        try:
            from . import _console
            _console.debug_log("seal: 补发失败 %r" % (exc,))
        except Exception:
            pass
        return status
    refreshed = check(product, app_version=app_version)
    return refreshed if refreshed.licensed else status


def _trace(message: str) -> None:
    """可选启动追踪：设 ZTI_TRACE=1 时写 %TEMP%\\zti_trace.log。

    窗口程序没有控制台，排查"为什么没走到授权/字体流程"时只能靠落盘。
    默认关闭，不影响正常用户。
    """
    if os.environ.get("ZTI_TRACE") != "1":
        return
    try:
        path = os.path.join(os.environ.get("TEMP") or ".", "zti_trace.log")
        with open(path, "a", encoding="utf-8") as f:
            f.write("%d %s\n" % (os.getpid(), message))
    except Exception:
        pass


def require(product: str,
            *,
            ui: str = "auto",
            argv=None,
            bypass=BYPASS_FLAGS,
            app_version: str | None = None) -> Status:
    """授权门禁。通过则返回 Status；不通过则走激活流程，仍失败就结束进程。

    参数
    ----
    product      授权单元。1.3 起整个产品只有一个："ziti"
    ui           "auto" | "tk" | "console"；auto 有 tkinter 就用图形界面
    argv         入口收到的原始参数（要在 argparse 之前传入，才能看到 --smoke）
    bypass       跳过授权的开关清单，默认 ("--smoke",)
    """
    _trace("require enter product=%r argv=%r" % (product, argv))
    if should_bypass(argv, bypass):
        # 自检/诊断也要能跑真实字体路径，否则打包自检等于没测
        _trace("require bypassed")
        _unseal_fonts(product, None, app_version)
        return Status(product=product, licensed=False,
                      reason=Reason.OK, message="自检模式，已跳过授权")

    # 启动时记一笔：数据目录在哪、能不能写。窗口程序没有控制台，
    # 出问题时这就是唯一的现场。
    try:
        from . import _console, paths
        base = paths.appdata_dir()
        probe = os.path.join(base, ".write_probe")
        with open(probe, "w", encoding="ascii") as f:
            f.write("x")
        os.unlink(probe)
        _console.debug_log("require: 数据目录可写 %s" % base)
    except Exception as exc:
        try:
            from . import _console, paths
            _console.debug_log("require: 数据目录不可写 %r -> %s"
                               % (paths.appdata_dir(), exc))
        except Exception:
            pass

    status = check(product, app_version=app_version)
    status = _refresh_seal(product, status, app_version)

    if status.licensed:
        _unseal_fonts(product, status, app_version)
        return status

    # 走到这里：没有授权，必须激活
    try:
        from . import ui as ui_mod
        activated = ui_mod.run_activation(status, mode=ui, app_version=app_version)
    except SystemExit:
        raise
    except Exception as exc:                     # 界面本身崩了也要给个说法
        _print_fallback(status, "激活界面无法启动：%s" % exc)
        raise SystemExit(EXIT_CODE)

    if activated:
        refreshed = check(product, app_version=app_version)
        refreshed = _refresh_seal(product, refreshed, app_version)
        if refreshed.licensed:
            _unseal_fonts(product, refreshed, app_version)
            return refreshed

    raise SystemExit(EXIT_CODE)


def _print_fallback(status: Status, extra: str = "") -> None:
    """没有可用界面时的最后一道人话输出。"""
    from . import _console
    _console.ensure_utf8_console()
    lines = [
        "",
        "=" * 56,
        "  %s 尚未激活" % lic.product_display_name(status.product),
        "=" * 56,
        "  本机机器码：%s" % (status.machine_code or "（读取失败）"),
        "",
    ]
    if status.reason == Reason.WRONG_MACHINE:
        lines.append("  这份授权绑定的是另一台电脑。")
        lines.append("  请把上面的机器码发给作者，换取本机的授权。")
    elif status.message:
        lines.append("  %s" % status.message)
    if extra:
        lines.append("  %s" % extra)
    lines.extend([
        "",
        "  激活方式：运行程序后输入卡密，或导入授权文件。",
        "=" * 56,
        "",
    ])
    _console.eprint("\n".join(lines))
