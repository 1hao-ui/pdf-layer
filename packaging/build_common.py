# -*- coding: utf-8 -*-
"""packaging/build_common.py —— 两个 spec 共用的构建常量。

`ZTi.spec`（正式包）与 `ZTi-smoke.spec`（打包自检包）都从这里取路径约定、
隐藏导入与瘦身规则，避免「验证的配置」和「发布的配置」各写一套而漂移。
"""
import os
import sys

# spec 在 <项目>/源码/pdf-layer/packaging/：上一级是仓库根，再上一级是项目根。
# 用本文件位置推导（而不是 spec 里的 SPECPATH——被 import 的模块看不到那个全局量），
# 一律不写死绝对路径：项目一挪就失效。
_PKG = os.path.dirname(os.path.abspath(__file__))
APP = os.path.normpath(os.path.join(_PKG, os.pardir))
ROOT = os.path.normpath(os.path.join(APP, os.pardir, os.pardir))
FONTS = os.path.join(ROOT, "字体输出")
ICON_PATH = os.path.normpath(os.path.join(APP, "assets", "icon", "app.ico"))

# 动态导入（延迟 import / 字符串 import）必须显式列出，否则 PyInstaller 静态分析抓不到。
HIDDEN = [
    'mthw',
    'mthw.math_renderer',
    'mthw.handwriting',
    'mthw.config',
    'mthw.latex_parser',
    'inkproc',
    'fontlib',
    'fontlib.registry',
    'fontlib.charsets',
    'fontlib.template',
    'fontlib.intake',
    'fontlib.autotune',
    'fontlib.builder',
    'fontlib.preview',
    'fontlib.importer',
    # 1.3 加固模块（由 激活系统/tools/install_to_host.py 维护）
    'zti_lic',
    'zti_lic._ed25519',
    'zti_lic._pubkey',
    'zti_lic._b32',
    'zti_lic._console',
    'zti_lic._endpoint',
    'zti_lic.license',
    'zti_lic.payload',
    'zti_lic.machine',
    'zti_lic.store',
    'zti_lic.net',
    'zti_lic.activation',
    'zti_lic.guard',
    'zti_lic.ui',
    'zti_lic.fonts',
    'zti_lic._fontkey',
    'zti_lic._crypto',
    'zti_lic._seal',
    'zti_lic._attest',
    'zti_lic._integrity',
    'zti_lic._manifest',
    'zti_lic._clock',
    'zti_lic.sealrefresh',
]

# scipy.ndimage 在 `from scipy import ndimage` 时会顺着 __getattr__ 惰性引入
# scipy._external.array_api_compat.* 等私有模块；这些模块静态分析看不到，
# 只打 --smoke 也看不出来，一分析扫描件就报
#   ModuleNotFoundError: No module named 'scipy._external.array_api_compat.numpy.fft'
# 所以把 scipy / numpy 的纯 Python 子模块全收进来（「正式包」与「单文件包」共用，
# 避免只有其中一条构建路径修了、另一条仍然崩）。
try:
    from PyInstaller.utils.hooks import collect_submodules

    for _pkg in ("scipy", "scipy._external", "numpy._core", "numpy.lib"):
        try:
            HIDDEN += collect_submodules(
                _pkg,
                filter=lambda n: ".tests" not in n and not n.startswith("scipy.tests"),
            )
        except Exception as _exc:      # 包不存在时不影响其他包的收集
            print("collect_submodules(%s) 跳过：%s" % (_pkg, _exc))
    HIDDEN = sorted(set(HIDDEN))
except Exception as _exc:              # 非 PyInstaller 环境（如单测导入本模块）
    print("build_common: 跳过 collect_submodules（%s）" % _exc)

_PKG = os.path.dirname(os.path.abspath(__file__))
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)
import slim  # noqa: E402
EXCLUDES = slim.EXCLUDES


def slim_analysis(analysis):
    """对 Analysis 结果做瘦身裁剪。"""
    return slim.apply(analysis)


def seal_fonts():
    """构建期把 `字体输出/` 封存成一个加密块，返回加密块路径。

    字体是本产品最核心的资产，包里不能出现明文 TTF。运行时由
    `zti_lic.fonts` 在授权校验通过后解密还原到原位置，渲染链路不用改。

    **正式包（ZTi.spec）与单文件包（ZTi-onefile.spec）都必须走这里**，
    否则其中一条构建路径会把明文 TTF 打进包（v2.0 就是这样漏出去的）。
    """
    import tempfile
    import sys as _sys

    if APP not in _sys.path:
        _sys.path.insert(0, APP)
    from zti_lic import fonts as _zfonts

    kid = os.environ.get("ZTI_FONT_KID", "z1")
    key_file = os.path.normpath(
        os.path.join(ROOT, "激活系统", "keys", "font_dek_%s.txt" % kid))
    try:
        with open(key_file, "r", encoding="ascii") as f:
            dek = bytes.fromhex(f.read().strip())
    except (OSError, ValueError):
        raise SystemExit(
            "[ZTi][致命] 未找到字体密钥 %s。\n"
            "          请先运行： py -3 激活系统/tools/seal_fonts.py\n"
            "          （1.3 的字体块必须有 DEK，不能再退回静态密钥）" % key_file)

    out_dir = tempfile.mkdtemp(prefix="zti_fontseal_")
    info = _zfonts.seal(
        FONTS,
        out_path=os.path.join(out_dir, _zfonts.BLOB_NAME),
        dek=dek,
        kid=kid if dek else None,
    )
    print("[ZTi] 字体已加密：%d 个文件 / %.2f MB -> %s"
          % (info["files"], info["bytes"] / 1048576, info["path"]))
    return info["path"]


def font_datas():
    """字体与静态资源的数据条目（加密块 + 索引 + 校准 + vendor + assets）。"""
    return [
        (seal_fonts(), "字体输出"),
        (os.path.join(FONTS, "字库索引.json"), "字体输出"),
        (os.path.join(APP, "fonts", "fontcal.json"), "fonts"),
        (os.path.join(APP, "fonts", "fontcal_glyph.json"), "fonts"),
        (os.path.join(APP, "vendor"), "vendor"),
        (os.path.join(APP, "assets"), "assets"),
    ]
