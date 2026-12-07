# -*- mode: python ; coding: utf-8 -*-
"""ZTi 智能做题助手 —— 单文件(onefile) 打包 spec。

产物：dist/ZTi智能做题助手.exe（单个 exe，运行时自解压到临时目录）。

**与 ZTi.spec 共用 packaging/build_common.py**：
路径约定、隐藏导入（含 zti_lic 全套）、瘦身规则、字体封存全部来自那一份配置。
v2.0 的单文件包当时是独立写的一套配置，结果漏了两件事：
  - 没有字体封存 → `字体输出/` 以明文 TTF 打进 exe，任何人解包就能拿走字库
  - 没有 zti_lic 隐藏导入 → 授权模块只能靠运气被静态分析捡到
现在统一走 build_common.font_datas()，两条构建路径不会再漂移。
"""
import os
import sys as _sys

if SPECPATH not in _sys.path:
    _sys.path.insert(0, SPECPATH)
import build_common as _bc  # noqa: E402

APP = _bc.APP
ICON_PATH = _bc.ICON_PATH

# 字体在这里封存成加密块（不封就会把明文 TTF 打进包）
DATAS = _bc.font_datas()

a = Analysis([os.path.join(APP, "做题窗口.py")], pathex=[APP],
             datas=DATAS, hiddenimports=_bc.HIDDEN, excludes=_bc.EXCLUDES,
             noarchive=False)
_bc.slim_analysis(a)

pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [],
          name="ZTi智能做题助手", icon=ICON_PATH, debug=False, strip=False,
          upx=False, console=False, onefile=True)
