#  -*- coding: utf-8 -*-
"""做题窗口.py — 独立的「手写作业作答」窗口（绝不启动生成器 GUI）。

用途
----
    py -3 做题窗口.py
    py -3 做题窗口.py --open "C:\\Users\\a\\Downloads\\4第四章作业.pdf" ^
        --numbers "4.2.1,4.2.2,4.2.4,4.3.1,4.3.3,4.3.5,4.3.6"

做五件事：
    1. 打开作业页（PDF / 图片）；
    2. 自动划题：调用 worksheet.analyze()，只显示题目列表和答题区高亮，**不渲染、不写文件**；
    3. 手动查看/修改答案（编辑框实时进内存，切题不丢），可改字号/对齐/笔色；
       **在预览页上按住左键拖框即可划定当前题答题区**（高级里仍保留 4 个 pt 数值做精确微调）；
       题目页没有留白时勾「答案写到新空白页」，生成时每页作业后插空白页写答案，
       并可选择空白答题页的纸张尺寸（含「跟随作业页」）、横向与 6 种纸张材质；
    4. **实时叠加预览**：AI 作答 / 编辑答案后自动把手写效果叠到作业页上（纯内存，
       防抖 + 后台线程 + 按答案签名缓存），不导出 PDF 也能看到最终效果；预览支持
       滚轮缩放、拖拽平移、适合窗口；
    5. 只有用户主动点「生成手写作答」才写文件：输出格式可选 PDF 或图片
       （PNG，按有答案的页逐页导出，单页就是一张图）；输出目录与文件名
       可在界面自定义，默认 out/做题窗口_时间戳.pdf（图片则是 .png），
       也可点「另存为…」临时选位置。

约束
----
· 本模块 **不 import gui、不 subprocess、不唤起任何生成器窗口**；
· 导入本模块、构造窗口、打开作业页、实时预览都不会写任何输出文件
  （预览位图只存在内存里，来自 worksheet.preview_pages + page_model.render_page）；
· 实时预览与最终导出共用 worksheet 的排版内核（_compose_answer_pages），
  仅当用户改了某题字号/对齐时，通过一个 page_model 代理把该题的设置注入渲染器。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import math
import traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tkinter as tk                       # noqa: E402
from tkinter import filedialog, messagebox, simpledialog, ttk   # noqa: E402
from tkinter import font as tkfont         # noqa: E402

from PIL import Image, ImageTk             # noqa: E402

import worksheet                           # noqa: E402
import worksheet_history                   # noqa: E402
import page_model as PM                    # noqa: E402  （纸张尺寸/材质定义）

try:                                       # 线性图标（缺模块时按钮退回纯文字）
    import icons as _icons
except Exception:                          # pragma: no cover
    _icons = None

try:                                       # 主题（可能不存在 / 无显示）；失败就走内置色板
    import theme as _theme
except Exception:                          # pragma: no cover
    _theme = None

try:                                       # PDF 页面预览
    import pymupdf as _fitz
except Exception:                          # pragma: no cover
    try:
        import fitz as _fitz
    except Exception:
        _fitz = None

# 冻结版（exe）把默认输出目录放到 exe 同目录，避免写进 PyInstaller 临时解压目录
APP_BASE = (os.path.dirname(os.path.abspath(sys.executable))
            if getattr(sys, "frozen", False) else HERE)
OUT_DIR = os.path.join(APP_BASE, "out")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif")
DEFAULT_SIZE_PT = 12.4
LINE_RATIO = 1.85
APP_VERSION = "2.0"

# 手动换行标记（与 hwrender 的断行标记一致）。
# 编辑器里用可见符号显示，提交时换回控制字符——Text 控件画不出 U+2028/9。
_WRAP_HARD = "\u2028"      # 必定另起一行
_WRAP_SOFT = "\u2029"      # 优先在此断行（空间够时仍可能不断）
_WRAP_HARD_GLYPH = "⏎"
_WRAP_SOFT_GLYPH = "↵"

ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
LIVE_DEBOUNCE_MS = 450

# 鼠标框选答题区的最小尺寸（pt）；与 worksheet 的答题区下限保持一致
MIN_RECT_W_PT = 20.0
MIN_RECT_H_PT = 14.0

ALIGN_LABELS = {"左对齐": "left", "居中": "center", "右对齐": "right"}


def wraps_to_display(text):
    """数据 → 编辑器显示：控制字符换成可见的小图标。"""
    if not text:
        return ""
    return (text.replace(_WRAP_HARD, _WRAP_HARD_GLYPH)
                .replace(_WRAP_SOFT, _WRAP_SOFT_GLYPH))


def wraps_from_display(text):
    """编辑器显示 → 数据：图标换回控制字符。"""
    if not text:
        return ""
    return (text.replace(_WRAP_HARD_GLYPH, _WRAP_HARD)
                .replace(_WRAP_SOFT_GLYPH, _WRAP_SOFT))

# 常用笔色（与 gui.py 的 INK_PRESETS 保持一致；做题窗口不 import gui）
INK_PRESETS = (
    ("墨黑", (16, 16, 18)),
    ("蓝黑", (30, 45, 78)),
    ("纯蓝", (24, 64, 160)),
    ("朱红", (170, 42, 46)),
    ("墨绿", (32, 96, 66)),
    ("棕褐", (92, 64, 40)),
)
PAPER_FOLLOW_LABEL = "跟随作业页"


def _union_rect(a, b):
    """两个 [l, t, r, b] 的并集。"""
    return [min(a[0], b[0]), min(a[1], b[1]),
            max(a[2], b[2]), max(a[3], b[3])]


def _hex(rgb):
    """(r,g,b) → '#rrggbb'。"""
    r, g, b = (max(0, min(255, int(v))) for v in tuple(rgb)[:3])
    return "#%02x%02x%02x" % (r, g, b)


def _contrast_fg(rgb):
    """按亮度选黑/白字。"""
    r, g, b = (max(0, min(255, int(v))) for v in tuple(rgb)[:3])
    return "#1b1712" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else "#ffffff"


def _mix_hex(color_a, color_b, t):
    """两个 #rrggbb 按 t 混合（图标着色用）。"""
    def _rgb(c):
        try:
            c = str(c).lstrip("#")
            if len(c) == 3:
                c = "".join(ch * 2 for ch in c)
            return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
        except Exception:
            return None
    a, b = _rgb(color_a), _rgb(color_b)
    if not a or not b:
        return color_a
    t = max(0.0, min(1.0, float(t)))
    return "#%02x%02x%02x" % tuple(
        int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _enable_dpi():
    """Windows DPI 感知（必须在创建 Tk 之前）；失败无害。"""
    try:
        if _theme is not None and hasattr(_theme, "set_dpi_aware"):
            _theme.set_dpi_aware()
            return
    except Exception:
        pass
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi()


# ======================================================================
# 主题 / 内置兜底色板
# ======================================================================
FALLBACK_PALETTE = {
    "bg": "#FBF9F6", "card": "#FFFFFF", "card_alt": "#FFF6EC",
    "sidebar": "#FFF6EC", "toolbar": "#FFFFFF", "log": "#FDFBF8",
    "canvas": "#F6F1EA", "border": "#EDE5DA", "border_strong": "#DFD3C4",
    "text": "#3A322C", "muted": "#8A7B6D", "faint": "#B5A89B",
    "accent": "#C97B4E", "accent_hover": "#BB6E42",
    "accent_pressed": "#A75F38", "accent_soft": "#FBEEE4",
    "on_accent": "#FFFFFF",
    "success": "#6E9E78", "success_soft": "#EDF3EA",
    "warn": "#C9A227", "warn_soft": "#FAF4DE",
    "danger": "#D9675C", "danger_hover": "#C4574D", "danger_soft": "#FBEEF0",
    "tint_cream": "#FFF6EC", "tint_sage": "#EDF3EA", "tint_rose": "#FBEEF0",
    "hover": "#F7F1E9", "pressed": "#F0E6DA", "selection": "#F7E3D3",
    "ring": "#F0D9C6", "toast_bg": "#FFFFFF", "toast_border": "#EFE4D6",
    "chip_bg": "#F3ECE3", "chip_fg": "#8A7B6D",
    "grad_from": "#D89A6A", "grad_to": "#C97B4E",
    "paper": "#FFFFFF", "paper_edge": "#E7DED1", "paper_ink": "#3A322C",
    "shadow": "#966E50",
}
FALLBACK_STYLES = {
    "frame": "TFrame", "card": "Card.TFrame", "toolbar": "Toolbar.TFrame",
    "log": "Log.TFrame", "card_box": "Card.TLabelframe",
    "card_title": "Card.TLabelframe.Label", "section": "SectionHeader.TLabel",
    "muted": "Muted.TLabel", "card_section": "Card.SectionHeader.TLabel",
    "card_muted": "Card.Muted.TLabel", "toolbar_label": "Toolbar.TLabel",
    "toolbar_muted": "Toolbar.Muted.TLabel", "button": "TButton",
    "accent_button": "Accent.TButton", "ghost_button": "Ghost.TButton",
    "entry": "TEntry", "combobox": "TCombobox", "spinbox": "TSpinbox",
    "separator": "TSeparator", "scrollbar": "TScrollbar",
    "quiet_chip": "Quiet.Chip.TLabel",
    "success_chip": "Success.Chip.TLabel",
    "warn_chip": "Warn.Chip.TLabel",
    "danger_chip": "Danger.Chip.TLabel",
}


def _fallback_tokens(root):
    """theme.py 不可用时的内置令牌 + 最小 ttk 样式配置。"""
    pal = dict(FALLBACK_PALETTE)
    styles = dict(FALLBACK_STYLES)
    fonts = {"body": ("Microsoft YaHei UI", 10),
             "muted": ("Microsoft YaHei UI", 9),
             "section": ("Microsoft YaHei UI", 10, "bold")}
    tk_tokens = {
        "canvas_bg": pal["canvas"], "text_bg": pal["card"],
        "log_text_bg": pal["card"], "input_bg": pal["card"],
        "select_bg": pal["accent"], "select_fg": pal["on_accent"],
        "paper": pal["paper"], "paper_ink": pal["paper_ink"],
    }
    try:
        st = ttk.Style(root)
        if "clam" in st.theme_names():
            st.theme_use("clam")
        st.configure("TFrame", background=pal["bg"])
        st.configure("Card.TFrame", background=pal["card"])
        st.configure("Toolbar.TFrame", background=pal["toolbar"])
        st.configure("TLabel", background=pal["bg"], foreground=pal["text"])
        st.configure("Card.TLabelframe", background=pal["card"],
                     bordercolor=pal["border"], borderwidth=1, relief="solid",
                     padding=(12, 10))
        st.configure("Card.TLabelframe.Label", background=pal["card"],
                     foreground=pal["text"],
                     font=("Microsoft YaHei UI", 10, "bold"))
        st.configure("TButton", background=pal["card_alt"],
                     foreground=pal["text"], bordercolor=pal["border"],
                     padding=(10, 5), relief="solid", borderwidth=1,
                     width=0)
        st.configure("Accent.TButton", background=pal["accent"],
                     foreground=pal["on_accent"], bordercolor=pal["accent"],
                     padding=(12, 6), relief="flat", borderwidth=1, width=0)
        st.map("Accent.TButton",
               background=[("active", pal["accent_hover"]),
                           ("pressed", pal["accent_hover"])])
        st.configure("Ghost.TButton", background=pal["card"],
                     foreground=pal["muted"], bordercolor=pal["card"],
                     padding=(8, 4), relief="flat", borderwidth=0, width=0)
        st.configure("TEntry", fieldbackground=pal["card"],
                     foreground=pal["text"], bordercolor=pal["border"],
                     padding=3)
        st.configure("TCombobox", fieldbackground=pal["card"],
                     foreground=pal["text"], padding=3)
        st.configure("TSpinbox", fieldbackground=pal["card"],
                     foreground=pal["text"], padding=3)
        st.configure("TSeparator", background=pal["border"])
        for _name, _bg, _fg in (
                ("Quiet.Chip.TLabel", pal["chip_bg"], pal["chip_fg"]),
                ("Success.Chip.TLabel", pal["success_soft"], pal["success"]),
                ("Warn.Chip.TLabel", pal["warn_soft"], pal["warn"]),
                ("Danger.Chip.TLabel", pal["danger_soft"], pal["danger"])):
            st.configure(_name, background=_bg, foreground=_fg, padding=(7, 2),
                         font=("Microsoft YaHei UI", 9))
        st.configure("TScrollbar", background=pal["border"],
                     troughcolor=pal["card"], arrowcolor=pal["text"],
                     relief="flat")
    except Exception:
        pass
    return {"PALETTE": pal, "STYLES": styles, "FONTS": fonts,
            "FONT_FAMILY": "Microsoft YaHei UI",
            "FONT_MONO": "Consolas", "TK": tk_tokens,
            "SIZES": {"section": 10.5, "muted": 9.0}, "SPACING": {},
            "DARK": False}


def _load_tokens(root):
    """尽量用 theme.py；失败返回内置兜底。"""
    if _theme is not None:
        try:
            tokens = _theme.apply_theme(root, dark=False)
            if isinstance(tokens, dict) and isinstance(tokens.get("PALETTE"), dict):
                return tokens
        except Exception:
            pass
    return _fallback_tokens(root)


def _tk_pal(tokens, key, default=""):
    try:
        return tokens["PALETTE"].get(key, default)
    except Exception:
        return FALLBACK_PALETTE.get(key, default)


class _InkDot(tk.Canvas):
    """低饱和笔色小圆点（选中加一圈强调色环），替代原来的高饱和色块按钮。"""

    def __init__(self, master, rgb, label, family, pal, on_pick):
        bg = (pal or {}).get("card", "#FFFFFF")
        super().__init__(master, width=26, height=26, highlightthickness=0,
                         bd=0, bg=bg, cursor="hand2")
        self._rgb = rgb
        self._label = label
        self._family = family or "Microsoft YaHei UI"
        self._pal = dict(pal or {})
        self._sel = False
        self._tip = None
        self.bind("<Button-1>", lambda e: on_pick(self._rgb))
        self.bind("<Enter>", lambda e: self.redraw(hover=True))
        self.bind("<Leave>", lambda e: self.redraw(hover=False))
        self.redraw()

    def set_palette(self, pal):
        self._pal = dict(pal or {})
        try:
            self.configure(bg=self._pal.get("card", "#FFFFFF"))
        except Exception:
            pass
        self.redraw()

    def set_selected(self, sel):
        self._sel = bool(sel)
        self.redraw()

    def redraw(self, hover=False):
        """只画圆点：选中加一圈强调色环，悬停加深描边；名称走 tooltip。"""
        try:
            self.delete("all")
            pal = self._pal
            accent = pal.get("accent", "#3B6EF5")
            border = pal.get("border", "#E5E7EB")
            text = pal.get("text", "#1F2329")
            if self._sel:
                self.create_oval(3, 3, 23, 23, outline=accent, width=2)
                self.create_oval(8, 8, 18, 18, fill=_hex(self._rgb),
                                 outline="")
            else:
                self.create_oval(5, 5, 21, 21, fill=_hex(self._rgb),
                                 outline=(text if hover else border))
            self._show_tip() if hover else self._hide_tip()
        except Exception:
            pass

    def _show_tip(self):
        try:
            if self._tip is not None:
                return
            tip = tk.Toplevel(self)
            tip.wm_overrideredirect(True)
            tk.Label(tip, text=self._label, padx=6, pady=2,
                     bg=self._pal.get("text", "#1F2329"),
                     fg=self._pal.get("card", "#FFFFFF"),
                     font=(self._family, 8)).pack()
            x = self.winfo_rootx()
            y = self.winfo_rooty() + 24
            tip.wm_geometry("+%d+%d" % (x, y))
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide_tip(self):
        try:
            if self._tip is not None:
                self._tip.destroy()
        except Exception:
            pass
        self._tip = None


def _round_rect(canvas, x0, y0, x1, y1, r, **kw):
    """Canvas 圆角矩形（ttk 不做圆角，这里用平滑多边形近似）。"""
    r = max(0.0, min(float(r), (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    if r <= 0.5:
        return canvas.create_rectangle(x0, y0, x1, y1, **kw)
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r,
           x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1,
           x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return canvas.create_polygon(pts, smooth=True, splinesteps=12, **kw)


# ======================================================================
# 两行卡片式题目列表
# ======================================================================
class _QuestionList(ttk.Frame):
    """Canvas 自绘的题目列表：第一行题号+摘要，第二行答题区/置信度。

    （不依赖生成器窗口模块；tk.Listbox 画不了双行和左侧主色条。）
    """

    def __init__(self, master, on_select=None, rows=6, dpi_scale=1.0,
                 on_empty_action=None):
        super().__init__(master)
        self.on_select = on_select
        self.on_empty_action = on_empty_action
        self._items = []
        self._selected = None
        self._hover = None
        self._hover_rect = None
        self._pal = {}
        self._rows = max(1, int(rows))
        self._dpi = max(1.0, float(dpi_scale or 1.0))
        self._title_font = None
        self._sub_font = None
        self._row_h = max(int(52 * self._dpi), 40)
        self._canvas = tk.Canvas(self, highlightthickness=0, bd=0,
                                 height=self._row_h * self._rows + 2)
        self._vsb = ttk.Scrollbar(self, orient="vertical",
                                  command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._vsb.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        self._vsb.pack(side="right", fill="y")
        self._canvas.bind("<Configure>", lambda e: self.redraw())
        self._canvas.bind("<Button-1>", self._on_click)
        self._canvas.bind("<MouseWheel>", self._on_wheel)
        # hover：卡片上浮 2px + 阴影加深 + 主色细描边（Canvas 自绘才做得到）
        self._canvas.bind("<Motion>", self._on_motion)
        self._canvas.bind("<Leave>", lambda e: self._set_hover(None))

    def set_palette(self, pal, family):
        self._pal = dict(pal or {})
        try:
            self._title_font = tkfont.Font(family=family, size=10)
            self._sub_font = tkfont.Font(family=family, size=9)
            self._row_h = max(
                int(52 * self._dpi),
                self._title_font.metrics("linespace")
                + self._sub_font.metrics("linespace")
                + int(12 * self._dpi))
        except Exception:
            self._title_font = self._sub_font = None
            self._row_h = max(int(52 * self._dpi), 40)
        try:
            # 题目列表用奶油 tint 作分区底色（同屏 tint 不超过 3 种）
            self._canvas.configure(
                bg=self._pal.get("tint_cream")
                or self._pal.get("card", "#FFFFFF"),
                height=self._row_h * self._rows + 2)
        except Exception:
            pass
        self.redraw()

    def set_items(self, items, selected=None):
        self._items = list(items or [])
        if selected is not None and 0 <= int(selected) < len(self._items):
            self._selected = int(selected)
        elif self._selected is not None and self._selected >= len(self._items):
            self._selected = None
        self.redraw()

    def select(self, idx, notify=False):
        if idx is not None and not (0 <= int(idx) < len(self._items)):
            idx = None
        changed = idx != self._selected
        self._selected = None if idx is None else int(idx)
        self.redraw()
        if notify and changed and self.on_select:
            self.on_select(self._selected)

    def redraw(self):
        try:
            c = self._canvas
            c.delete("all")
            w = max(120, c.winfo_width())
            pal = self._pal or {}
            card = pal.get("card", "#FFFFFF")
            border = pal.get("border", "#EDE5DA")
            text = pal.get("text", "#3A322C")
            muted = pal.get("muted", "#8A7B6D")
            faint = pal.get("faint", "#B5A89B")
            accent = pal.get("accent", "#C97B4E")
            soft = pal.get("accent_soft") or "#FBEEE4"
            tint = pal.get("tint_cream") or "#FFF6EC"
            if not self._items:
                self._draw_empty(c, w, pal)
                c.configure(scrollregion=(0, 0, w, 200))
                return
            for i, (title, sub) in enumerate(self._items):
                y = i * self._row_h
                sel = (i == self._selected)
                hov = (i == self._hover)
                # 规范：白底 + 1px 暖调边框 + 圆角；hover 上浮 2px 且描边转主色；
                # 选中 = 奶油 tint 底 + 主色 10% 叠加 + 主色细边 + 左侧 2px 竖条。
                lift = -2 if (hov and not sel) else 0
                if sel:
                    fill = soft
                elif hov:
                    fill = tint
                else:
                    fill = card
                top = y + 3 + lift
                bottom = y + self._row_h - 3 + lift
                if hov or sel:
                    # 暖味柔阴影：先在下方偏移 2px 画一层浅色，再叠本体
                    _round_rect(c, 5, top + 2, w - 9, bottom + 2, 8,
                                fill=pal.get("hover", "#F7F1E9"),
                                outline=pal.get("hover", "#F7F1E9"))
                _round_rect(c, 4, top, w - 10, bottom, 8,
                            fill=fill,
                            outline=(accent if (sel or hov) else border),
                            width=1)
                if sel:
                    _round_rect(c, 6, top + 5, 8, bottom - 5, 1,
                                fill=accent, outline=accent)
                tx = 14
                ty = y + max(4, int(5 * self._dpi)) + lift
                maxw = max(60, w - 28)
                c.create_text(tx, ty, anchor="nw",
                              text=self._trim(title, self._title_font, maxw),
                              font=self._title_font,
                              fill=(text if (sel or hov) else text))
                line_h = (self._title_font.metrics("linespace")
                          if self._title_font else 18)
                c.create_text(tx, ty + line_h + 1, anchor="nw",
                              text=self._trim(sub, self._sub_font, maxw),
                              font=self._sub_font,
                              fill=(muted if not hov else pal.get("chip_fg", muted)))
            total = max(1, self._row_h * len(self._items))
            c.configure(scrollregion=(0, 0, w, total))
            if self._selected is not None:
                c.yview_moveto(max(0.0, min(1.0,
                    (self._selected * self._row_h) / float(total))))
        except Exception:
            pass

    def _draw_empty(self, c, w, pal):
        """空状态：单色线性插画（暖棕描边）+ 一句说明 + 主色可点文字。"""
        line = pal.get("faint", "#B5A89B")
        muted = pal.get("muted", "#8A7B6D")
        accent = pal.get("accent", "#C97B4E")
        cx = w / 2.0
        top = 44
        # 一张「纸 + 折角」的线性小图，全部 1px 描边，无填充
        pw, ph = 54, 68
        x0, y0 = cx - pw / 2.0, top
        c.create_rectangle(x0, y0, x0 + pw, y0 + ph, outline=line, width=1)
        c.create_line(x0 + pw - 14, y0, x0 + pw - 14, y0 + 14,
                      x0 + pw, y0 + 14, fill=line, width=1)
        for k in range(3):
            yy = y0 + 24 + k * 11
            c.create_line(x0 + 10, yy, x0 + pw - 12, yy, fill=line, width=1)
        self._hover_rect = None
        c.create_text(cx, y0 + ph + 30, text="还没有作业页",
                      fill=muted, font=self._sub_font)
        c.create_text(cx, y0 + ph + 54, text="打开作业页后自动划题",
                      fill=line, font=self._sub_font)
        # 可点的主色动作（不拦截原来任何事件：只加一个新区域）
        btn = c.create_text(cx, y0 + ph + 96, text="打开作业页",
                            fill=accent, font=self._title_font)
        bx0, by0, bx1, by1 = c.bbox(btn)
        pad = 10
        ring = _round_rect(c, bx0 - pad, by0 - 4, bx1 + pad, by1 + 4, 8,
                           outline=accent, width=1, fill=pal.get("card", "#FFFFFF"))
        c.tag_raise(btn)
        self._empty_hit = (bx0 - pad, by0 - 4, bx1 + pad, by1 + 4)
        c.tag_bind(btn, "<Button-1>", self._on_empty_click)
        c.tag_bind(ring, "<Button-1>", self._on_empty_click)
        c.tag_bind(btn, "<Enter>", lambda e: c.itemconfigure(ring, fill=pal.get("accent_soft", "#FBEEE4")))
        c.tag_bind(ring, "<Enter>", lambda e: c.itemconfigure(ring, fill=pal.get("accent_soft", "#FBEEE4")))
        c.tag_bind(btn, "<Leave>", lambda e: c.itemconfigure(ring, fill=pal.get("card", "#FFFFFF")))
        c.tag_bind(ring, "<Leave>", lambda e: c.itemconfigure(ring, fill=pal.get("card", "#FFFFFF")))

    def _on_empty_click(self, _event=None):
        if callable(self.on_empty_action):
            try:
                self.on_empty_action()
            except Exception:
                pass
        return "break"

    def _set_hover(self, idx):
        if idx == self._hover:
            return
        self._hover = idx
        self.redraw()

    def _on_motion(self, event):
        try:
            y = self._canvas.canvasy(event.y)
        except Exception:
            y = event.y
        idx = int(y // max(1, self._row_h))
        idx = idx if 0 <= idx < len(self._items) else None
        try:
            self._canvas.configure(cursor="hand2" if idx is not None else "")
        except Exception:
            pass
        self._set_hover(idx)

    @staticmethod
    def _trim(text, font, maxw):
        text = text or ""
        if not font:
            return text
        try:
            if font.measure(text) <= maxw:
                return text
            while text and font.measure(text + "…") > maxw:
                text = text[:-1]
            return text + "…"
        except Exception:
            return text

    def _on_click(self, event):
        try:
            y = self._canvas.canvasy(event.y)
        except Exception:
            y = event.y
        idx = int(y // max(1, self._row_h))
        if 0 <= idx < len(self._items):
            self.select(idx, notify=True)

    def _on_wheel(self, event):
        try:
            self._canvas.yview_scroll(int(-event.delta / 120), "units")
        except Exception:
            pass
        return "break"


# ======================================================================
# page_model 代理：只把「用户改过的字号/对齐」注入 worksheet.render_answers
# ======================================================================
def make_page_model_shim(overrides):
    """构造一个可传给 worksheet.render_answers 的 page_model 代理。

    overrides: {题目 id: (size_pt, align)}；size_pt 为 None 表示保留
    worksheet 自动字号。worksheet 给每个段落挂了 ``_qid``，代理按题号
    查表注入，因此空白答题页里一题拆成多段（续页）也不会错位。

    兼容旧的「按顺序 pop」列表写法（list of (size, align)）。
    """
    import types
    import page_model as PM

    if isinstance(overrides, dict):
        table = dict(overrides)
    else:
        table = None
        queue = list(overrides or [])

    class _Page(PM.Page):
        def add_paragraph(self, paragraph=None, **kw):
            p = super().add_paragraph(paragraph, **kw)
            size = align = None
            if table is not None:
                try:
                    size, align = table.get(str(getattr(p, "_qid", "")),
                                            (None, None))
                except Exception:
                    size = align = None
            elif queue:
                try:
                    size, align = queue.pop(0)
                except Exception:
                    size = align = None
            if size:
                p.size_pt = float(size)
                p.line_pt = round(float(size) * LINE_RATIO, 2)
            if align in ("left", "center", "right"):
                p.align = align
            return p

    mod = types.ModuleType("worksheet_page_model_override")
    mod.Page = _Page
    mod.Paragraph = PM.Paragraph
    mod.export_pdf = PM.export_pdf
    mod.render_page = PM.render_page
    mod.handwriting_layer = PM.handwriting_layer
    mod.SCALE = getattr(PM, "SCALE", 4)
    return mod


# ======================================================================
# 主窗口
# ======================================================================
def _icon_dirs():
    """图标可能的位置：打包解压目录 / 源码目录 / exe 目录。"""
    bases = []
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        bases.append(mei)
    bases.append(HERE)
    bases.append(APP_BASE)
    return [os.path.join(b, "assets", "icon") for b in bases if b]


def _set_window_icon(root):
    """窗口/任务栏图标：优先 PNG（Tk 8.6），失败再试 .ico。"""
    for d in _icon_dirs():
        for name in ("app_icon_256.png", "app_icon_64.png"):
            p = os.path.join(d, name)
            if os.path.exists(p):
                try:
                    img = tk.PhotoImage(file=p)
                    root.iconphoto(True, img)
                    root._zhi_icon = img      # 防止被 GC
                    return True
                except Exception:
                    pass
    for d in _icon_dirs():
        p = os.path.join(d, "app.ico")
        if os.path.exists(p):
            try:
                root.iconbitmap(default=p)
                return True
            except Exception:
                pass
    return False


class WorksheetWindow:
    """做题窗口（独立 Tk 窗口；绝不 import/subprocess 生成器窗口）。"""

    def __init__(self, root, dark=False):
        self.root = root
        self._dpi = self._detect_dpi()
        self.tokens = _load_tokens(root)
        self.pal = dict(self.tokens.get("PALETTE") or FALLBACK_PALETTE)
        self.styles = dict(self.tokens.get("STYLES") or FALLBACK_STYLES)
        self.tk_tokens = dict(self.tokens.get("TK") or {})
        self.font_family = (self.tokens.get("FONT_FAMILY")
                            or "Microsoft YaHei UI")
        self.font_mono = self.tokens.get("FONT_MONO") or "Consolas"

        # ---- 数据（打开文件/analyze 之后才有）----
        self.source = ""
        self.spec = None
        self.questions = []          # worksheet.questions_brief 的精简列表
        self._full_by_id = {}        # id -> spec 里的题目 dict（改答题区用）
        self.answers = {}            # id -> 答案文本（实时内存）
        self.sizes = {}              # id -> 字号 pt（用户改过才有）
        self.aligns = {}             # id -> left/center/right
        # ---- 手写样式（本题窗口内生效，不写配置）----
        self.ink_rgb = tuple(worksheet.DEFAULT_INK)
        self.paper_size = "auto"     # auto = 跟随作业页
        self.paper_landscape = False
        self.paper_kind = "clean"
        self.current = None          # 当前题目索引（self.questions 下标）
        self.page = 0
        self.generated_path = None
        self.generated_paths = []      # 图片模式：逐页导出的路径
        self.generated_kind = None     # "pdf" / "png"
        self.preview_png_path = None
        self.last_coverage = None
        self.generated_mode = False
        self._generated_img = None
        self._generated_page = 0       # 生成预览对应的输出页（空白页模式会偏移）
        self._page_cache = {}
        self._preview_img = None
        self._preview_photo = None
        self._sea_phase = 0
        self._sea_after = None
        self._thumb_hit = []              # [(x0,y0,x1,y1,page_idx)]
        self._thumb_photos = {}           # (page_idx, 宽) -> PhotoImage
        self._syncing_editor = False
        self._log_open = False
        self._busy = False
        self._icons = {}
        self._icon_refs = []
        self._beach = None
        self._more_anchor = None
        self._hint_after = None
        self._ai_used = False           # 本次作业用过 AI 作答（历史里打标）
        self._ai_cache = {}             # 题目 id/题号 -> 答案：AI 解过的题不重复花钱
        self._ai_cancel = False         # 点「取消」时让工作线程尽快停
        self._token_answer = None       # 超上限的答复记忆：None/"double"/"skip"/("value", n)
        self._ai_progress = (0, 0)      # (已解完, 总数)
        self._toast_win = None          # 提示条窗口（右上角）
        self._toast_after = None
        self._bubble_win = None         # 鼠标旁小气泡（缩放百分比等）
        self._bubble_after = None
        self._history_win = None        # 做题历史对话框
        self._toolbar_compact = None    # 顶栏是否处于紧凑模式

        # ---- 实时叠加预览（纯内存，不落盘）----
        self.live_preview_on = True
        self._live_cache = {}        # 页下标 -> PIL.Image（作业底图 + 手写作答）
        self._live_sig = None        # 当前缓存对应的答案签名
        self._live_busy = False
        self._live_pending = False
        self._live_after = None
        self._live_queue = queue.Queue()
        # ---- 预览缩放 / 平移 ----
        self.zoom = 1.0              # 相对「适合窗口」的倍率
        self.pan_x = 0.0
        self.pan_y = 0.0
        self._pan_last = None
        # ---- 鼠标框选答题区 ----
        self.select_mode = True
        self._sel_start = None       # (x, y) pt，按下时的页面坐标
        self._sel_cur = None         # 拖动中的页面坐标
        self._sel_px = None          # 按下时的画布像素坐标（判断是否只是单击）
        self._sel_page = None        # 框选开始时所在页
        self._sel_item = None        # 画布上的橡皮筋矩形
        self._sel_label = None       # 尺寸标签
        self._sel_kind = "answer"    # answer=框选答题区 / question=手动划题
        self.manual_mode = False     # 手动划题：拖框新增一题
        # ---- 输出路径（会话内记忆；窗口启动不写任何配置文件）----
        self._outname_custom = False
        self.out_format = "pdf"          # pdf / png（输出格式）
        self._dirty = False              # 有未保存的答案改动（标题栏 • 标记）

        self._sync_title()
        _set_window_icon(root)
        self._setup_window_geometry()
        self._build_ui()
        self._bind_shortcuts()
        self._apply_widget_colors()
        self._update_page_controls()
        self._update_status()
        self.log("做题窗口就绪：打开作业页后自动划题；只有点「生成手写作答」才写文件（PDF / 图片）。")
        try:
            self._sea_after = self.root.after(240, self._sea_tick)
        except Exception:
            self._sea_after = None

    # ------------------------------------------------------------ 基础
    def _detect_dpi(self):
        try:
            return max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            return 1.0

    def _setup_window_geometry(self):
        try:
            sw = int(self.root.winfo_screenwidth())
            sh = int(self.root.winfo_screenheight())
        except Exception:
            sw, sh = 1366, 768
        w = min(max(1180, int(sw * 0.86)), max(900, sw - 40))
        h = min(max(760, int(sh * 0.86)), max(560, sh - 100))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        try:
            self.root.minsize(min(1180, sw - 40), min(760, sh - 140))
            self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass

    def _style(self, key, default):
        return self.styles.get(key) or default

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        outer = ttk.Frame(self.root, style=self._style("frame", "TFrame"))
        outer.pack(fill="both", expand=True)

        self._build_toolbar(outer)
        self._build_wave(outer)
        self._build_statusbar(outer)
        self._build_log(outer)

        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(fill="both", expand=True, padx=6, pady=(2, 0))
        left = ttk.Frame(body, style=self._style("frame", "TFrame"), width=350)
        body.add(left, weight=0)
        right = ttk.Frame(body, style=self._style("frame", "TFrame"))
        body.add(right, weight=1)
        self._build_left(left)
        self._build_right(right)
        self.body_paned = body
        self._sash_done = False
        self._sash_tries = 0
        self._sash_after = None
        self._right_sash_done = False
        self._right_sash_tries = 0
        self._right_sash_after = None
        try:
            body.bind("<Configure>", self._on_body_configure, add="+")
            self._sash_after = self.root.after(60, self._set_sash_retry)
            self._right_sash_after = self.root.after(120, self._set_right_sash)
        except Exception:
            pass

    def _set_right_sash(self):
        """右侧横向分栏：答案编辑固定约 380 逻辑 px，其余全给预览。"""
        self._right_sash_after = None
        if self._right_sash_done:
            return
        try:
            w = self.right_paned.winfo_width()
            editor_w = int(380 * max(1.0, float(getattr(self, "_dpi", 1.0))))
            if w > 760:
                pos = max(380, w - editor_w)
                self.right_paned.sashpos(0, pos)
                if 300 < self.right_paned.sashpos(0) < w - 240:
                    self._right_sash_done = True
                    return
        except Exception:
            pass
        self._right_sash_tries += 1
        if self._right_sash_tries < 40:
            try:
                self._right_sash_after = self.root.after(60, self._set_right_sash)
            except Exception:
                pass

    def _on_body_configure(self, event):
        if self._sash_done or event.width < 600:
            return
        try:
            self.body_paned.sashpos(0, 330)
            if self.body_paned.sashpos(0) >= 220:
                self._sash_done = True
        except Exception:
            pass

    def _set_sash_retry(self):
        """隐藏/未布局时 sashpos 可能无效；这里重试到窗口真正布局。"""
        self._sash_after = None
        if self._sash_done:
            return
        try:
            self.body_paned.sashpos(0, 330)
            if self.body_paned.sashpos(0) >= 220:
                self._sash_done = True
                return
        except Exception:
            pass
        self._sash_tries += 1
        if self._sash_tries < 30:
            try:
                self._sash_after = self.root.after(60, self._set_sash_retry)
            except Exception:
                pass

    # ------------------------------------------------------------ 图标
    def _icon(self, name, size=17, tone="text"):
        if _icons is None or not getattr(_icons, "PIL_OK", False):
            return None
        pal = self.pal
        if tone == "on_accent":
            fg = pal.get("on_accent", "#FFFFFF")
            ac = _mix_hex(fg, pal.get("accent", "#0C7F8B"), 0.45)
        elif tone == "muted":
            fg = pal.get("muted", "#7B7061")
            ac = _mix_hex(fg, pal.get("accent", "#0C7F8B"), 0.55)
        elif tone == "brand":
            fg = pal.get("accent", "#0C7F8B")
            ac = fg
        else:
            fg = pal.get("text", "#322C24")
            ac = pal.get("accent", "#0C7F8B")
        key = (name, size, fg, ac)
        cache = self._icons
        if key in cache:
            return cache[key]
        try:
            img = _icons.photo(self.root, name, size=size, fg=fg, accent=ac,
                               dpi=self._dpi)
        except Exception:
            img = None
        cache[key] = img
        return img

    def _button(self, parent, text, command, style=None, icon=None,
                tone="text", size=17, **kw):
        img = self._icon(icon, size, tone) if icon else None
        if img is not None:
            kw["image"] = img
            kw["compound"] = "left"
            text = (" " + text) if text else ""
        else:
            text = text or None
        b = ttk.Button(parent, text=text, command=command,
                       style=style or self._style("button", "TButton"),
                       width=0, **kw)
        if img is not None:
            self._icon_refs.append((b, icon, size, tone))
        return b

    def _refresh_icons(self):
        for i, (w, name, size, tone) in enumerate(list(self._icon_refs)):
            img = self._icon(name, size, tone)
            if img is None:
                continue
            try:
                w.configure(image=img)
            except Exception:
                pass
            self._icon_refs[i] = (w, name, size, tone)

    # ------------------------------------------------------------ 顶栏 / 状态 / 日志
    def _build_toolbar(self, parent):
        """一行顶栏：品牌 + 打开 + 页码 + 自动划区 + 两个主操作 + 更多。"""
        bar = ttk.Frame(parent, style=self._style("toolbar", "Toolbar.TFrame"),
                        padding=(10, 6))
        bar.pack(side="top", fill="x")
        self.toolbar = bar
        self.var_numbers = tk.StringVar(value="")

        brand = ttk.Frame(bar, style=self._style("toolbar", "Toolbar.TFrame"))
        brand.pack(side="left", padx=(2, 16))
        try:
            palm = self._icon("palm", 24, "brand")
            mark = tk.Label(brand, bd=0, padx=0, pady=0,
                            fg=self.pal.get("accent", "#0C7F8B"),
                            bg=self.pal.get("toolbar", "#FFFCF4"),
                            font=(self.font_family, 17, "bold"))
            if palm is not None:
                mark.configure(image=palm)
                self._icon_refs.append((mark, "palm", 24, "brand"))
            else:
                mark.configure(text="≈")
            mark.pack(side="left", padx=(0, 5))
        except Exception:
            pass
        ttk.Label(brand, text="ZTi 智能做题助手",
                  style=self._style("brand", "Brand.TLabel")).pack(side="left")

        self.btn_open_source = self._button(
            bar, "打开作业页", self._dlg_open_source,
            self._style("button", "TButton"), icon="open")
        self.btn_open_source.pack(side="left", padx=(0, 8))
        self._tooltip(self.btn_open_source, "打开作业页（PDF / 图片，Ctrl+O）")

        nav = ttk.Frame(bar, style=self._style("toolbar", "Toolbar.TFrame"))
        nav.pack(side="left", padx=(2, 6))
        self._button(nav, "", lambda: self.go_page(-1),
                     self._style("ghost_button", "Ghost.TButton"),
                     icon="left", tone="muted", size=16,
                     padding=(5, 4)).pack(side="left")
        self.var_page = tk.StringVar(value="1")
        self.page_entry = ttk.Entry(nav, textvariable=self.var_page, width=4,
                                    justify="center")
        self.page_entry.pack(side="left", padx=2)
        self.page_entry.bind("<Return>", lambda e: self._on_page_spin())
        self.page_entry.bind("<FocusOut>", lambda e: self._on_page_spin())
        self._button(nav, "", lambda: self.go_page(1),
                     self._style("ghost_button", "Ghost.TButton"),
                     icon="right", tone="muted", size=16,
                     padding=(5, 4)).pack(side="left")
        self.page_total_label = ttk.Label(
            nav, text="— / — 页",
            style=self._style("toolbar_muted", "Toolbar.Muted.TLabel"))
        self.page_total_label.pack(side="left", padx=(6, 0))

        self.btn_scan = self._button(bar, "自动划区", self.reanalyze,
                                     self._style("button", "TButton"),
                                     icon="scan")
        self.btn_scan.pack(side="left", padx=(8, 0))
        self._tooltip(self.btn_scan, "重新分析当前作业页的题目与答题区（Ctrl+D）",
                      disabled_hint="请先打开作业页（PDF / 图片）")
        self.btn_library = self._button(
            bar, "字库", self._open_fontlab,
            self._style("ghost_button", "Ghost.TButton"),
            icon="sliders", tone="muted", padding=(8, 4))
        self.btn_library.pack(side="left", padx=(6, 0))
        self._tooltip(self.btn_library, "字库：上传字体 / 补字 / 校准")
        self.btn_history = self._button(
            bar, "历史", self._dlg_history,
            self._style("ghost_button", "Ghost.TButton"),
            icon="history", tone="muted", padding=(8, 4))
        self.btn_history.pack(side="left", padx=(6, 0))
        self._tooltip(self.btn_history,
                      "做题历史：回看已生成的作业，或载入答案继续改")

        right = ttk.Frame(bar, style=self._style("toolbar", "Toolbar.TFrame"))
        right.pack(side="right")
        self._more_anchor = self._button(
            right, "", self._show_more_menu,
            self._style("ghost_button", "Ghost.TButton"),
            icon="dots", tone="muted", size=20, padding=(7, 4))
        self._more_anchor.pack(side="right", padx=(6, 0))
        self.btn_generate = self._button(
            right, "生成手写作答", self._generate_default,
            self._style("accent_button", "Accent.TButton"),
            icon="write", tone="on_accent")
        self.btn_generate.pack(side="right", padx=(6, 0))
        self.btn_ai = self._button(
            right, "AI 自动作答", self.ai_solve,
            self._style("button", "TButton"), icon="ai")
        self.btn_ai.pack(side="right")
        self._tooltip(self.btn_generate, "生成手写作答（只写有答案的题）",
                      disabled_hint="请先打开作业页并划出题目，再生成")
        self._tooltip(self.btn_ai, "AI 自动作答（需在「AI 设置」里配 Key）",
                      disabled_hint="请先打开作业页；AI 作答需要配好模型 Key")
        bar.bind("<Configure>", self._on_toolbar_configure, add="+")

    def _bind_shortcuts(self):
        """只补两条全局快捷键，让 tooltip 里写的东西真的有：
        Ctrl+O 打开作业页 / Ctrl+D 自动划区。不动既有按键与手势。
        """
        for seq, fn in (("<Control-o>", lambda e: self._dlg_open_source()),
                        ("<Control-O>", lambda e: self._dlg_open_source()),
                        ("<Control-d>", lambda e: self.reanalyze()),
                        ("<Control-D>", lambda e: self.reanalyze())):
            try:
                self.root.bind_all(seq, fn, add="+")
            except Exception:
                pass

    def _on_toolbar_configure(self, event):
        """窄窗口把次要按钮收成图标，保证 AI / 生成两个主按钮不被挤掉。"""
        if event.width < 600:
            return
        compact = event.width < 1460
        if compact == self._toolbar_compact:
            return
        self._toolbar_compact = compact
        for widget, full, short in (
                (self.btn_open_source, " 打开作业页", " 打开"),
                (self.btn_scan, " 自动划区", " 划区"),
                (self.btn_library, " 字库", ""),
                (getattr(self, "btn_history", None), " 历史", ""),
                (self.btn_ai, " AI 自动作答", " AI"),
                (self.btn_generate, " 生成手写作答", " 生成")):
            if widget is None:
                continue
            try:
                widget.configure(text=(full if not compact else short))
            except Exception:
                pass

    def _menu(self):
        fam = self.font_family or "Microsoft YaHei UI"
        return tk.Menu(self.root, tearoff=0, bd=0, relief="flat",
                       bg=self.pal.get("card", "#FFFCF4"),
                       fg=self.pal.get("text", "#322C24"),
                       activebackground=self.pal.get("accent_soft", "#DBEFEE"),
                       activeforeground=self.pal.get("accent", "#0C7F8B"),
                       disabledforeground=self.pal.get("faint", "#A99C86"),
                       font=(fam, 10))

    def _popup_menu(self, menu, widget):
        try:
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() + widget.winfo_height() + 2
            menu.tk_popup(x, y)
        except Exception:
            pass
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _show_more_menu(self):
        m = self._menu()
        m.add_command(label="打开答案 JSON…", command=self._dlg_open_answers)
        m.add_command(label="保存答案 JSON…", command=self._dlg_save_answers)
        m.add_separator()
        m.add_command(label="做题历史…", command=self._dlg_history)
        m.add_separator()
        m.add_command(label="预览当前页", command=self.preview_current_page)
        m.add_separator()
        m.add_command(label="手动划题（拖框新增）",
                      command=self._toggle_manual_from_menu)
        m.add_command(label="合并到上一题", command=self.merge_question_up)
        m.add_command(label="删除当前题", command=self.delete_question)
        m.add_command(label="本页合并为一题", command=self.one_question_per_page)
        m.add_command(label="另存为…", command=self._dlg_generate)
        m.add_separator()
        m.add_command(label="扫描件题号…", command=self._dlg_numbers)
        m.add_command(label="AI 设置…", command=self._dlg_ai_settings)
        m.add_separator()
        m.add_command(label="上传字体…", command=self._upload_font)
        m.add_command(label="字库工作台…", command=self._open_fontlab)
        m.add_separator()
        m.add_command(label="日志", command=self.toggle_log)
        m.add_command(label="快捷键与说明", command=self._show_help)
        self._popup_menu(m, self._more_anchor)

    def _show_help(self):
        messagebox.showinfo(
            "快捷键与手势",
            "左键拖框　　　重设当前题答题区（勾选「框选答题区」时）\n"
            "左键拖框　　　新增一题（勾选「手动划题」时）\n"
            "菜单「更多」　合并到上一题 / 删除当前题 / 本页合并为一题\n"
            "右键/中键拖动 平移预览\n"
            "Esc　　　　　 取消正在拖的框\n"
            "滚轮　　　　　以光标为中心缩放\n"
            "双击　　　　　适合窗口\n"
            "Ctrl+O　　　　打开作业页\n"
            "Ctrl+D　　　　自动划区（重新分析）\n"
            "答案框右键　　换行 / 取消换行（Ctrl+Enter 也是换行）\n"
            "更多菜单　　　做题历史（回看成品 / 载入续做）",
            parent=self.root)

    def _dlg_numbers(self):
        """扫描件题号：没 OCR 时手工给（逗号分隔）。"""
        top = tk.Toplevel(self.root)
        top.title("扫描件题号")
        top.transient(self.root)
        top.configure(bg=self.pal.get("bg", "#F6EDDD"))
        top.resizable(False, False)
        fam = self.font_family or "Microsoft YaHei UI"
        frame = ttk.Frame(top, padding=(16, 14))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="题号（逗号分隔，如 4.2.1,4.2.2）",
                  style=self._style("muted", "Muted.TLabel")).pack(anchor="w")
        ent = ttk.Entry(frame, textvariable=self.var_numbers, width=40)
        ent.pack(fill="x", pady=(6, 10))
        self.numbers_entry = ent
        row = ttk.Frame(frame)
        row.pack(fill="x")

        def ok():
            try:
                top.grab_release()
            except Exception:
                pass
            top.destroy()
            self.reanalyze()

        self._button(row, "识别", ok,
                     self._style("accent_button", "Accent.TButton"),
                     icon="scan", tone="on_accent").pack(side="right")
        self._button(row, "取消", lambda: top.destroy(),
                     self._style("button", "TButton")).pack(side="right",
                                                           padx=(0, 6))
        ent.bind("<Return>", lambda e: ok())
        top.bind("<Escape>", lambda e: top.destroy())
        try:
            top.grab_set()
            top.update_idletasks()
            x = self.root.winfo_rootx() + 80
            y = self.root.winfo_rooty() + 80
            top.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        ent.focus_set()

    # ------------------------------------------------------------ 浪花条
    def _build_wave(self, parent):
        self._wave = tk.Canvas(parent, height=8, bd=0, highlightthickness=0,
                               bg=self.pal.get("card", "#FFFFFF"))
        self._wave.pack(side="top", fill="x")
        self._wave.bind("<Configure>", lambda e: self._draw_wave())
        try:
            self.root.after(60, self._draw_wave)
        except Exception:
            pass

    def _draw_wave(self):
        c = getattr(self, "_wave", None)
        if c is None:
            return
        try:
            w = max(240, int(c.winfo_width()))
        except Exception:
            w = 240
        pal = self.pal
        try:
            c.delete("all")
            c.configure(bg=pal.get("card", "#FFFFFF"), bd=0,
                        highlightthickness=0)
            # 全界面唯一的一处渐变：顶栏下沿 2px 奶油橙细线（135° 的等效横向过渡）
            drew = False
            if _theme is not None and hasattr(_theme, "gradient_line"):
                try:
                    _theme.gradient_line(c, 0, 0, w, pal, height=2,
                                         tags=("gradline",))
                    drew = True
                except Exception:
                    drew = False
            if not drew:
                c.create_line(0, 1, w, 1, width=2,
                              fill=pal.get("accent", "#C97B4E"))
        except Exception:
            pass

    def _build_statusbar(self, parent):
        bar = ttk.Frame(parent, style=self._style("toolbar", "Toolbar.TFrame"),
                        padding=(12, 4))
        bar.pack(side="bottom", fill="x")
        self.status_label = ttk.Label(
            bar, text="未打开作业页", anchor="w",
            style=self._style("toolbar_muted", "Toolbar.Muted.TLabel"))
        self.status_label.pack(side="left", fill="x", expand=True)
        self.hint_label = None

    def _build_log(self, parent):
        wrap = ttk.Frame(parent, style=self._style("frame", "TFrame"))
        wrap.pack(side="bottom", fill="x", padx=8, pady=(3, 2))
        self._log_wrap = wrap
        head = ttk.Frame(wrap, style=self._style("toolbar", "Toolbar.TFrame"),
                         padding=(6, 0))
        head.pack(fill="x")
        self.log_btn = self._button(head, "日志", self.toggle_log,
                                    self._style("ghost_button", "Ghost.TButton"),
                                    icon="log", tone="muted")
        self.log_btn.pack(side="left")
        self.log_body = ttk.Frame(wrap, style=self._style("log", "TFrame"),
                                  padding=(8, 4))
        self.log_body.configure(height=120)
        self.log_body.pack_propagate(False)
        self.log_text = tk.Text(self.log_body, height=4, wrap="word",
                                state="disabled", relief="flat", bd=0)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(self.log_body, orient="vertical",
                           command=self.log_text.yview)
        sb.pack(side="left", fill="y")
        self.log_text.configure(yscrollcommand=sb.set)

    def toggle_log(self):
        if self._log_open:
            self.log_body.pack_forget()
            self._log_open = False
        else:
            self.log_body.pack(fill="x", pady=(2, 0))
            self._log_open = True

    def log(self, msg):
        try:
            stamp = datetime.now().strftime("%H:%M:%S")
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "[%s] %s\n" % (stamp, str(msg)))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    # ------------------------------------------------------------ 左右两栏
    def _make_beach(self, parent, height=132):
        """左侧底部原来有一条沙滩插画，属纯装饰，已按设计规范移除。"""
        return None

    def _build_left(self, parent):
        self._beach = self._make_beach(parent)
        if self._beach is not None:
            self._beach.pack(side="bottom", fill="x", pady=(4, 0))
        card = ttk.Labelframe(parent, text="题目列表",
                              style=self._style("card_box", "Card.TLabelframe"),
                              padding=(10, 8))
        card.pack(fill="both", expand=True, padx=(0, 4), pady=2)
        self.count_label = ttk.Label(
            card, text="0 题",
            style=self._style("card_muted", "Card.Muted.TLabel"))
        self.count_label.pack(anchor="e")
        self.qlist = _QuestionList(card, on_select=self._on_list_select,
                                   rows=6, dpi_scale=self._dpi,
                                   on_empty_action=self._dlg_open_source)
        self.qlist.pack(fill="both", expand=True, pady=(4, 0))
        self.left_card = card

    def _build_right(self, parent):
        # 横着分：左边预览（占满高度），右边答案编辑（固定宽，可拖）
        paned = ttk.PanedWindow(parent, orient="horizontal")
        paned.pack(fill="both", expand=True)
        self.right_paned = paned

        preview_card = ttk.Labelframe(
            paned, text="预览 · 第 — 页",
            style=self._style("card_box", "Card.TLabelframe"),
            padding=(8, 6))
        paned.add(preview_card, weight=1)
        self.preview_card = preview_card
        self._build_preview_toolbar(preview_card)
        self.canvas = tk.Canvas(preview_card, height=240,
                                bg=self.tk_tokens.get("canvas_bg")
                                or self.pal.get("canvas", "#D5E7E6"),
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._redraw_canvas())
        self.canvas.bind("<MouseWheel>", self._on_canvas_wheel)
        self.canvas.bind("<Button-4>",
                         lambda e: self._zoom_at(e.x, e.y, 1.15))
        self.canvas.bind("<Button-5>",
                         lambda e: self._zoom_at(e.x, e.y, 1.0 / 1.15))
        # 左键：勾选「框选答题区」时拖框，否则平移；右键/中键始终平移
        self.canvas.bind("<ButtonPress-1>", self._on_canvas_press)
        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)
        for _btn in (2, 3):
            self.canvas.bind("<ButtonPress-%d>" % _btn, self._on_pan_start)
            self.canvas.bind("<B%d-Motion>" % _btn, self._on_pan_move)
            self.canvas.bind("<ButtonRelease-%d>" % _btn,
                             lambda e: setattr(self, "_pan_last", None))
        self.canvas.bind("<Double-Button-1>", lambda e: self._zoom_fit())
        self.canvas.bind("<Escape>", self._on_cancel_select)
        self.canvas.configure(cursor="crosshair")

        editor_card = ttk.Labelframe(
            paned, text="答案编辑",
            style=self._style("card_box", "Card.TLabelframe"),
            padding=(10, 8))
        paned.add(editor_card, weight=0)
        self.editor_card = editor_card
        self._build_editor(editor_card)

    def _build_preview_toolbar(self, parent):
        bar = ttk.Frame(parent, style=self._style("card", "Card.TFrame"))
        bar.pack(side="top", fill="x", pady=(0, 4))
        self.var_live = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="实时叠加", variable=self.var_live,
                        command=self._on_live_toggle).pack(side="left")
        self.var_select = tk.BooleanVar(value=True)
        self.select_check = ttk.Checkbutton(
            bar, text="框选答题区", variable=self.var_select,
            command=self._on_select_toggle)
        self.select_check.pack(side="left", padx=(10, 0))
        self.var_manual = tk.BooleanVar(value=False)
        self.manual_check = ttk.Checkbutton(
            bar, text="手动划题", variable=self.var_manual,
            command=self._on_manual_toggle)
        self.manual_check.pack(side="left", padx=(10, 0))
        btn_refresh = self._button(
            bar, "", self._refresh_live_preview,
            self._style("ghost_button", "Ghost.TButton"),
            icon="refresh", tone="muted", size=15, padding=(7, 3))
        btn_refresh.pack(side="left", padx=(6, 8))
        self._tooltip(btn_refresh, "刷新实时预览")
        btn_minus = self._button(
            bar, "", lambda: self._zoom_step(1.0 / 1.25),
            self._style("ghost_button", "Ghost.TButton"),
            icon="minus", tone="muted", size=14, padding=(5, 3))
        btn_minus.pack(side="left")
        self._tooltip(btn_minus, "缩小")
        self.var_zoom = tk.StringVar(value="100%")
        ttk.Label(bar, textvariable=self.var_zoom, width=7, anchor="center",
                  style=self._style("card_label", "Card.TLabel")).pack(side="left")
        btn_plus = self._button(
            bar, "", lambda: self._zoom_step(1.25),
            self._style("ghost_button", "Ghost.TButton"),
            icon="plus", tone="muted", size=14, padding=(5, 3))
        btn_plus.pack(side="left")
        self._tooltip(btn_plus, "放大")
        btn_fit = self._button(bar, "", self._zoom_fit,
                               self._style("ghost_button", "Ghost.TButton"),
                               icon="fit", tone="muted", size=14,
                               padding=(7, 3))
        btn_fit.pack(side="left", padx=(4, 0))
        self._tooltip(btn_fit, "适合窗口")
        # 低调 chip：把「实时预览 / 未保存」从工具栏长文案收成小标签
        self.chip_live = ttk.Label(
            bar, text="● 实时", style=self._style("quiet_chip", "Quiet.Chip.TLabel"))
        self.chip_live.pack(side="right", padx=(6, 0))
        self._tooltip(self.chip_live, "实时叠加：编辑即预览，不落盘")
        self.chip_saved = ttk.Label(
            bar, text="已保存", style=self._style("quiet_chip", "Quiet.Chip.TLabel"))
        self.chip_saved.pack(side="right", padx=(6, 0))
        self._tooltip(self.chip_saved,
                      "有未保存的答案改动；点「生成手写作答」才会写文件")
        ttk.Label(bar, text="左键拖框 · 右键拖动 · 滚轮缩放",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="right", padx=(8, 2))
        self._sync_zoom_label()

    def _build_editor(self, parent):
        """右侧编辑区：三页签——作答 / 版面 / 输出。

        「作答」只留当前题、输入框和字号/对齐/笔色；笔色之外的新功能
        （纸张/材质/横向/空白页/答题区）收进「版面」，输出路径收进「输出」，
        输入框终于能占满高度。
        """
        self.editor_tabs = ttk.Notebook(parent)
        self.editor_tabs.pack(fill="both", expand=True)
        self.editor_tabs.bind("<<NotebookTabChanged>>",
                              lambda e: self._hide_tooltips(), add="+")

        # ---------------------------------------------------------- 作答
        tab_write = ttk.Frame(self.editor_tabs, padding=(9, 8))
        self._add_editor_tab(tab_write, "作答", "write")
        self.cur_label = ttk.Label(
            tab_write, text="当前题：—",
            style=self._style("card_muted", "Card.Muted.TLabel"))
        self.cur_label.pack(anchor="w", pady=(0, 3))

        text_row = ttk.Frame(tab_write,
                              style=self._style("card", "Card.TFrame"))
        text_row.pack(fill="both", expand=True, pady=(0, 6))
        self.text_editor = tk.Text(text_row, height=6, wrap="word",
                                   relief="flat", bd=0, highlightthickness=1,
                                   undo=True, pady=10, padx=12,
                                   spacing1=4, spacing3=8)
        self.text_editor.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(text_row, orient="vertical",
                           command=self.text_editor.yview)
        sb.pack(side="left", fill="y")
        self.text_editor.configure(yscrollcommand=sb.set)
        self.text_editor.bind("<<Modified>>", self._on_editor_modified)
        self.text_editor.bind("<FocusOut>", lambda e: self._commit_editor())
        self._build_wrap_menu()
        self.text_editor.bind("<Button-3>", self._on_editor_right_click)
        self.text_editor.bind("<Alt-Button-1>", lambda e: self._insert_wrap(True))
        self.text_editor.bind("<Control-Return>", lambda e: self._insert_wrap(True))
        self.text_editor.bind("<Delete>", self._on_editor_delete_key)

        style_row = ttk.Frame(tab_write,
                              style=self._style("card", "Card.TFrame"))
        style_row.pack(fill="x")
        ttk.Label(style_row, text="字号",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        self.var_size = tk.StringVar(value="%.1f" % DEFAULT_SIZE_PT)
        self.size_spin = ttk.Spinbox(style_row, textvariable=self.var_size,
                                     from_=8, to=30, increment=0.2, width=5,
                                     command=self._on_size_align_change)
        self.size_spin.pack(side="left", padx=(3, 12))
        self.size_spin.bind("<Return>", lambda e: self._on_size_align_change())
        self.size_spin.bind("<FocusOut>",
                            lambda e: self._on_size_align_change())
        ttk.Label(style_row, text="对齐",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        self.var_align = tk.StringVar(value="左对齐")
        self.align_box = ttk.Combobox(style_row, textvariable=self.var_align,
                                      values=["左对齐", "居中", "右对齐"],
                                      state="readonly", width=6)
        self.align_box.pack(side="left", padx=(3, 0))
        self.align_box.bind("<<ComboboxSelected>>",
                            lambda e: self._on_size_align_change())

        ink_row = ttk.Frame(tab_write, style=self._style("card", "Card.TFrame"))
        ink_row.pack(fill="x", pady=(7, 0))
        ttk.Label(ink_row, text="笔色",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        ink_chips = ttk.Frame(ink_row, style=self._style("card", "Card.TFrame"))
        ink_chips.pack(side="left", fill="x", expand=True, padx=(3, 0))
        self._ink_chips = {}
        for label, rgb in INK_PRESETS:
            # 规范：笔色改为低饱和小圆点 + 选中环，不用高饱和实心色块按钮
            b = _InkDot(ink_chips, rgb, label, self.font_family, self.pal,
                        self._on_ink_change)
            b.pack(side="left", padx=(0, 4))
            self._ink_chips[tuple(rgb)] = b

        # ---------------------------------------------------------- 设置
        tab_set = ttk.Frame(self.editor_tabs)
        self._add_editor_tab(tab_set, "设置", "sliders")
        sc = tk.Canvas(tab_set, highlightthickness=0, bd=0,
                       bg=self.pal.get("card", "#FFFCF4"))
        sbar = ttk.Scrollbar(tab_set, orient="vertical", command=sc.yview)
        sc.configure(yscrollcommand=sbar.set)
        sbar.pack(side="right", fill="y")
        sc.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(sc, padding=(10, 9),
                          style=self._style("card", "Card.TFrame"))
        win = sc.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: sc.configure(scrollregion=sc.bbox("all")))
        sc.bind("<Configure>",
                lambda e: sc.itemconfigure(win, width=e.width))

        def _wheel(ev):
            try:
                sc.yview_scroll(-2 if ev.delta > 0 else 2, "units")
            except Exception:
                pass

        for _w in (sc, inner):
            _w.bind("<MouseWheel>", _wheel)
        self._settings_scroll = sc

        # 字体 / 字库：只放两个图标按钮，说明走悬停
        sec_font = self._editor_section(inner, "字体与字库", "write")
        self.btn_upload = self._button(
            sec_font, "", self._upload_font,
            self._style("soft_button", "Soft.TButton"),
            icon="image", tone="muted", size=19, padding=(11, 7))
        self.btn_upload.pack(side="left")
        self._tooltip(self.btn_upload, "上传字体（TTF / OTF / TTC）")
        self.btn_fontlab = self._button(
            sec_font, "", self._open_fontlab,
            self._style("soft_button", "Soft.TButton"),
            icon="sliders", tone="brand", size=19, padding=(11, 7))
        self.btn_fontlab.pack(side="left", padx=(6, 0))
        self._tooltip(self.btn_fontlab,
                      "字库工作台：上传 / 补字 / 校准 / 生成")

        # 纸张 / 材质：左边控件，右边纸张预览
        sec_paper = self._editor_section(inner, "纸张与材质", "pdf")
        body = ttk.Frame(sec_paper, style=self._style("card", "Card.TFrame"))
        body.pack(fill="x")
        ctrl = ttk.Frame(body, style=self._style("card", "Card.TFrame"))
        ctrl.pack(side="left", fill="x", expand=True)
        paper_row = ttk.Frame(ctrl, style=self._style("card", "Card.TFrame"))
        paper_row.pack(fill="x")
        ttk.Label(paper_row, text="纸张",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        self.var_paper_size = tk.StringVar(value=PAPER_FOLLOW_LABEL)
        self.paper_size_box = ttk.Combobox(
            paper_row, textvariable=self.var_paper_size, state="readonly",
            width=9, values=([PAPER_FOLLOW_LABEL]
                             + [PM.paper_size_label(k)
                                for k in PM.PAPER_SIZE_ORDER]))
        self.paper_size_box.pack(side="left", padx=(3, 4))
        self.paper_size_box.bind("<<ComboboxSelected>>",
                                 lambda e: self._on_paper_style_change())
        self.var_paper_land = tk.BooleanVar(value=False)
        self.paper_land_check = ttk.Checkbutton(
            paper_row, text="横向", variable=self.var_paper_land,
            command=self._on_paper_style_change)
        self.paper_land_check.pack(side="left")

        mat_row = ttk.Frame(ctrl, style=self._style("card", "Card.TFrame"))
        mat_row.pack(fill="x", pady=(5, 0))
        ttk.Label(mat_row, text="材质",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        mat_chips = ttk.Frame(mat_row, style=self._style("card", "Card.TFrame"))
        mat_chips.pack(side="left", fill="x", expand=True, padx=(3, 0))
        self._paper_chips = {}
        for i, key in enumerate(PM.PAPER_MATERIAL_ORDER):
            spec = PM.PAPER_MATERIALS[key]
            b = tk.Button(mat_chips, text=spec["label"], bd=0, relief="flat",
                          cursor="hand2", padx=2, pady=3,
                          font=(self.font_family, 9), bg=_hex(spec["base"]),
                          fg=_contrast_fg(spec["base"]),
                          activebackground=_hex(spec["base"]),
                          activeforeground=_contrast_fg(spec["base"]),
                          highlightthickness=1,
                          highlightbackground=self.pal.get("border", "#E7D9C2"),
                          command=lambda k=key: self._on_paper_material(k))
            b.grid(row=i // 2, column=i % 2, sticky="ew",
                   padx=(0 if i % 2 == 0 else 3, 0), pady=(0, 3))
            self._paper_chips[key] = b
        for col in range(2):
            mat_chips.columnconfigure(col, weight=1)
        mode_row = ttk.Frame(ctrl, style=self._style("card", "Card.TFrame"))
        mode_row.pack(fill="x", pady=(4, 0))
        self.var_blank = tk.BooleanVar(value=False)
        ttk.Checkbutton(mode_row, text="答案写到新空白页",
                        variable=self.var_blank,
                        command=self._on_answer_mode_change).pack(side="left")

        prev = ttk.Frame(body, style=self._style("card", "Card.TFrame"))
        prev.pack(side="right", padx=(8, 0))
        self._paper_prev = tk.Canvas(
            prev, width=88, height=146, highlightthickness=0, bd=0,
            bg=self.pal.get("card", "#FFFCF4"))
        self._paper_prev.pack()
        self.paper_note = ttk.Label(
            prev, text="", wraplength=88, anchor="center", justify="center",
            style=self._style("card_muted", "Card.Muted.TLabel"))
        self.paper_note.pack(fill="x")

        # 作答位置
        sec_pos = self._editor_section(inner, "作答位置", "fit")
        rect_grid = ttk.Frame(sec_pos, style=self._style("card", "Card.TFrame"))
        rect_grid.pack(fill="x")
        self.var_rect = [tk.StringVar(value="") for _ in range(4)]
        for i, name in enumerate(("x0", "y0", "x1", "y1")):
            ttk.Label(rect_grid, text=name,
                      style=self._style("card_muted", "Card.Muted.TLabel")
                      ).grid(row=0, column=i, sticky="w",
                             padx=(0 if i == 0 else 3, 0))
            e = ttk.Entry(rect_grid, textvariable=self.var_rect[i], width=5)
            e.grid(row=1, column=i, sticky="w",
                   padx=(0 if i == 0 else 3, 0), pady=(1, 0))
            e.bind("<Return>", lambda ev: self._apply_rect())
        self.btn_apply = self._button(
            rect_grid, "", self._apply_rect,
            self._style("soft_button", "Soft.TButton"),
            icon="check", tone="brand", size=16, padding=(8, 6))
        self.btn_apply.grid(row=1, column=4, sticky="w", padx=(8, 0))
        self._tooltip(self.btn_apply, "把这四个数值应用到当前题")
        ttk.Label(sec_pos, text="在预览页上左键拖框即可重设当前题答题区",
                  style=self._style("card_muted", "Card.Muted.TLabel"),
                  wraplength=230).pack(anchor="w", pady=(5, 0))

        # 输出
        sec_out = self._editor_section(inner, "输出", "out")
        dir_row = ttk.Frame(sec_out, style=self._style("card", "Card.TFrame"))
        dir_row.pack(fill="x")
        self.var_outdir = tk.StringVar(value=OUT_DIR)
        ttk.Entry(dir_row, textvariable=self.var_outdir).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_dir = self._button(
            dir_row, "", self._dlg_choose_outdir,
            self._style("soft_button", "Soft.TButton"),
            icon="open", tone="muted", size=15, padding=(6, 5))
        self.btn_dir.pack(side="left", padx=(0, 3))
        self._tooltip(self.btn_dir, "选择输出目录")
        self.btn_open = self._button(
            dir_row, "", self._open_outdir,
            self._style("soft_button", "Soft.TButton"),
            icon="out", tone="muted", size=15, padding=(6, 5))
        self.btn_open.pack(side="left")
        self._tooltip(self.btn_open, "在资源管理器中打开输出目录")
        name_row = ttk.Frame(sec_out, style=self._style("card", "Card.TFrame"))
        name_row.pack(fill="x", pady=(7, 0))
        self.var_outname = tk.StringVar(value=self._stamped_name())
        name_entry = ttk.Entry(name_row, textvariable=self.var_outname)
        name_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        name_entry.bind("<KeyRelease>",
                        lambda e: setattr(self, "_outname_custom", True))
        self.btn_reset = self._button(
            name_row, "", self._reset_outname,
            self._style("soft_button", "Soft.TButton"),
            icon="refresh", tone="muted", size=14, padding=(6, 5))
        self.btn_reset.pack(side="left")
        self._tooltip(self.btn_reset, "恢复默认文件名")

        fmt_row = ttk.Frame(sec_out, style=self._style("card", "Card.TFrame"))
        fmt_row.pack(fill="x", pady=(7, 0))
        ttk.Label(fmt_row, text="格式",
                  style=self._style("card_muted", "Card.Muted.TLabel")
                  ).pack(side="left")
        self.var_outfmt = tk.StringVar(value="PDF")
        self.outfmt_box = ttk.Combobox(
            fmt_row, textvariable=self.var_outfmt, state="readonly",
            width=9, values=["PDF", "图片 PNG"])
        self.outfmt_box.pack(side="left", padx=(3, 0))
        self.outfmt_box.bind("<<ComboboxSelected>>",
                             lambda e: self._on_out_format_change())
        self.outfmt_note = ttk.Label(
            sec_out, text="", wraplength=320,
            style=self._style("card_muted", "Card.Muted.TLabel"))
        self.outfmt_note.pack(anchor="w", pady=(3, 0))

        self._update_style_chips()
        self._sync_paper_controls()
        self._update_out_stats()
        self._draw_paper_preview()

    def _tooltip(self, widget, text, delay=380, disabled_hint=None):
        """鼠标悬停 0.38 秒在按钮下方弹一条小提示（图标按钮靠它说明）。

        `disabled_hint`：控件置灰时改说「为什么不能用 + 怎么解开」，
        而不是只让按钮变灰（对应需求的"禁用态解释"）。
        """
        state = {"after": None, "tip": None}

        def hide(_event=None):
            if state["after"] is not None:
                try:
                    widget.after_cancel(state["after"])
                except Exception:
                    pass
                state["after"] = None
            if state["tip"] is not None:
                try:
                    state["tip"].destroy()
                except Exception:
                    pass
                state["tip"] = None

        def _current_text():
            if disabled_hint:
                try:
                    if str(widget.cget("state")) == "disabled":
                        return disabled_hint, self.pal.get(
                            "warn", "#C9A227")
                except Exception:
                    pass
            return text, self.pal.get("text", "#322C24")

        def show():
            state["after"] = None
            if state["tip"] is not None:
                return
            body, bg = _current_text()
            try:
                x = widget.winfo_rootx() + widget.winfo_width() // 2
                y = widget.winfo_rooty() + widget.winfo_height() + 6
            except Exception:
                return
            try:
                tip = tk.Toplevel(widget)
                tip.wm_overrideredirect(True)
                tip.attributes("-topmost", True)
                fnt = (self.font_family, 9)
                try:
                    import tkinter.font as tkfont
                    f = tkfont.Font(font=fnt)
                    tw_px = f.measure(body)
                    th_px = f.metrics("linespace")
                except Exception:
                    tw_px, th_px = len(body) * 12, 15
                padx, pady, r = 9, 4, 6
                w, h = tw_px + padx * 2, th_px + pady * 2
                cv = tk.Canvas(tip, width=w, height=h, bd=0,
                               highlightthickness=0,
                               bg=self.pal.get("bg", "#FBF9F6"))
                cv.pack()
                _round_rect(cv, 0.5, 0.5, w - 0.5, h - 0.5, r,
                            fill=bg, outline="")
                cv.create_text(w / 2.0, h / 2.0, text=body,
                               fill=self.pal.get("card", "#FFFFFF"),
                               font=fnt)
                tip.update_idletasks()
                tip.geometry("+%d+%d" % (max(0, x - w // 2), y))
                state["tip"] = tip
            except Exception:
                state["tip"] = None

        def enter(_event=None):
            hide()
            try:
                state["after"] = widget.after(delay, show)
            except Exception:
                state["after"] = None

        widget.bind("<Enter>", enter, add="+")
        widget.bind("<Leave>", hide, add="+")
        widget.bind("<ButtonPress>", hide, add="+")
        if not hasattr(self, "_tooltip_hiders"):
            self._tooltip_hiders = []
        self._tooltip_hiders.append(hide)
        return widget

    def _hide_tooltips(self):
        for hide in list(getattr(self, "_tooltip_hiders", [])):
            try:
                hide()
            except Exception:
                pass

    def _editor_section(self, parent, title, icon_name):
        """带图标标题和分隔线的设置分组。"""
        holder = ttk.Frame(parent, style=self._style("card", "Card.TFrame"))
        holder.pack(fill="x", pady=(0, 13))
        head = ttk.Frame(holder, style=self._style("card", "Card.TFrame"))
        head.pack(fill="x")
        icon = self._icon(icon_name, 15, "accent")
        if icon is not None:
            lab = tk.Label(head, image=icon, bd=0,
                           bg=self.pal.get("card", "#FFFCF4"))
            lab.image = icon
            lab.pack(side="left", padx=(0, 4))
        tk.Label(head, text=title, bd=0, anchor="w",
                 bg=self.pal.get("card", "#FFFCF4"),
                 fg=self.pal.get("text", "#322C24"),
                 font=(self.font_family, 10, "bold")).pack(side="left")
        ttk.Separator(holder, orient="horizontal").pack(fill="x",
                                                        pady=(4, 6))
        body = ttk.Frame(holder, style=self._style("card", "Card.TFrame"))
        body.pack(fill="x")
        return body

    def _draw_paper_preview(self):
        """版面页签右侧的小纸张：材质颜色 + 比例 + 一行说明。"""
        c = getattr(self, "_paper_prev", None)
        if c is None:
            return
        try:
            c.delete("all")
            W = int(c.cget("width"))
            H = int(c.cget("height"))
            card = self.pal.get("card", "#FFFCF4")
            c.configure(bg=card)
            blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
            land = bool(self.var_paper_land.get()) and self.paper_size != "auto"
            spec = PM.PAPER_MATERIALS.get(self.paper_kind, {})
            base = _hex(spec.get("base", (255, 253, 248)))
            if not blank:
                base = card
            maxw, maxh = W - 18, H - 30
            if land:
                pw = maxw
                ph = pw / 1.414
                if ph > maxh:
                    ph = maxh
                    pw = ph * 1.414
            else:
                ph = maxh
                pw = ph * 0.707
                if pw > maxw:
                    pw = maxw
                    ph = pw / 0.707
            x0 = (W - pw) / 2.0
            y0 = 12
            c.create_rectangle(x0, y0, x0 + pw, y0 + ph, fill=base,
                               outline=self.pal.get("border", "#E7D9C2"))
            ink = self.pal.get("faint", "#A99C86")
            for i in range(4):
                yy = y0 + 12 + i * 10
                if yy > y0 + ph - 10:
                    break
                c.create_line(x0 + 7, yy, x0 + pw - 9, yy, fill=ink)
        except Exception:
            pass

    def _update_out_stats(self):
        try:
            pages = len(self.spec.get("pages") or []) if self.spec else 0
            self.stat_pages.set(str(pages) if pages else "—")
            self.stat_questions.set(str(len(self.questions))
                                    if self.questions else "—")
            self.stat_filled.set(str(self._filled_count()))
            if hasattr(self, "var_cta"):
                self.var_cta.set("%s 页 · %s 题 · 已填 %s" % (
                    self.stat_pages.get(), self.stat_questions.get(),
                    self.stat_filled.get()))
        except Exception:
            pass

    def _add_editor_tab(self, frame, label, icon_name):
        kw = {"text": "  " + label, "compound": "left"}
        icon = self._icon(icon_name, 16, "accent")
        if icon is not None:
            kw["image"] = icon
        self.editor_tabs.add(frame, **kw)

    def _upload_font(self):
        """从答题界面直接上传现成字体文件（TTF/OTF/TTC）。"""
        try:
            import fontlab_gui
        except Exception as exc:
            self._warn("字库模块不可用，无法上传字体：%r" % (exc,))
            return
        try:
            fontlab_gui.import_dialog(self.root, on_done=self._on_font_imported)
        except Exception as exc:
            self._warn("上传字体打不开：%r" % (exc,))

    def _on_font_imported(self):
        try:
            self.log("字体已导入；新字库会出现在「我的字库」里。")
            self._hint("字体已导入")
        except Exception:
            pass

    def _open_fontlab(self):
        try:
            import fontlab_gui
            fontlab_gui.open_window(self.root)
        except Exception as exc:
            self._warn("字库工作台打不开：%r" % (exc,))

    def _open_outdir(self):
        target, err = self._ensure_outdir()
        if err:
            self._warn("找不到可用的输出目录：\n%s\n\n%s\n\n"
                       "请点输出目录旁的文件夹按钮重新选一个位置。"
                       % (target, err))
            return
        first_err = None
        try:
            os.startfile(target)
            return
        except Exception as exc:
            # 部分 Windows / 受限令牌下 ShellExecute 打开文件夹会报
            # PermissionError(13)；直接起 explorer.exe 通常仍然可用。
            first_err = exc
            self.log("[warning] os.startfile 打不开目录：%r" % (exc,))
        norm = os.path.normpath(target)
        for args in (["explorer.exe", norm],
                     ["explorer.exe", "/select,", norm]):
            try:
                subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                self.log("已用 explorer.exe 打开输出目录：%s" % target)
                return
            except Exception as exc:
                first_err = exc
        copied = False
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(target)
            copied = True
        except Exception:
            pass
        self._warn("打不开输出目录：\n%s\n\n%s\n\n%s"
                   % (target,
                      "%s: %s" % (type(first_err).__name__, first_err),
                      "路径已复制到剪贴板，可粘贴到资源管理器地址栏打开。"
                      if copied else "请手动在资源管理器里打开这个路径。"))

    def _collapsible(self, parent, title, open=False):
        """卡片内可折叠小节；返回内容容器。"""
        holder = ttk.Frame(parent, style=self._style("card", "Card.TFrame"))
        holder.pack(fill="x", pady=(6, 0))
        body = ttk.Frame(holder, style=self._style("card", "Card.TFrame"))
        state = {"open": bool(open)}

        def paint():
            try:
                btn.configure(text=("▾  " if state["open"] else "▸  ") + title)
            except Exception:
                pass

        def toggle():
            state["open"] = not state["open"]
            if state["open"]:
                body.pack(fill="x", pady=(4, 0))
            else:
                body.pack_forget()
            paint()

        btn = ttk.Button(holder, text=title, style="Section.TButton", width=0,
                         command=toggle)
        btn.pack(fill="x")
        if state["open"]:
            body.pack(fill="x", pady=(4, 0))
        paint()
        return body

    def _apply_widget_colors(self):
        pal = self.pal
        tk_tokens = self.tk_tokens
        if self._beach is not None:
            try:
                self._beach.set_palette(pal)
            except Exception:
                pass
        try:
            self._refresh_icons()
        except Exception:
            pass
        try:
            self.root.configure(bg=pal.get("bg", "#F7F8FA"))
        except Exception:
            pass
        try:
            self.canvas.configure(bg=tk_tokens.get("canvas_bg")
                                  or pal.get("canvas", "#E9EBF2"))
        except Exception:
            pass
        try:
            # 答案编辑区用藕粉 tint 分区（同屏第 2 种 tint，按需求「答案编辑」用色）
            self.text_editor.configure(
                bg=pal.get("tint_rose") or pal.get("card", "#FFFFFF"),
                fg=pal.get("paper_ink") or pal.get("text", "#3A322C"),
                insertbackground=pal.get("text", "#3A322C"),
                selectbackground=tk_tokens.get("select_bg") or pal.get("selection"),
                selectforeground=tk_tokens.get("select_fg") or pal.get("on_accent"),
                relief="flat", bd=0, highlightthickness=1,
                highlightbackground=pal.get("border", "#EDE5DA"),
                highlightcolor=pal.get("accent", "#C97B4E"))
            # 焦点光圈：1px 中性边 → 2px 主色（Tk Text 没有 ring，用加粗边框等效）
            if not getattr(self, "_editor_focus_bound", False):
                self._editor_focus_bound = True

                def _ed_focus_in(_e=None):
                    try:
                        self.text_editor.configure(
                            highlightthickness=2,
                            highlightbackground=self.pal.get("accent",
                                                              "#C97B4E"),
                            highlightcolor=self.pal.get("accent", "#C97B4E"))
                    except Exception:
                        pass

                def _ed_focus_out(_e=None):
                    try:
                        self.text_editor.configure(
                            highlightthickness=1,
                            highlightbackground=self.pal.get("border",
                                                              "#EDE5DA"))
                    except Exception:
                        pass

                self.text_editor.bind("<FocusIn>", _ed_focus_in, add="+")
                self.text_editor.bind("<FocusOut>", _ed_focus_out, add="+")
        except Exception:
            pass
        try:
            self.log_text.configure(
                bg=tk_tokens.get("log_text_bg") or pal.get("log", "#FFFFFF"),
                fg=pal.get("text", "#1F2430"),
                insertbackground=pal.get("text", "#1F2430"))
        except Exception:
            pass
        try:
            self.qlist.set_palette(pal, self.font_family)
        except Exception:
            pass

    # ------------------------------------------------------------ 状态
    def _selected_question(self):
        if self.current is None:
            return None
        if 0 <= self.current < len(self.questions):
            return self.questions[self.current]
        return None

    def _filled_count(self):
        return sum(1 for q in self.questions
                   if (self.answers.get(q.get("id")) or "").strip())

    def _update_status(self):
        try:
            self._update_out_stats()
        except Exception:
            pass
        parts = []
        if self.source:
            parts.append(os.path.basename(self.source))
        if self.spec:
            pages = self.spec.get("pages") or []
            parts.append("第 %d/%d 页" % (self.page + 1, max(1, len(pages))))
            parts.append("%d 题" % len(self.questions))
            parts.append("已填 %d 题" % self._filled_count())
            if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
                parts.append("空白页作答")
        else:
            parts.append("未打开作业页")
        try:
            self.status_label.configure(text=" · ".join(parts))
        except Exception:
            pass
        try:
            self.count_label.configure(text="%d 题" % len(self.questions))
        except Exception:
            pass
        try:
            self.page_total_label.configure(
                text=("%d / %d 页" % (self.page + 1,
                                      max(1, len(self.spec.get("pages") or []))
                                      ) if self.spec else "— / — 页"))
        except Exception:
            pass
        try:
            self.var_page.set(str(self.page + 1) if self.spec else "1")
        except Exception:
            pass
        try:
            if self.spec:
                total = max(1, len(self.spec.get("pages") or []))
                blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
                if self.generated_mode and self.generated_kind == "png":
                    title = "生成预览 · 图片（%d 张，第 1 张）" % max(
                        1, len(self.generated_paths))
                elif self.generated_mode and blank:
                    title = ("生成预览 · 输出第 %d 页（空白答题页）"
                             % (int(getattr(self, "_generated_page", 0)) + 1))
                elif self.generated_mode:
                    title = "生成预览 · 第 %d 页" % (self.page + 1)
                elif blank and self.page in self._live_cache:
                    title = ("实时预览 · 第 %d 页的空白答题页（答案已叠加，未保存）"
                             % (self.page + 1))
                elif (self.live_preview_on
                      and self.page in self._live_cache):
                    title = ("实时预览 · 第 %d/%d 页（答案已叠加，未保存）"
                             % (self.page + 1, total))
                else:
                    title = "预览 · 第 %d/%d 页" % (self.page + 1, total)
                self.preview_card.configure(text=title)
            else:
                self.preview_card.configure(text="预览")
        except Exception:
            pass

    def _update_page_controls(self):
        try:
            self.page_entry.configure(state="normal" if self.spec else "disabled")
            if getattr(self, "numbers_entry", None) is not None:
                self.numbers_entry.configure(state="normal")
        except Exception:
            pass
        self._sync_select_control()

    def _sync_select_control(self):
        """空白答题页 / 未打开作业时，框选开关置灰（原页答题区不参与排版）。"""
        try:
            disabled = (not self.spec
                        or self._answer_mode() == worksheet.ANSWER_MODE_BLANK)
            self.select_check.configure(
                state="disabled" if disabled else "normal")
        except Exception:
            pass

    def _set_busy(self, busy, text="", busy_btn=None):
        """忙态：按钮转加载态（文案变「生成中…」+ 禁用防重复点击），结束恢复。"""
        self._busy = bool(busy)
        labels = {"btn_generate": "生成中…", "btn_ai": "作答中…"}
        for attr in ("btn_generate", "btn_ai"):
            w = getattr(self, attr, None)
            if w is None:
                continue
            try:
                if busy and (busy_btn is None or attr == busy_btn):
                    if not hasattr(self, "_busy_label_saved"):
                        self._busy_label_saved = {}
                    self._busy_label_saved.setdefault(attr, w.cget("text"))
                    w.configure(state="disabled", text=labels.get(attr, "处理中…"))
                elif not busy:
                    saved = getattr(self, "_busy_label_saved", {})
                    w.configure(state="normal",
                                text=saved.get(attr, w.cget("text")))
                else:
                    w.configure(state="disabled")
            except Exception:
                pass
        if not busy:
            try:
                self._busy_label_saved = {}
            except Exception:
                pass
            self._spin_stop()
        elif busy_btn is not None:
            self._spin_start(busy_btn, labels.get(busy_btn, "处理中").rstrip("…"))
        if text:
            try:
                self.status_label.configure(text=text)
                self.root.update_idletasks()
            except Exception:
                pass

    # 忙态转圈：ttk 没有 CSS 动画，这里给按钮文案换 braille 帧当旋转指示
    _SPIN_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def _spin_start(self, attr, base=None):
        self._spin_stop()
        self._spin_attr = attr
        self._spin_base = base
        self._spin_i = 0
        self._spin_tick()

    def _spin_stop(self):
        after = getattr(self, "_spin_after", None)
        if after:
            try:
                self.root.after_cancel(after)
            except Exception:
                pass
        self._spin_after = None
        self._spin_attr = None

    def _spin_tick(self):
        attr = getattr(self, "_spin_attr", None)
        w = getattr(self, attr, None) if attr else None
        if w is None or not self._busy:
            self._spin_after = None
            return
        frames = self._SPIN_FRAMES
        base = getattr(self, "_spin_base", None) or "处理中"
        # 只改末尾一个字符，宽度变化最小（ttk 没有 CSS 动画，用 braille 帧当旋转指示）
        text = base.rstrip("…").rstrip()
        i = getattr(self, "_spin_i", 0)
        try:
            w.configure(text="%s %s" % (text, frames[i % len(frames)]))
        except Exception:
            pass
        self._spin_i = i + 1
        try:
            self._spin_after = self.root.after(120, self._spin_tick)
        except Exception:
            self._spin_after = None

    # ------------------------------------------------------------ 打开 / 分析
    def _warn(self, msg, title="提示"):
        self.log(msg)
        try:
            if self.root.winfo_ismapped():
                messagebox.showwarning(title, msg, parent=self.root)
        except Exception:
            pass

    def _hint(self, msg, log=False, ttl_ms=4500):
        """轻提示：写状态栏，不弹窗（鼠标操作频繁，弹窗会打断）。"""
        if log:
            self.log(msg)
        try:
            self.status_label.configure(text=msg)
        except Exception:
            return
        try:
            if getattr(self, "_hint_after", None) is not None:
                self.root.after_cancel(self._hint_after)
        except Exception:
            pass
        try:
            self._hint_after = self.root.after(int(ttl_ms),
                                               self._update_status)
        except Exception:
            self._hint_after = None

    def _parse_numbers(self):
        raw = (self.var_numbers.get() or "")
        raw = raw.replace("，", ",")
        parts = [p.strip() for p in re.split(r"[,，;；\s]+", raw) if p.strip()]
        return parts or None

    def load_source(self, path, numbers=None, page="all"):
        """打开作业页并 analyze（只划区显示，不渲染、不写文件）。"""
        path = os.path.abspath(os.path.expanduser(os.path.expandvars(str(path))))
        if not os.path.exists(path):
            self._warn("文件不存在：%s" % path)
            return False
        if numbers is None:
            numbers = self._parse_numbers()
        else:
            try:
                raw = (numbers if isinstance(numbers, str)
                       else ",".join(str(x) for x in numbers))
                self.var_numbers.set(raw)
            except Exception:
                pass
            if isinstance(numbers, str):
                numbers = [p.strip() for p in re.split(r"[,，;；\s]+", numbers)
                           if p.strip()] or None
        self._set_busy(True, "正在分析版面：%s …" % os.path.basename(path))
        try:
            spec = worksheet.analyze(path, page=page, numbers=numbers)
        except Exception:
            tb = traceback.format_exc()
            self._warn("分析失败：\n" + tb)
            self._set_busy(False)
            self._update_status()
            return False
        total = sum(len(pg.get("questions") or [])
                    for pg in (spec.get("pages") or []))
        if total == 0:
            self._warn("没有识别到题目：可以试试「自动划区」并填写题号，"
                       "或确认页面是作业/试卷。")
            self._set_busy(False)
            return False
        self.source = path
        self.spec = spec
        self.questions = worksheet.questions_brief(spec)
        self._full_by_id = {}
        for pg in spec.get("pages") or []:
            for q in pg.get("questions") or []:
                self._full_by_id[str(q.get("id"))] = q
        self.answers = {}
        self.sizes = {}
        self.aligns = {}
        self._ai_used = False
        # 换了作业就不能复用上一份的答案缓存（题号会撞车）
        self._ai_cache = {}
        self._token_answer = None
        self.generated_path = None
        self.generated_paths = []
        self.generated_kind = None
        self.preview_png_path = None
        self.generated_mode = False
        self._generated_img = None
        self._generated_page = 0
        self._page_cache = {}
        self._cancel_selection()
        self._invalidate_live()
        if not getattr(self, "_outname_custom", False):
            try:
                self.var_outname.set(self._stamped_name())
            except Exception:
                pass
        self.page = 0
        self.current = 0 if self.questions else None
        self._rebuild_question_views()
        self._sync_editor_from_current()
        self._update_status()
        self._update_page_controls()
        self._redraw_canvas()
        self.log("已分析：%s（%d 页 %d 题）；尚未渲染、未写任何文件。"
                 % (os.path.basename(path), len(spec.get("pages") or []), total))
        for w in (spec.get("warnings") or [])[:12]:
            self.log("[warning] " + str(w))
        self._set_busy(False)
        self._update_status()
        return True

    def reanalyze(self):
        """重新 analyze 当前文件（可改题号后重跑），尽量保留已填答案。"""
        if not self.source:
            self._warn("还没有打开作业页")
            return False
        old = []
        was_ai = self._ai_used
        for q in self.questions:
            text = self.answers.get(q.get("id"))
            if text is not None:
                old.append((str(q.get("number") or ""), text))
        ok = self.load_source(self.source, numbers=self._parse_numbers(),
                              page="all")
        if not ok:
            return False
        # 按题号把旧答案映射回新题（题号一致才保留）
        if old:
            by_num = {}
            for num, text in old:
                by_num.setdefault(num, text)
            restored = 0
            for q in self.questions:
                num = str(q.get("number") or "")
                if num in by_num and (by_num[num] or "").strip():
                    self.answers[str(q.get("id"))] = by_num[num]
                    restored += 1
            if restored and was_ai:
                self._ai_used = True
            self._sync_editor_from_current()
            self._rebuild_question_views()
            self._update_status()
            self._schedule_live_preview(True, 80)
            self.log("重新划区完成，按题号保留 %d 条已填答案。" % restored)
        return True

    def _dlg_open_source(self):
        try:
            path = filedialog.askopenfilename(
                parent=self.root, title="选择作业页（PDF / 图片）",
                filetypes=[("作业页", "*.pdf *.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"),
                           ("PDF", "*.pdf"), ("图片", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"),
                           ("所有文件", "*.*")])
        except Exception:
            return
        if path:
            self.load_source(path)

    def _on_page_spin(self):
        if not self.spec:
            return
        try:
            idx = int(self.var_page.get()) - 1
        except Exception:
            return
        self._goto_page(idx)

    def go_page(self, delta):
        self._goto_page(self.page + int(delta))

    def _goto_page(self, idx):
        pages = (self.spec or {}).get("pages") or []
        if not pages:
            return
        idx = max(0, min(int(idx), len(pages) - 1))
        self._cancel_selection()
        self.page = idx
        self.generated_mode = False
        self._generated_img = None
        self._redraw_canvas()
        self._update_status()
        self._schedule_live_preview()

    # ------------------------------------------------------------ 题目列表 / 编辑
    def _rebuild_question_views(self):
        items = []
        for q in self.questions:
            num = str(q.get("number") or q.get("id") or "?")
            text = (q.get("text") or "").strip()
            if text:
                summary = re.sub(r"\s+", " ", text)
                title = "%s  %s" % (num, summary)
            else:
                title = "%s  （扫描件，无文字层）" % num
            conf = q.get("confidence")
            sub = "第 %d 页 · 答题区 %d 行" % (
                int(q.get("page", 0)) + 1, int(q.get("answer_lines") or 0))
            if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
                sub = "第 %d 页 · 空白答题页" % (int(q.get("page", 0)) + 1)
            # 只在置信度偏低时提醒，别每条都挂一排数字
            try:
                if conf is not None and float(conf) < 0.8:
                    sub += " · 置信度 %.0f%%" % (100.0 * float(conf))
            except Exception:
                pass
            items.append((title, sub))
        try:
            self.qlist.set_items(items, selected=self.current)
        except Exception:
            pass

    def _on_list_select(self, idx):
        if idx is None:
            return
        if idx == self.current:
            return
        self._commit_editor()
        self.select_question(idx)

    def select_question(self, idx):
        if not (0 <= int(idx) < len(self.questions)):
            return
        self._commit_editor()
        self._cancel_selection()
        self.current = int(idx)
        q = self.questions[self.current]
        self.page = int(q.get("page") or 0)
        self.generated_mode = False
        self._generated_img = None
        try:
            self.qlist.select(self.current)
        except Exception:
            pass
        self._sync_editor_from_current()
        self._redraw_canvas()
        self._update_status()
        self._schedule_live_preview()

    def set_answer(self, text, commit=True):
        """程序化写入当前题答案（测试/外部调用）。"""
        q = self._selected_question()
        if q is None:
            return False
        qid = str(q.get("id"))
        if (text or "").strip():
            self.answers[qid] = text
        else:
            self.answers.pop(qid, None)
        if commit:
            self._syncing_editor = True
            try:
                self.text_editor.delete("1.0", "end")
                self.text_editor.insert("1.0", text or "")
                self.text_editor.edit_modified(False)
            finally:
                self._syncing_editor = False
        self._update_status()
        self._schedule_live_preview(True, 60)
        return True

    # ---- 手动换行：右键菜单里由用户决定在哪断行 ---------------------------
    # 自动换行（hwrender 的 DP）保持不变；这里只是在答案文本里插入断行标记，
    # 渲染时 HARD/SOFT_BREAK 会被 wrap 当成强制断点，其余照旧走自动逻辑。
    def _build_wrap_menu(self):
        m = tk.Menu(self.text_editor, tearoff=0, font=(self.font_family, 9))
        m.add_command(label="在此处换行\tCtrl+Enter",
                      command=lambda: self._insert_wrap(True))
        m.add_command(label="取消此处换行\tDelete",
                      command=self._remove_wrap_here)
        self._wrap_menu = m

    def _on_editor_right_click(self, event):
        try:
            self.text_editor.mark_set("insert", "@%d,%d" % (event.x, event.y))
        except Exception:
            pass
        try:
            self._wrap_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self._wrap_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _insert_wrap(self, hard=True):
        try:
            mark = _WRAP_HARD_GLYPH if hard else _WRAP_SOFT_GLYPH
            ins = self.text_editor.index("insert")
            # 已经是换行就替换类型，不叠加
            ch = self.text_editor.get(ins, "%s+1c" % ins)
            if ch in (_WRAP_SOFT_GLYPH, _WRAP_HARD_GLYPH):
                self.text_editor.delete(ins, "%s+1c" % ins)
            self.text_editor.insert(ins, mark)
            self.text_editor.mark_set("insert", "%s+1c" % ins)
            self.text_editor.see(ins)
            self._retag_wraps()
            self._commit_editor()
            self._run_live_preview_now()
            self._toast("已在此处换行 · 预览已更新", kind="success", ms=1800)
            self.log("已在光标处插入手动换行（硬换行，渲染时必定另起一行）")
        except Exception:
            pass
        return "break"

    def _retag_wraps(self):
        """把编辑器里的 ⏎/↵ 标成主色，让手动断点一眼可见。"""
        try:
            pal = self.pal
            te = self.text_editor
            te.tag_remove("wrapmark", "1.0", "end")
            te.tag_configure("wrapmark", foreground=pal.get("accent"),
                             background=pal.get("accent_soft"))
            for glyph in (_WRAP_HARD_GLYPH, _WRAP_SOFT_GLYPH):
                start = "1.0"
                while True:
                    idx = te.search(glyph, start, stopindex="end")
                    if not idx:
                        break
                    te.tag_add("wrapmark", idx, "%s+1c" % idx)
                    start = "%s+1c" % idx
        except Exception:
            pass

    def _run_live_preview_now(self):
        """跳过防抖立刻重排一次预览（手动换行必须当场看得见）。"""
        try:
            if not self.live_preview_on or not self.spec:
                return
            self._live_cache = {}
            self._live_sig = self._answer_signature()
            if self._live_after is not None:
                try:
                    self.root.after_cancel(self._live_after)
                except Exception:
                    pass
                self._live_after = None
            if self._live_busy or self._busy:
                self._live_pending = True
                return
            self._start_live_render()
        except Exception:
            pass

    def _on_editor_delete_key(self, event=None):
        """Delete 键：光标右边（或左边）是换行标记就顺手取消，否则按普通删除。"""
        try:
            ins = self.text_editor.index("insert")
            nxt = self.text_editor.get(ins, "%s+1c" % ins)
            if nxt in (_WRAP_HARD_GLYPH, _WRAP_SOFT_GLYPH,
                       _WRAP_HARD, _WRAP_SOFT):
                self._remove_wrap_here()
                return "break"
            if not nxt and self.text_editor.index(ins) != "end-1c":
                self._remove_wrap_here()
                return "break"
        except Exception:
            pass
        return None

    def _remove_wrap_here(self):
        try:
            removed = False
            ins = self.text_editor.index("insert")
            for idx in (ins, self.text_editor.index("%s-1c" % ins)):
                if self.text_editor.get(idx, "%s+1c" % idx) in (
                        _WRAP_SOFT_GLYPH, _WRAP_HARD_GLYPH,
                        _WRAP_SOFT, _WRAP_HARD):
                    self.text_editor.delete(idx, "%s+1c" % idx)
                    removed = True
            self._retag_wraps()
            self._commit_editor()
            if removed:
                self._run_live_preview_now()
                self._toast("已取消换行 · 预览已更新", kind="info", ms=1600)
        except Exception:
            pass

    def _clear_wraps(self):
        try:
            txt = self.text_editor.get("1.0", "end")
            for mark in (_WRAP_SOFT, _WRAP_HARD,
                         _WRAP_SOFT_GLYPH, _WRAP_HARD_GLYPH):
                if mark in txt:
                    txt = txt.replace(mark, "")
            self.text_editor.delete("1.0", "end")
            self.text_editor.insert("1.0", txt)
            self._commit_editor()
            self._schedule_live_preview(True, 60)
            self.log("已清除本题手动换行，回到自动换行")
        except Exception:
            pass

    def _sync_editor_from_current(self):
        q = self._selected_question()
        self._syncing_editor = True
        try:
            if q is None:
                self.cur_label.configure(text="当前题：—")
                self.text_editor.delete("1.0", "end")
                for i in range(4):
                    self.var_rect[i].set("")
                return
            qid = str(q.get("id"))
            if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
                where = "空白答题页"
            else:
                where = "答题区 %d 行" % int(q.get("answer_lines") or 0)
            self.cur_label.configure(
                text="当前题：%s · 第 %d 页 · %s" % (
                    q.get("number") or qid, int(q.get("page", 0)) + 1,
                    where))
            self.text_editor.delete("1.0", "end")
            self.text_editor.insert("1.0", wraps_to_display(self.answers.get(qid) or ""))
            self._retag_wraps()
            self.text_editor.edit_modified(False)
            size = self.sizes.get(qid, DEFAULT_SIZE_PT)
            self.var_size.set("%.1f" % float(size))
            align = self.aligns.get(qid, "left")
            label = {"left": "左对齐", "center": "居中",
                     "right": "右对齐"}.get(align, "左对齐")
            self.var_align.set(label)
            rect = q.get("answer_rect") or [56, 120, 539, 300]
            for i in range(4):
                self.var_rect[i].set(("%.1f" % float(rect[i])).rstrip("0").rstrip("."))
        except Exception:
            pass
        finally:
            self._syncing_editor = False

    def _on_editor_modified(self, _event=None):
        try:
            modified = self.text_editor.edit_modified()
        except Exception:
            modified = False
        if not modified:
            return
        try:
            self.text_editor.edit_modified(False)
        except Exception:
            pass
        if self._syncing_editor:
            return
        self._commit_editor()
        self._update_status()
        self._schedule_live_preview()

    def _commit_editor(self):
        q = self._selected_question()
        if q is None:
            return
        try:
            text = wraps_from_display(
            self.text_editor.get("1.0", "end").rstrip("\n"))
        except Exception:
            return
        qid = str(q.get("id"))
        if text.strip():
            self.answers[qid] = text
        else:
            self.answers.pop(qid, None)
        self._mark_dirty(True)

    # ------------------------------------------------------------ 未保存态
    def _mark_dirty(self, flag=True):
        """只在状态真变化时才动标题，避免每次按键都刷窗口标题。"""
        flag = bool(flag)
        if getattr(self, "_dirty", False) == flag:
            return
        self._dirty = flag
        self._sync_title()

    def _sync_title(self):
        try:
            dirty = bool(getattr(self, "_dirty", False))
            self.root.title("ZTi 智能做题助手 v%s%s"
                            % (APP_VERSION, " •" if dirty else ""))
            chip = getattr(self, "chip_saved", None)
            if chip is not None and chip.winfo_exists():
                if dirty:
                    chip.configure(text="● 未保存",
                                   style=self._style("warn_chip",
                                                     "Warn.Chip.TLabel"))
                else:
                    chip.configure(text="已保存",
                                   style=self._style("quiet_chip",
                                                     "Quiet.Chip.TLabel"))
        except Exception:
            pass

    def _on_size_align_change(self):
        q = self._selected_question()
        if q is None:
            return
        self._commit_editor()
        qid = str(q.get("id"))
        try:
            size = max(8.0, min(30.0, float(self.var_size.get())))
            self.sizes[qid] = round(size, 2)
            self.var_size.set("%.1f" % size)
        except Exception:
            pass
        self.aligns[qid] = ALIGN_LABELS.get(self.var_align.get(), "left")
        self._update_status()
        self.log("已记下 %s 的生成设置：字号 %.1fpt · %s（生成时生效）"
                 % (q.get("number") or qid, self.sizes.get(qid, DEFAULT_SIZE_PT),
                    self.var_align.get()))
        self._schedule_live_preview()

    # ------------------------------------------------------------ 笔色 / 纸张
    def _on_ink_change(self, rgb):
        try:
            self.ink_rgb = tuple(max(0, min(255, int(v)))
                                 for v in tuple(rgb)[:3])
        except Exception:
            return
        self._update_style_chips()
        name = next((lab for lab, val in INK_PRESETS
                     if tuple(val) == self.ink_rgb), "")
        self._after_style_change("笔色：%s（%s）" % (
            ",".join(str(c) for c in self.ink_rgb), name or "自定义"))

    def _on_paper_style_change(self):
        label = str(self.var_paper_size.get())
        self.paper_size = ("auto" if label == PAPER_FOLLOW_LABEL
                           else label.split(" ")[0])
        self.paper_landscape = bool(self.var_paper_land.get())
        self._sync_paper_controls()
        if self.paper_size == "auto":
            msg = "纸张：跟随作业页尺寸 · %s" % self._paper_material_name()
        else:
            msg = "纸张：%s · %s · %s" % (
                PM.paper_size_label(self.paper_size, self.paper_landscape),
                "横向" if self.paper_landscape else "纵向",
                self._paper_material_name())
        self._after_style_change(msg)

    def _on_paper_material(self, key):
        if key not in PM.PAPER_MATERIALS:
            return
        self.paper_kind = key
        self._sync_paper_controls()
        self._after_style_change("纸张材质：%s" % self._paper_material_name())

    def _paper_material_name(self):
        return (PM.PAPER_MATERIALS.get(self.paper_kind)
                or PM.PAPER_MATERIALS["clean"])["label"]

    def _paper_cfg(self):
        """传给 worksheet 的纸张设置；inline 模式不传。"""
        return {"size": self.paper_size,
                "landscape": bool(self.paper_landscape),
                "material": self.paper_kind}

    def _update_style_chips(self):
        for rgb, dot in getattr(self, "_ink_chips", {}).items():
            sel = tuple(rgb) == tuple(self.ink_rgb)
            try:
                dot.set_selected(sel)
            except Exception:
                pass
        for key, btn in getattr(self, "_paper_chips", {}).items():
            sel = (key == self.paper_kind)
            label = PM.PAPER_MATERIALS.get(key, {}).get("label", key)
            try:
                btn.configure(
                    text=("✓" + label) if sel else label,
                    highlightthickness=2 if sel else 1,
                    highlightbackground=(self.pal.get("accent")
                                         if sel else self.pal.get("border")))
            except Exception:
                pass

    def _sync_paper_controls(self):
        """纸张只在「答案写到新空白页」模式生效；其它模式置灰。"""
        blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
        auto = (self.paper_size == "auto")
        try:
            self.paper_size_box.configure(
                state="readonly" if blank else "disabled")
        except Exception:
            pass
        try:
            self.paper_land_check.configure(
                state=("normal" if blank and not auto else "disabled"))
        except Exception:
            pass
        for btn in getattr(self, "_paper_chips", {}).values():
            try:
                btn.configure(state="normal" if blank else "disabled")
            except Exception:
                pass
        if not blank:
            note = "写回作业原页"
        elif auto:
            note = "跟随作业页"
        else:
            note = "%s · %s" % (
                PM.paper_size_label(self.paper_size, self.paper_landscape),
                "横向" if self.paper_landscape else "纵向")
        try:
            self.paper_note.configure(text=note)
        except Exception:
            pass
        self._draw_paper_preview()

    def _after_style_change(self, msg):
        """笔色 / 纸张变化：清掉已生成预览，按新样式重刷实时预览。"""
        self._update_style_chips()
        self.generated_mode = False
        self._generated_img = None
        self._generated_page = 0
        self._invalidate_live()
        self._update_out_stats()
        self._draw_paper_preview()
        self.log(msg + "（预览已按新样式刷新）")
        self._redraw_canvas()
        self._update_status()
        self._schedule_live_preview(True, 80)

    def _apply_rect(self):
        """「应用数值」：从高级里的 4 个输入框取答题区。"""
        q = self._selected_question()
        if q is None:
            return False
        try:
            rect = [float(v.get()) for v in self.var_rect]
        except Exception:
            self._warn("答题区 4 个数值都要是数字（pt）")
            return False
        return self._set_answer_rect(rect, source="数值")

    def _set_answer_rect(self, rect, source="鼠标框选"):
        """统一的答题区更新入口（鼠标框选 / 数值输入都走这里）。

        · 自动整理左右/上下顺序，校验最小尺寸与页内范围；
        · 同步 self.questions、spec 里的完整题目和高级里的 4 个数值；
        · 答题行数按新高度重新估算；
        · 触发实时预览。
        """
        q = self._selected_question()
        if q is None or not self.spec:
            return False
        try:
            left, right = sorted((float(rect[0]), float(rect[2])))
            top, bottom = sorted((float(rect[1]), float(rect[3])))
        except (TypeError, ValueError, IndexError):
            self._warn("答题区坐标不合法：%r" % (rect,))
            return False
        if not (right - left >= MIN_RECT_W_PT
                and bottom - top >= MIN_RECT_H_PT):
            self._hint("答题区太小（至少 %.0f×%.0f pt），已取消"
                       % (MIN_RECT_W_PT, MIN_RECT_H_PT), log=True)
            return False
        pages = (self.spec or {}).get("pages") or []
        pw = ph = 0.0
        if 0 <= int(q.get("page", 0)) < len(pages):
            pg = pages[int(q.get("page", 0))]
            pw = float(pg.get("width_pt") or 595.0)
            ph = float(pg.get("height_pt") or 842.0)
        if left < -0.5 or top < -0.5 or right > pw + 0.5 or bottom > ph + 0.5:
            self._warn("答题区超出页面范围（%.0f × %.0f pt）" % (pw, ph))
            return False
        left = min(max(0.0, left), max(0.0, pw - MIN_RECT_W_PT - 1.0))
        top = min(max(0.0, top), max(0.0, ph - MIN_RECT_H_PT - 1.0))
        right = min(max(right, left + MIN_RECT_W_PT), pw - 1.0)
        bottom = min(max(bottom, top + MIN_RECT_H_PT), ph - 1.0)
        rect = [round(left, 2), round(top, 2),
                round(right, 2), round(bottom, 2)]
        qid = str(q.get("id"))
        lines = worksheet.estimate_answer_lines(rect[3] - rect[1])
        q["answer_rect"] = list(rect)
        q["answer_lines"] = lines
        full = self._full_by_id.get(qid)
        if full is not None:
            full["answer_rect"] = list(rect)
            full["answer_lines"] = lines
        for i in range(4):
            try:
                self.var_rect[i].set("%.1f" % rect[i])
            except Exception:
                pass
        note = ""
        if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
            note = "（当前是空白答题页模式，此值暂不参与排版）"
        self.log("已更新 %s 答题区：%s（%s）%s"
                 % (q.get("number") or qid, rect, source, note))
        self._rebuild_question_views()
        self._schedule_live_preview()
        self._redraw_canvas()
        self._update_status()
        self._hint("已更新 %s 答题区：%.0f×%.0f pt（%s）"
                   % (q.get("number") or qid, rect[2] - rect[0],
                      rect[3] - rect[1], source))
        return True

    # ------------------------------------------------------------ 答案位置
    def _answer_mode(self):
        """当前答案位置：inline（原答题区）/ blank（新插空白页）。"""
        try:
            if self.var_blank.get():
                return worksheet.ANSWER_MODE_BLANK
        except Exception:
            pass
        return worksheet.ANSWER_MODE_INLINE

    def _on_answer_mode_change(self):
        blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
        if blank:
            self.log("答案位置：新空白页（生成时每页作业后插页；"
                     "原页答题区数值不再生效）")
        else:
            self.log("答案位置：原页答题区")
        # 换答案位置后旧的多页预览不再对应当前模式，回到实时叠加
        self._cancel_selection()
        self.generated_mode = False
        self._generated_img = None
        self._generated_page = 0
        self._rebuild_question_views()
        self._sync_editor_from_current()
        self._sync_select_control()
        self._sync_paper_controls()
        self._invalidate_live()
        self._redraw_canvas()
        self._update_status()
        self._schedule_live_preview(True, 60)

    # ------------------------------------------------------------ 页码 / 预览
    def _page_dims(self, page_idx):
        pages = (self.spec or {}).get("pages") or []
        if 0 <= int(page_idx) < len(pages):
            pg = pages[int(page_idx)]
            return (float(pg.get("width_pt") or 595.0),
                    float(pg.get("height_pt") or 842.0))
        return (595.0, 842.0)

    def _load_page_image(self, page_idx):
        """页面背景图（仅内存缓存，不写文件）。"""
        key = (self.source, int(page_idx))
        if key in self._page_cache:
            return self._page_cache[key]
        kind = (self.spec or {}).get("kind") or ""
        img = None
        if kind == "pdf" and _fitz is not None:
            try:
                doc = _fitz.open(self.source)
                if 0 <= int(page_idx) < len(doc):
                    page = doc[int(page_idx)]
                    zoom = 150.0 / 72.0
                    pix = page.get_pixmap(matrix=_fitz.Matrix(zoom, zoom),
                                          alpha=False)
                    img = Image.frombytes("RGB", (pix.width, pix.height),
                                          pix.samples)
                doc.close()
            except Exception:
                img = None
        if img is None:
            try:
                img = Image.open(self.source).convert("RGB")
            except Exception:
                img = None
        if img is not None:
            self._page_cache[key] = img
        return img

    def _canvas_size(self):
        try:
            return (max(1, self.canvas.winfo_width()),
                    max(1, self.canvas.winfo_height()))
        except Exception:
            return (1, 1)

    def _fit_image(self, img, cw, ch, margin=24):
        if img is None or cw < 10 or ch < 10:
            return 0.0, 0.0, 0.0
        z = min((cw - 2 * margin) / float(img.width),
                (ch - 2 * margin) / float(img.height))
        z = max(0.02, z)
        w, h = img.width * z, img.height * z
        return z, (cw - w) / 2.0, (ch - h) / 2.0

    def _page_to_screen(self, x_pt, y_pt, page_idx, img, z, ox, oy):
        pw, ph = self._page_dims(page_idx)
        return (ox + (float(x_pt) / max(1e-6, pw)) * img.width * z,
                oy + (float(y_pt) / max(1e-6, ph)) * img.height * z)

    def _screen_to_page(self, x, y, img, z, ox, oy, page_idx=None,
                        clamp=False):
        """画布坐标 → 页面 pt 坐标（_page_to_screen 的逆变换）。

        clamp=False 时，落点必须在页面图片内（用来区分「点空白处」与
        「开始框选」）；clamp=True 时拖出页面边界也会被夹回页内。
        """
        if img is None or z <= 1e-6:
            return None
        idx = self.page if page_idx is None else int(page_idx)
        pw, ph = self._page_dims(idx)
        u = (float(x) - ox) / max(1e-6, img.width * z)
        v = (float(y) - oy) / max(1e-6, img.height * z)
        if clamp:
            u = min(1.0, max(0.0, u))
            v = min(1.0, max(0.0, v))
        elif not (-0.001 <= u <= 1.001 and -0.001 <= v <= 1.001):
            return None
        return (u * pw, v * ph)

    # -------------------------------------------- 实时叠加预览（纯内存，不落盘）
    def _invalidate_live(self):
        self._live_cache = {}
        self._live_sig = None
        self._live_pending = False
        if self._live_after is not None:
            try:
                self.root.after_cancel(self._live_after)
            except Exception:
                pass
            self._live_after = None

    def _answer_signature(self, answers=None):
        """答案 / 字号 / 对齐 / 答题区 的综合签名，用于缓存失效判断。"""
        a = answers if answers is not None else {
            k: v for k, v in self.answers.items() if (v or "").strip()}
        rects = {str(q.get("id")): list(q.get("answer_rect") or [])
                 for q in self.questions}
        try:
            return json.dumps(
                [sorted((str(k), str(v)) for k, v in a.items()),
                 sorted((str(k), float(v)) for k, v in self.sizes.items()),
                 sorted((str(k), str(v)) for k, v in self.aligns.items()),
                 sorted((k, v) for k, v in rects.items()),
                 self._answer_mode(),
                 list(self.ink_rgb),
                 self.paper_size, bool(self.paper_landscape), self.paper_kind],
                ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            return repr(sorted(a.items()))

    def _schedule_live_preview(self, force=False, delay=LIVE_DEBOUNCE_MS):
        """答案变化后防抖触发一次内存渲染；签名未变且当前页已缓存则跳过。"""
        if not self.live_preview_on or not self.spec:
            return
        try:
            sig = self._answer_signature()
            if sig != self._live_sig:
                self._live_cache = {}
                self._live_sig = sig
            elif not force and self.page in self._live_cache:
                return
            if self._live_busy or self._busy:
                self._live_pending = True
                return
            if self._live_after is not None:
                try:
                    self.root.after_cancel(self._live_after)
                except Exception:
                    pass
            self._live_after = self.root.after(
                int(delay), lambda: self._start_live_render())
        except Exception:
            pass

    def _start_live_render(self):
        self._live_after = None
        if not self.live_preview_on or not self.spec:
            return
        if self._live_busy or self._busy:
            self._live_pending = True
            return
        answers = {k: v for k, v in self.answers.items()
                   if (v or "").strip()}
        if not answers:
            self._invalidate_live()
            self._redraw_canvas()
            self._update_status()
            return
        sig = self._answer_signature(answers)
        page_idx = int(self.page)
        spec = self.spec
        try:
            overrides = self._build_overrides(set(answers))
            shim = (make_page_model_shim(overrides)
                    if overrides else None)
        except Exception:
            shim = None
        ink = tuple(self.ink_rgb)
        mode = self._answer_mode()
        paper = (self._paper_cfg()
                 if mode == worksheet.ANSWER_MODE_BLANK else None)
        self._live_busy = True
        self._live_sig = sig

        def worker():
            try:
                imgs, warns, cov = worksheet.preview_pages(
                    spec, answers, page_model=shim, only_page=page_idx,
                    answer_mode=mode,
                    preferred_sizes=self.sizes, ink=ink, paper=paper)
                self._live_queue.put((sig, imgs, warns, cov, None))
            except Exception as e:            # noqa: BLE001
                self._live_queue.put((sig, {}, [], {}, e))

        threading.Thread(target=worker, daemon=True,
                         name="live-preview").start()
        try:
            self.root.after(60, self._live_poll)
        except Exception:
            pass

    def _live_poll(self):
        try:
            item = self._live_queue.get_nowait()
        except queue.Empty:
            try:
                self.root.after(60, self._live_poll)
            except Exception:
                pass
            return
        sig, imgs, warns, cov, err = item
        self._live_busy = False
        try:
            if err is not None:
                self.log("实时预览失败：%s" % err)
            elif sig == self._live_sig:
                self._live_cache.update(imgs)
                for w in (warns or [])[:3]:
                    self.log("[实时预览 warning] " + str(w))
            self._redraw_canvas()
            self._update_status()
        except Exception:
            pass
        # 期间又改了答案 / 换了页：再补一次
        try:
            if self._live_pending or (
                    self.live_preview_on and self.spec
                    and self.page not in self._live_cache
                    and self._answer_signature() == self._live_sig):
                self._live_pending = False
                self.root.after(
                    80, lambda: self._schedule_live_preview(True, 60))
        except Exception:
            pass

    def _refresh_live_preview(self):
        if not self.live_preview_on:
            try:
                self.var_live.set(True)
            except Exception:
                pass
            self._on_live_toggle()
        self._invalidate_live()
        self._schedule_live_preview(True, 0)

    def _on_live_toggle(self):
        self.live_preview_on = bool(self.var_live.get())
        if self.live_preview_on:
            self.generated_mode = False
            self._generated_img = None
            self._schedule_live_preview(True, 60)
        else:
            self._invalidate_live()
        self._redraw_canvas()
        self._update_status()

    # ------------------------------------------------------ 预览缩放 / 平移
    def _sync_zoom_label(self):
        try:
            self.var_zoom.set("%d%%" % round(self.zoom * 100))
        except Exception:
            pass

    def _on_canvas_wheel(self, event):
        delta = getattr(event, "delta", 0)
        if not delta:
            return
        self._zoom_at(event.x, event.y,
                      1.15 if delta > 0 else 1.0 / 1.15)

    def _zoom_at(self, mx, my, factor):
        old = self.zoom
        new = max(ZOOM_MIN, min(ZOOM_MAX, old * factor))
        if abs(new - old) < 1e-9:
            return
        img, _mode = self._display_image()
        if img is not None:
            cw, ch = self._canvas_size()
            z0, ox0, oy0 = self._view_geom(img, cw, ch)
            if z0 > 1e-6:
                px = (mx - ox0) / z0
                py = (my - oy0) / z0
                z1 = z0 * (new / old)
                self.pan_x = (mx - px * z1) - (cw - img.width * z1) / 2.0
                self.pan_y = (my - py * z1) - (ch - img.height * z1) / 2.0
        self.zoom = new
        self._sync_zoom_label()
        self._bubble("%d%%" % round(new * 100), mx, my)
        self._redraw_canvas()

    def _zoom_step(self, factor):
        cw, ch = self._canvas_size()
        self._zoom_at(cw / 2.0, ch / 2.0, factor)

    def _zoom_fit(self):
        self.zoom = 1.0
        self.pan_x = 0.0
        self.pan_y = 0.0
        self._sync_zoom_label()
        self._redraw_canvas()

    def _on_pan_start(self, event):
        if self._sel_start is not None:
            return
        self._pan_last = (event.x, event.y)

    def _on_pan_move(self, event):
        if self._sel_start is not None or not self._pan_last:
            return
        dx = event.x - self._pan_last[0]
        dy = event.y - self._pan_last[1]
        self._pan_last = (event.x, event.y)
        self.pan_x += dx
        self.pan_y += dy
        self._redraw_canvas()

    # ------------------------------------------------------ 鼠标框选答题区
    def _on_select_toggle(self):
        self.select_mode = bool(self.var_select.get())
        self._cancel_selection()
        if self.select_mode and getattr(self, "manual_mode", False):
            self.manual_mode = False
            try:
                self.var_manual.set(False)
            except Exception:
                pass
        try:
            self.canvas.configure(
                cursor="crosshair" if self.select_mode else "")
        except Exception:
            pass
        if self.select_mode:
            self._hint("框选已开启：在预览页上按住左键拖出答题区；"
                       "右键/中键拖动平移。", log=True)
        else:
            self._hint("框选已关闭：左键拖动恢复为平移。", log=True)
        self._sync_select_control()

    def _on_canvas_press(self, event):
        for (x0, y0, x1, y1, idx) in self._thumb_hit:
            if x0 <= event.x <= x1 and y0 <= event.y <= y1:
                if idx != self.page:
                    self._goto_page(idx)
                return
        if self._start_manual_box(event):
            return
        if self._start_box_select(event):
            return
        self._on_pan_start(event)

    def _on_canvas_drag(self, event):
        if self._sel_start is not None:
            self._update_box_select(event)
            return
        self._on_pan_move(event)

    def _on_canvas_release(self, event):
        if self._sel_start is None:
            self._pan_last = None
            return
        self._finish_box_select(event)

    def _first_question_on_page(self, page_idx):
        for i, q in enumerate(self.questions):
            if int(q.get("page") or 0) == int(page_idx):
                return i
        return None

    def _question_near_point(self, page_idx, y_pt):
        """本页里离 y_pt 最近的题（优先纵向覆盖该点的题目）。"""
        best, best_dist = None, None
        for i, q in enumerate(self.questions):
            if int(q.get("page") or 0) != int(page_idx):
                continue
            rect = q.get("rect") or []
            if len(rect) != 4:
                continue
            if rect[1] - 6 <= y_pt <= rect[3] + 6:
                return i
            dist = min(abs(y_pt - rect[1]), abs(y_pt - rect[3]))
            if best_dist is None or dist < best_dist:
                best, best_dist = i, dist
        return best

    def _start_box_select(self, event):
        """左键按下：能框选就进入框选，否则交给平移。"""
        if not self.select_mode:
            return False
        if not self.spec or self._busy:
            return False
        if self.generated_mode:
            self._hint("生成预览下不能框选：点「预览当前页」返回实时预览。")
            return False
        if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
            self._hint("空白答题页模式不使用原页答题区："
                       "先取消「答案写到新空白页」。")
            return False
        img, mode = self._display_image()
        if img is None or mode == "generated":
            return False
        cw, ch = self._canvas_size()
        z, ox, oy = self._view_geom(img, cw, ch)
        pt = self._screen_to_page(event.x, event.y, img, z, ox, oy)
        if pt is None:
            return False                    # 点在页面空白外：平移
        q = self._selected_question()
        if q is None or int(q.get("page") or 0) != int(self.page):
            # 用户直接翻到某页就拖框：自动选离落点最近的题，少一步点击
            idx = self._question_near_point(self.page, pt[1])
            if idx is None:
                idx = self._first_question_on_page(self.page)
            if idx is None:
                self._hint("第 %d 页没有识别到题目：先「自动划区」或换页。"
                           % (self.page + 1))
                return False
            self.select_question(idx)
            q = self.questions[idx]
            self._hint("已选中本页第 %s 题，拖框即可设置它的答题区。"
                       % (q.get("number") or q.get("id")))
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        self._sel_start = pt
        self._sel_cur = pt
        self._sel_px = (event.x, event.y)
        self._sel_page = int(self.page)
        self._sel_kind = "answer"
        self._draw_selection()
        return True

    def _on_cancel_select(self, _event=None):
        if self._sel_start is None:
            return
        self._cancel_selection()
        self._hint("已取消框选。")

    def _update_box_select(self, event):
        if self._sel_page != int(self.page):
            self._cancel_selection()
            return
        img, mode = self._display_image()
        if img is None or mode == "generated":
            self._cancel_selection()
            return
        cw, ch = self._canvas_size()
        z, ox, oy = self._view_geom(img, cw, ch)
        pt = self._screen_to_page(event.x, event.y, img, z, ox, oy,
                                  clamp=True)
        if pt is None:
            return
        self._sel_cur = pt
        self._draw_selection()

    def _rows_for_height(self, height_pt, size_pt=None):
        """按答案字号折算框内约能写几行（与 hwrender 行距同一套比例）。"""
        try:
            size = float(size_pt or DEFAULT_SIZE_PT)
        except Exception:
            size = float(DEFAULT_SIZE_PT)
        line = max(8.0, size * 2.05)   # 行距约为字号的 2.05 倍
        return max(1, int(round(float(height_pt) / line)))

    def _finish_box_select(self, event=None):
        rect = self._selection_rect()
        kind = getattr(self, "_sel_kind", "answer")
        moved = 0.0
        if event is not None and self._sel_px is not None:
            moved = max(abs(event.x - self._sel_px[0]),
                        abs(event.y - self._sel_px[1]))
        self._cancel_selection()
        if rect is None:
            # 只是单击/双击（没有拖动）时不刷提示，避免双击「适合窗口」被干扰
            if moved >= 4.0:
                self._hint("框选太小：至少拖出 %.0f×%.0f pt，已取消。"
                           % (MIN_RECT_W_PT, MIN_RECT_H_PT))
            return
        if kind == "question":
            self.add_manual_question(rect)
        else:
            self._set_answer_rect(rect, source="鼠标框选")
            self._toast("已框选第 %d 页 · 答题区 约 %d 行"
                        % (int(self.page) + 1,
                           self._rows_for_height(rect[3] - rect[1])),
                        kind="success")

    def _selection_rect(self):
        if self._sel_start is None or self._sel_cur is None:
            return None
        x0, x1 = sorted((self._sel_start[0], self._sel_cur[0]))
        y0, y1 = sorted((self._sel_start[1], self._sel_cur[1]))
        if x1 - x0 < MIN_RECT_W_PT or y1 - y0 < MIN_RECT_H_PT:
            return None
        return [x0, y0, x1, y1]

    def _cancel_selection(self):
        c = getattr(self, "canvas", None)
        for name in ("_sel_item", "_sel_label"):
            item = getattr(self, name, None)
            if item is not None and c is not None:
                try:
                    c.delete(item)
                except Exception:
                    pass
            setattr(self, name, None)
        self._sel_start = None
        self._sel_cur = None
        self._sel_px = None
        self._sel_page = None

    def _draw_selection(self):
        """画拖框时的橡皮筋矩形 + 尺寸标签。"""
        if self._sel_start is None or self._sel_cur is None:
            return
        if self._sel_page != int(self.page):
            self._cancel_selection()
            return
        img, mode = self._display_image()
        if img is None or mode == "generated":
            return
        c = self.canvas
        for name in ("_sel_item", "_sel_label"):
            item = getattr(self, name, None)
            if item is not None:
                try:
                    c.delete(item)
                except Exception:
                    pass
            setattr(self, name, None)
        cw, ch = self._canvas_size()
        z, ox, oy = self._view_geom(img, cw, ch)
        x0, x1 = sorted((self._sel_start[0], self._sel_cur[0]))
        y0, y1 = sorted((self._sel_start[1], self._sel_cur[1]))
        sx0, sy0 = self._page_to_screen(x0, y0, self.page, img, z, ox, oy)
        sx1, sy1 = self._page_to_screen(x1, y1, self.page, img, z, ox, oy)
        accent = self.pal.get("accent", "#4F6BED")
        soft = self.pal.get("accent_soft", "#EEF1FE")
        try:
            self._sel_item = c.create_rectangle(
                sx0, sy0, sx1, sy1, outline=accent, width=2,
                dash=(5, 3), fill=soft, stipple="gray25")
        except Exception:
            self._sel_item = c.create_rectangle(
                sx0, sy0, sx1, sy1, outline=accent, width=2, dash=(5, 3))
        label = "第 %d 页 · 约 %d 行 · %.0f × %.0f pt" % (
            int(self.page) + 1, self._rows_for_height(y1 - y0),
            x1 - x0, y1 - y0)
        tx = min(max(8.0, sx0 + 2), max(8.0, cw - 190))
        ty = sy0 - 16 if sy0 > 22 else sy1 + 4
        self._sel_label = c.create_text(
            tx, ty, anchor="nw", text=label, fill=accent,
            font=(self.font_family, 9, "bold"))

    # ------------------------------------------------------ 手动划题（v1.7）
    def _on_manual_toggle(self):
        """「手动划题」开关：开启后左键拖框＝新增一题（题目区）。"""
        self.manual_mode = bool(self.var_manual.get())
        if self.manual_mode and self.select_mode:
            self.var_select.set(False)
            self._on_select_toggle()
        if self.manual_mode:
            self._hint("手动划题：在页面上拖出题目范围，松开即新增一题；"
                       "答题区自动排在下一题之前。", log=True)
        else:
            self._hint("已退出手动划题：左键拖动恢复为平移。", log=True)

    def _toggle_manual_from_menu(self):
        want = not bool(getattr(self, "manual_mode", False))
        self.var_manual.set(want)
        self._on_manual_toggle()

    def _start_manual_box(self, event):
        """手动划题模式下的左键按下：开始拉题目框。"""
        if not getattr(self, "manual_mode", False):
            return False
        if not self.spec or self._busy:
            return False
        if self.generated_mode:
            self._hint("生成预览下不能划题：点「预览当前页」返回实时预览。")
            return False
        img, mode = self._display_image()
        if img is None or mode == "generated":
            return False
        cw, ch = self._canvas_size()
        z, ox, oy = self._view_geom(img, cw, ch)
        pt = self._screen_to_page(event.x, event.y, img, z, ox, oy)
        if pt is None:
            return False
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        self._sel_start = pt
        self._sel_cur = pt
        self._sel_px = (event.x, event.y)
        self._sel_page = int(self.page)
        self._sel_kind = "question"
        self._draw_selection()
        return True

    def _full_question(self, brief):
        if not brief:
            return None
        return self._full_by_id.get(str(brief.get("id")))

    def _page_question_objs(self, page_idx):
        pages = (self.spec or {}).get("pages") or []
        if not (0 <= int(page_idx) < len(pages)):
            return [], None
        pg = pages[int(page_idx)]
        qs = pg.get("questions") or []
        qs.sort(key=lambda q: (q.get("rect") or [0, 0, 0, 0])[1])
        return qs, pg

    def _crop_question_png(self, page_idx, rect):
        """按页面位图给手动划出的题块裁一张 PNG（AI 读图用）。"""
        img = self._load_page_image(page_idx)
        if img is None:
            return None
        pw, ph = self._page_dims(page_idx)
        sx = img.width / max(1.0, pw)
        sy = img.height / max(1.0, ph)
        pad = 6
        box = (max(0, int(rect[0] * sx) - pad),
               max(0, int(rect[1] * sy) - pad),
               min(img.width, int(rect[2] * sx) + pad),
               min(img.height, int(rect[3] * sy) + pad))
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            return None
        buf = io.BytesIO()
        img.crop(box).save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _next_free_number(self):
        used = set()
        for pg in (self.spec or {}).get("pages") or []:
            for q in pg.get("questions") or []:
                used.add(str(q.get("number") or "").strip())
        n = 1
        while str(n) in used:
            n += 1
        return str(n)

    def _sync_after_manual(self, target, msg, keep_page=None):
        """手动改完题块：重建题列表、重排答题区、选中目标题。"""
        pages = (self.spec or {}).get("pages") or []
        self._full_by_id = {}
        for pg in pages:
            for q in pg.get("questions") or []:
                self._full_by_id[str(q.get("id"))] = q
        self.questions = worksheet.questions_brief(self.spec)
        self.current = None
        target_id = str((target or {}).get("id") or "")
        for i, b in enumerate(self.questions):
            if target_id and str(b.get("id")) == target_id:
                self.current = i
                break
        if self.current is None and keep_page is not None:
            for i, b in enumerate(self.questions):
                if int(b.get("page") or 0) == int(keep_page):
                    self.current = i
                    break
        if self.current is None and self.questions:
            self.current = 0
        if self.current is not None:
            self.page = int(self.questions[self.current].get("page") or 0)
        self._cancel_selection()
        self._invalidate_live()
        self._rebuild_question_views()
        self._sync_editor_from_current()
        self._update_page_controls()
        self._update_status()
        self._redraw_canvas()
        self._schedule_live_preview(True, 80)
        self.log(msg)
        self._hint(msg)

    def add_manual_question(self, rect):
        """手动框出的矩形 → 新增一题；答题区自动排到下一题之前。"""
        page_idx = int(self.page)
        qs, pg = self._page_question_objs(page_idx)
        if pg is None:
            self._hint("先打开作业页再划题。")
            return False
        pw, ph = self._page_dims(page_idx)
        left, right = sorted((float(rect[0]), float(rect[2])))
        top, bottom = sorted((float(rect[1]), float(rect[3])))
        left = min(max(1.0, left), pw - 2.0)
        right = min(max(right, left + MIN_RECT_W_PT), pw - 1.0)
        top = min(max(1.0, top), ph - 2.0)
        bottom = min(max(bottom, top + MIN_RECT_H_PT), ph - 1.0)
        rect = [round(left, 1), round(top, 1), round(right, 1), round(bottom, 1)]
        used = {str(q.get("id")) for p in (self.spec or {}).get("pages") or []
                for q in p.get("questions") or []}
        number = self._next_free_number()
        qid, k = "Q" + number, 2
        while qid in used:
            qid = "Q%s_%d" % (number, k)
            k += 1
        q = {"id": qid, "number": number, "text": None,
             "rect": list(rect),
             "answer_rect": [rect[0], rect[3], rect[2],
                             min(ph - 1.0, rect[3] + 48.0)],
             "answer_lines": 2, "confidence": 0.45,
             "crop_png_base64": self._crop_question_png(page_idx, rect),
             "_manual": True}
        qs.append(q)
        worksheet.reflow_answer_regions(self.spec, page=page_idx)
        self._sync_after_manual(
            q, "手动新增第 %s 题（第 %d 页 %.0f×%.0f pt）"
               % (number, page_idx + 1, right - left, bottom - top))
        return True

    def merge_question_up(self):
        """把当前题并进同一页的上一题（题目区取并集，答题区重排）。"""
        brief = self._selected_question()
        q = self._full_question(brief)
        if q is None:
            self._hint("先选中要合并的题。")
            return False
        page_idx = int((brief or {}).get("page") or 0)
        qs, pg = self._page_question_objs(page_idx)
        pos = None
        for i, item in enumerate(qs):
            if item is q:
                pos = i
                break
        if pos is None:
            self._hint("没找到这道题，先刷新一下（自动划区）。")
            return False
        if pos == 0:
            self._hint("本页第一题没有上一题可合并；可勾「手动划题」重新拖框，"
                       "或用「本页合并为一题」。")
            return False
        prev = qs[pos - 1]
        prev["rect"] = _union_rect(prev.get("rect") or [0, 0, 0, 0],
                                   q.get("rect") or [0, 0, 0, 0])
        prev_key, cur_key = str(prev.get("id")), str(q.get("id"))
        if not (self.answers.get(prev_key) or "").strip():
            if (self.answers.get(cur_key) or "").strip():
                self.answers[prev_key] = self.answers.pop(cur_key)
        else:
            self.answers.pop(cur_key, None)
        qs.remove(q)
        worksheet.reflow_answer_regions(self.spec, page=page_idx)
        self._sync_after_manual(prev, "已把第 %s 题合并到第 %s 题"
                                % (q.get("number"), prev.get("number")))
        return True

    def delete_question(self):
        """删掉当前题（只动本页题块，不影响原 PDF）。"""
        brief = self._selected_question()
        q = self._full_question(brief)
        if q is None:
            self._hint("先选中要删除的题。")
            return False
        page_idx = int((brief or {}).get("page") or 0)
        qs, pg = self._page_question_objs(page_idx)
        if q not in qs:
            self._hint("没找到这道题，先刷新一下（自动划区）。")
            return False
        qs.remove(q)
        self.answers.pop(str(q.get("id")), None)
        worksheet.reflow_answer_regions(self.spec, page=page_idx)
        self._sync_after_manual(None, "已删除第 %s 题（第 %d 页剩 %d 题）"
                                % (q.get("number") or q.get("id"),
                                   page_idx + 1, len(qs)), keep_page=page_idx)
        return True

    def one_question_per_page(self):
        """把本页所有题块并成一题——自动划区切太碎时的一键兜底。"""
        page_idx = int(self.page)
        qs, pg = self._page_question_objs(page_idx)
        if not qs:
            self._hint("本页没有题目可合并。")
            return False
        if len(qs) == 1:
            self._hint("本页已经是一题。")
            return False
        first = qs[0]
        rect = list(first.get("rect") or [0, 0, 0, 0])
        for q in qs[1:]:
            rect = _union_rect(rect, q.get("rect") or rect)
        first["rect"] = rect
        first_key = str(first.get("id"))
        for q in qs[1:]:
            ans = self.answers.pop(str(q.get("id")), None)
            if ans and not (self.answers.get(first_key) or "").strip():
                self.answers[first_key] = ans
        for q in qs[1:]:
            pg["questions"].remove(q)
        worksheet.reflow_answer_regions(self.spec, page=page_idx)
        self._sync_after_manual(first, "第 %d 页已合并为 1 题（%d 题 → 1 题）"
                                % (page_idx + 1, len(qs)))
        return True

    def _view_geom(self, img, cw, ch, margin=24):
        """按当前 zoom / pan 计算 (z, ox, oy)。"""
        z_fit, _, _ = self._fit_image(img, cw, ch, margin)
        z = z_fit * self.zoom
        ox = (cw - img.width * z) / 2.0 + self.pan_x
        oy = (ch - img.height * z) / 2.0 + self.pan_y
        return z, ox, oy

    def _display_image(self):
        """返回 (img, mode)：mode ∈ generated / live / layout / none。"""
        if self.generated_mode and self._generated_img is not None:
            return self._generated_img, "generated"
        if (self.live_preview_on and self.spec
                and self.page in self._live_cache):
            return self._live_cache[self.page], "live"
        if not self.spec:
            return None, "none"
        pages = self.spec.get("pages") or []
        page_idx = min(self.page, max(0, len(pages) - 1))
        return self._load_page_image(page_idx), "layout"

    # ------------------------------------------------------ 输出路径 / 文件名
    def _out_dir_value(self):
        return (self.var_outdir.get() or "").strip() or OUT_DIR

    def _ensure_outdir(self, path=None):
        """确保输出目录存在；返回 (目录, 错误)。错误为空表示可用。"""
        raw = path if path is not None else self._out_dir_value()
        target = os.path.abspath(os.path.expanduser(os.path.expandvars(
            str(raw or ""))))
        if not target:
            return OUT_DIR, "输出目录为空"
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as exc:
            return target, "%s: %s" % (type(exc).__name__, exc)
        if not os.path.isdir(target):
            return target, "这个路径不是文件夹（可能是一个同名文件）"
        return target, ""

    def _dialog_dir(self, path=None):
        """文件对话框的初始目录：不存在时先尝试创建，创建不了就逐级退回。

        绿色包默认不带 out/；直接把不存在的目录交给 Windows 文件对话框，
        「另存为 / 选择目录」会提示「找不到目录」。这里保证 initialdir 永远
        是一个已存在的目录。
        """
        raw = path if path is not None else self._out_dir_value()
        target = os.path.abspath(os.path.expanduser(os.path.expandvars(
            str(raw or ""))))
        try:
            os.makedirs(target, exist_ok=True)
        except Exception:
            pass
        cur = target
        while cur and not os.path.isdir(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if cur and os.path.isdir(cur):
            return cur
        for fallback in (OUT_DIR, APP_BASE, os.path.expanduser("~")):
            try:
                if fallback and os.path.isdir(fallback):
                    return os.path.abspath(fallback)
            except Exception:
                continue
        return os.getcwd()

    def _out_fmt(self):
        """当前输出格式：pdf（默认）/ png（逐页图片）。"""
        try:
            fmt = str(self.var_outfmt.get() or "").lower()
        except Exception:
            fmt = str(getattr(self, "out_format", "pdf")).lower()
        return "png" if ("png" in fmt or "图片" in fmt) else "pdf"

    def _out_ext(self):
        return ".png" if self._out_fmt() == "png" else ".pdf"

    def _on_out_format_change(self):
        self.out_format = self._out_fmt()
        ext = self._out_ext()
        name = (self.var_outname.get() or "").strip()
        if name:
            root, cur = os.path.splitext(name)
            if cur.lower() in (".pdf", ".png", ".jpg", ".jpeg"):
                self.var_outname.set(root + ext)
            else:
                self.var_outname.set(name + ext)
        self._sync_out_format_ui()
        self.log("输出格式：%s" % ("图片 PNG" if ext == ".png" else "PDF"))

    def _sync_out_format_ui(self):
        """格式切换后同步提示文字和生成按钮的大图标。"""
        png = self._out_fmt() == "png"
        try:
            self.outfmt_note.configure(
                text=("按有答案的页逐页导出 PNG；只有一页答案时就是一张图，"
                      "多页时文件名自动加 _2、_3。")
                if png else
                "PDF 保留作业原页，可用阅读器翻页、打印或提交作业平台。")
        except Exception:
            pass
        name = "png" if png else "pdf"
        if name != getattr(self, "_cta_icon_name", None):
            self._cta_icon_name = name
            lab = getattr(self, "_cta_icon_label", None)
            if lab is not None:
                img = self._icon(name, 54, "brand")
                if img is not None:
                    try:
                        lab.configure(image=img)
                        lab.image = img
                    except Exception:
                        pass

    def _stamped_name(self):
        return "做题窗口_%s%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"),
                                  self._out_ext())

    def _compose_out_path(self):
        folder = (self.var_outdir.get() or "").strip() or OUT_DIR
        name = (self.var_outname.get() or "").strip() or self._stamped_name()
        ext = self._out_ext()
        root, cur = os.path.splitext(name)
        if cur.lower() in (".pdf", ".png", ".jpg", ".jpeg"):
            name = root + ext
        else:
            name += ext
        folder = os.path.abspath(os.path.expanduser(os.path.expandvars(folder)))
        return os.path.join(folder, os.path.basename(name))

    def _reset_outname(self):
        self.var_outname.set(self._stamped_name())
        self._outname_custom = False
        self.log("输出文件名已重置为当前时间戳：%s" % self.var_outname.get())

    def _dlg_choose_outdir(self):
        try:
            path = filedialog.askdirectory(
                parent=self.root, title="选择输出目录",
                initialdir=self._dialog_dir())
        except Exception as exc:
            self._warn("打不开「选择输出目录」：\n%r\n\n"
                       "可以手动在输入框里填一个已存在的文件夹。" % (exc,))
            return
        if path:
            self.var_outdir.set(path)
            self.log("输出目录：%s" % path)

    def _generate_default(self):
        if not self.spec or not self.questions:
            self._warn("先打开作业页并自动划题。")
            return
        self.generate(out_pdf=self._compose_out_path())

    def _draw_page_thumbs(self, c, cw, ch, ox):
        """页边距里的页码缩略图：多页时用起来，窄窗自动不画。"""
        self._thumb_hit = []
        if not self.spec:
            return
        pages = self.spec.get("pages") or []
        if len(pages) < 2:
            return
        d = max(1.0, float(getattr(self, "_dpi", 1.0)))
        avail = ox - 24 * d
        if avail < 70 * d:
            return
        tw = int(min(112 * d, avail))
        try:
            pw, ph = self._page_dims(self.page)
        except Exception:
            pw, ph = 595.0, 842.0
        th = max(40, int(tw * float(ph) / max(1.0, float(pw))))
        gap = max(9, int(13 * d))
        step = th + gap + int(18 * d)
        maxv = max(1, int((ch - 24 * d) // step))
        total = len(pages)
        start = min(max(0, self.page - maxv // 2), max(0, total - maxv))
        shown = min(total, maxv)
        y = max(12 * d, (ch - shown * step) / 2.0)
        x = max(8 * d, (ox - tw) / 2.0)
        pal = self.pal
        for i in range(start, start + shown):
            img = self._load_page_image(i)
            if img is None:
                continue
            key = (i, tw)
            photo = self._thumb_photos.get(key)
            if photo is None:
                try:
                    im = img.resize(
                        (tw, th), getattr(Image, "Resampling", Image).LANCZOS)
                    photo = ImageTk.PhotoImage(im)
                    self._thumb_photos[key] = photo
                except Exception:
                    continue
            cur = (i == self.page)
            border = (pal.get("accent", "#0C7F8B") if cur
                      else pal.get("border", "#E7D9C2"))
            c.create_image(x, y, anchor="nw", image=photo, tags="thumb")
            c.create_rectangle(x, y, x + tw, y + th, outline=border,
                               width=2 if cur else 1, tags="thumb")
            c.create_text(
                x + tw / 2.0, y + th + 9 * d, text=str(i + 1),
                fill=pal.get("accent" if cur else "muted", "#7B7061"),
                font=(self.font_family, 9, "bold" if cur else "normal"),
                tags="thumb")
            self._thumb_hit.append((x, y, x + tw, y + th, i))
            y += step

    def _sea_tick(self):
        """预览海面的慢速动画（140ms 一帧，只重画 seabg 这一组）。"""
        self._sea_after = None
        try:
            if not self.canvas.winfo_exists():
                return
            self._sea_phase += 1
            if self.canvas.winfo_viewable():
                self._draw_sea_bg()
            self._sea_after = self.root.after(140, self._sea_tick)
        except Exception:
            self._sea_after = None

    def _draw_sea_bg(self):
        """原来给预览画布铺一层动态海水，属装饰；改成纯中性底，见主题 bg/canvas。"""
        return

    def _redraw_canvas(self):
        if not hasattr(self, "canvas"):
            return
        c = self.canvas
        cw, ch = self._canvas_size()
        if cw < 10 or ch < 10:
            return
        pal = self.pal
        try:
            c.delete("all")
            self._draw_sea_bg()
            # 画布重绘会清掉拖框的橡皮筋；若正在拖，等重绘结束后补画
            if self._sel_start is not None:
                try:
                    self.root.after_idle(self._draw_selection)
                except Exception:
                    pass
            self._sync_zoom_label()
            img, mode = self._display_image()
            if img is None:
                c.create_text(
                    cw / 2.0, ch / 2.0,
                    text=("当前页预览加载失败" if self.spec else
                          "打开作业页（PDF / 图片）后自动划题"),
                    fill=pal.get("danger" if self.spec else "muted",
                                 "#6B7280"),
                    font=(self.font_family, 11), justify="center")
                return
            z, ox, oy = self._view_geom(img, cw, ch)
            # 保护：缩放过大时不生成巨型位图
            tw = max(1, min(8000, int(img.width * z)))
            th = max(1, min(8000, int(img.height * z)))
            shown = img.resize(
                (tw, th), getattr(Image, "Resampling", Image).LANCZOS)
            self._preview_photo = ImageTk.PhotoImage(shown)
            c.create_image(ox, oy, anchor="nw", image=self._preview_photo)
            c.create_rectangle(ox, oy, ox + tw, oy + th,
                               outline=pal.get("border", "#E6E8EF"))
            self._draw_page_thumbs(c, cw, ch, ox)
            if mode == "generated":
                if self.generated_kind == "png":
                    head = ("生成预览 · 图片 · %s（共 %d 张）"
                            % (os.path.basename(self.generated_path or ""),
                               max(1, len(self.generated_paths))))
                elif self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
                    head = ("生成预览 · 输出第 %d 页（空白答题页）· %s"
                            % (int(self._generated_page) + 1,
                               os.path.basename(self.generated_path or "")))
                else:
                    head = ("生成预览 · %s（点「预览当前页」返回实时叠加）"
                            % os.path.basename(self.generated_path or ""))
                c.create_text(
                    10, 8, anchor="nw", text=head,
                    fill=pal.get("muted", "#6B7280"),
                    font=(self.font_family, 9))
                return
            if mode == "live":
                blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
                if blank:
                    head = ("实时叠加 · 空白答题页（第 %d 页的答案，"
                            "生成时插在该页后）" % (self.page + 1))
                else:
                    head = ("实时叠加 · 已写入 %d 题答案（未保存，仅内存预览）"
                            % self._filled_count())
                c.create_text(
                    10, 8, anchor="nw", text=head,
                    fill=pal.get("accent", "#4F6BED"),
                    font=(self.font_family, 9))
                # 实时预览下只标当前题答题区（细虚线），不遮挡手写字迹
                q = self._selected_question()
                if (not blank and q is not None
                        and int(q.get("page") or 0) == self.page):
                    rect = q.get("answer_rect") or []
                    if len(rect) == 4:
                        x0, y0 = self._page_to_screen(
                            rect[0], rect[1], self.page, img, z, ox, oy)
                        x1, y1 = self._page_to_screen(
                            rect[2], rect[3], self.page, img, z, ox, oy)
                        c.create_rectangle(
                            x0, y0, x1, y1,
                            outline=pal.get("accent", "#4F6BED"),
                            dash=(3, 4), width=1)
                return
            # ---- 版面视图：原作业页 + 答题区高亮 ----
            pages = self.spec.get("pages") or []
            page_idx = min(self.page, max(0, len(pages) - 1))
            pw, ph = self._page_dims(page_idx)
            blank = self._answer_mode() == worksheet.ANSWER_MODE_BLANK
            if blank:
                c.create_text(
                    10, 24, anchor="nw",
                    text="空白答题页模式：答案写到每页作业后新插的空白页，"
                         "原页答题区不再使用",
                    fill=pal.get("accent", "#4F6BED"),
                    font=(self.font_family, 9))
            else:
                for q in self.questions:
                    if int(q.get("page") or 0) != page_idx:
                        continue
                    rect = q.get("answer_rect") or []
                    if len(rect) != 4:
                        continue
                    x0, y0 = self._page_to_screen(
                        rect[0], rect[1], page_idx, img, z, ox, oy)
                    x1, y1 = self._page_to_screen(
                        rect[2], rect[3], page_idx, img, z, ox, oy)
                    cur = (self._selected_question() is not None
                           and self._selected_question().get("id") == q.get("id"))
                    if cur:
                        continue
                    c.create_rectangle(
                        x0, y0, x1, y1,
                        outline=pal.get("border_strong",
                                        pal.get("border", "#D7DAE3")),
                        dash=(4, 3), width=1)
            q = self._selected_question()
            if q is not None and int(q.get("page") or 0) == page_idx:
                qrect = q.get("rect") or []
                if len(qrect) == 4:
                    x0, y0 = self._page_to_screen(
                        qrect[0], qrect[1], page_idx, img, z, ox, oy)
                    x1, y1 = self._page_to_screen(
                        qrect[2], qrect[3], page_idx, img, z, ox, oy)
                    c.create_rectangle(
                        x0, y0, x1, y1,
                        outline=pal.get("muted", "#6B7280"),
                        dash=(2, 2), width=1)
                rect = q.get("answer_rect") or []
                if not blank and len(rect) == 4:
                    x0, y0 = self._page_to_screen(
                        rect[0], rect[1], page_idx, img, z, ox, oy)
                    x1, y1 = self._page_to_screen(
                        rect[2], rect[3], page_idx, img, z, ox, oy)
                    c.create_rectangle(
                        x0, y0, x1, y1,
                        fill=pal.get("accent_soft", "#EEF1FE"),
                        stipple="gray25",
                        outline=pal.get("accent", "#4F6BED"), width=2)
                    c.create_text(
                        x0 + 4, y0 + 2, anchor="nw",
                        text="答题区 · 约 %d 行"
                             % int(q.get("answer_lines") or 0),
                        fill=pal.get("accent", "#4F6BED"),
                        font=(self.font_family, 9))
        except Exception:
            self.log("预览绘制失败：\n" + traceback.format_exc())

    def preview_current_page(self):
        self.generated_mode = False
        self._generated_img = None
        self._redraw_canvas()
        self._update_status()
        self._schedule_live_preview(True, 60)

    # ------------------------------------------------------------ 答案 JSON
    def _questions_full(self):
        out = []
        for pg in (self.spec or {}).get("pages") or []:
            for q in pg.get("questions") or []:
                out.append(q)
        return out

    def _display_key(self, q):
        """存 JSON 用：题号（同题号跨页时退回唯一 id）。"""
        num = str(q.get("number") or "").strip()
        if num:
            same = [x for x in self.questions
                    if str(x.get("number") or "").strip() == num]
            if len(same) <= 1:
                return num
        return str(q.get("id"))

    def save_answers(self, path=None):
        self._commit_editor()
        payload = {}
        for q in self.questions:
            qid = str(q.get("id"))
            text = self.answers.get(qid)
            if text is not None and text.strip():
                payload[self._display_key(q)] = text
        if not payload:
            self._warn("还没有填写任何答案。")
            return None
        if not path:
            path = self._default_answers_path()
        path = os.path.abspath(os.path.expanduser(os.path.expandvars(path)))
        try:
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fp:
                json.dump({"answers": payload}, fp, ensure_ascii=False,
                          indent=2)
            self.log("答案已保存：%s（%d 题）" % (path, len(payload)))
            return path
        except Exception:
            self._warn("保存答案失败：\n" + traceback.format_exc())
            return None

    def load_answers(self, path):
        """读 {"answers": {...}}（也兼容纯 {题号: 文本} / 列表写法）。"""
        if not self.spec or not self.questions:
            self._warn("先打开作业页并自动划题，再载入答案。")
            return False
        path = os.path.abspath(os.path.expanduser(os.path.expandvars(str(path))))
        if not os.path.exists(path):
            self._warn("答案文件不存在：%s" % path)
            return False
        try:
            with open(path, "r", encoding="utf-8-sig") as fp:
                obj = json.load(fp)
        except Exception:
            self._warn("答案 JSON 读取失败：\n" + traceback.format_exc())
            return False
        payload = obj.get("answers") if isinstance(obj, dict) and \
            isinstance(obj.get("answers"), (dict, list)) else obj
        questions = self._questions_full()
        try:
            matches, warnings, _unmatched, _missing = worksheet.normalize_answers(
                payload, questions)
        except Exception:
            self._warn("答案格式不合法：\n" + traceback.format_exc())
            return False
        self.answers = {str(qid): str(text) for qid, text in matches.items()}
        self._sync_editor_from_current()
        self._update_status()
        self._schedule_live_preview(True, 80)
        self.log("已载入答案：%s（匹配 %d 题）"
                 % (os.path.basename(path), len(self.answers)))
        for w in warnings[:8]:
            self.log("[warning] " + str(w))
        return True

    def _default_answers_path(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        return os.path.join(OUT_DIR,
                            "做题答案_%s.json"
                            % datetime.now().strftime("%Y%m%d_%H%M%S"))

    def _default_generate_path(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        return os.path.join(OUT_DIR,
                            "做题窗口_%s%s"
                            % (datetime.now().strftime("%Y%m%d_%H%M%S"),
                               self._out_ext()))

    def _dlg_open_answers(self):
        try:
            path = filedialog.askopenfilename(
                parent=self.root, title="打开答案 JSON",
                initialdir=self._dialog_dir(OUT_DIR),
                filetypes=[("答案 JSON", "*.json"), ("所有文件", "*.*")])
        except Exception as exc:
            self._warn("打不开「打开答案」对话框：\n%r" % (exc,))
            return
        if path:
            self.load_answers(path)

    def _dlg_save_answers(self):
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root, title="保存答案 JSON",
                defaultextension=".json",
                initialdir=self._dialog_dir(OUT_DIR),
                initialfile="做题答案_%s.json"
                            % datetime.now().strftime("%Y%m%d_%H%M%S"),
                filetypes=[("答案 JSON", "*.json")])
        except Exception as exc:
            self._warn("打不开「保存答案」对话框：\n%r" % (exc,))
            return
        if path:
            self.save_answers(path)

    # ------------------------------------------------------------ 生成（手动）
    # ------------------------------------------------------------ AI 自动作答
    def _llm_modules(self):
        import ai_prompt
        import llm_client
        return llm_client, ai_prompt

    def _dlg_ai_settings(self):
        """AI 模型设置：选服务商 → 填 API Key 即可（地址/模型自动带出）。"""
        try:
            llm_client, _ai_prompt = self._llm_modules()
        except Exception as e:
            self._warn("AI 模块不可用：%s" % e)
            return
        cfg = llm_client.config()
        provs = llm_client.provider_list()
        by_name = {p["name"]: p for p in provs}
        names = [p["name"] for p in provs]
        cur = llm_client.provider_by_id(cfg.get("provider") or "")
        if not cur or cur.get("name") not in by_name:
            cur = provs[0]

        top = tk.Toplevel(self.root)
        top.title("AI 模型设置")
        top.transient(self.root)
        top.resizable(False, False)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        frm = ttk.Frame(top, padding=14)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="模型服务商（选一个，地址和模型自动填好）").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 2))
        var_prov = tk.StringVar(value=cur["name"])
        prov_box = ttk.Combobox(frm, textvariable=var_prov, values=names,
                                state="readonly", width=56)
        prov_box.grid(row=1, column=0, columnspan=2, sticky="we", pady=(0, 8))

        ttk.Label(frm, text="接口地址（一般不用改；自定义时才填，填到 /v1）").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(0, 2))
        var_base = tk.StringVar(value=cfg.get("base_url") or "")
        ttk.Entry(frm, textvariable=var_base, width=58).grid(
            row=3, column=0, columnspan=2, sticky="we", pady=(0, 8))

        ttk.Label(frm, text="API Key（只存本机 llm.json，别外传）").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(0, 2))
        key_row = ttk.Frame(frm)
        key_row.grid(row=5, column=0, columnspan=2, sticky="we", pady=(0, 8))
        var_key = tk.StringVar(value=cfg.get("api_key") or "")
        ttk.Entry(key_row, textvariable=var_key, width=44, show="*").pack(
            side="left", fill="x", expand=True)
        btn_key = ttk.Button(key_row, text="去哪拿 Key…", width=12,
                             command=lambda: open_key())
        btn_key.pack(side="left", padx=(6, 0))

        ttk.Label(frm, text="模型（已按服务商选好；不对就点「获取模型」）").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(0, 2))
        model_row = ttk.Frame(frm)
        model_row.grid(row=7, column=0, columnspan=2, sticky="we", pady=(0, 8))
        var_model = tk.StringVar(value=cfg.get("model") or "")
        model_box = ttk.Combobox(model_row, textvariable=var_model, width=44,
                                 values=list(cur.get("models") or []))
        model_box.pack(side="left", fill="x", expand=True)
        btn_models = ttk.Button(model_row, text="获取模型", width=10,
                                command=lambda: fetch_models())
        btn_models.pack(side="left", padx=(6, 0))

        ttk.Label(frm, text="思考模式（正确率优先选「深度思考」，会慢一些）").grid(
            row=8, column=0, columnspan=2, sticky="w", pady=(0, 2))
        think_labels = [lab for _k, lab in llm_client.THINKING_MODES]
        think_by_label = {lab: k for k, lab in llm_client.THINKING_MODES}
        var_think = tk.StringVar(value=llm_client.THINKING_LABELS.get(
            cfg.get("thinking") or "auto", think_labels[1]))
        ttk.Combobox(frm, textvariable=var_think, values=think_labels,
                     state="readonly", width=56).grid(
            row=9, column=0, columnspan=2, sticky="we", pady=(0, 8))

        limits = ttk.Frame(frm)
        limits.grid(row=10, column=0, columnspan=2, sticky="we", pady=(0, 6))
        ttk.Label(limits, text="等待上限（秒）").pack(side="left")
        var_timeout = tk.StringVar(value="%.0f" % float(
            cfg.get("timeout") or 300))
        ttk.Spinbox(limits, textvariable=var_timeout, from_=30, to=1800,
                    increment=30, width=7).pack(side="left", padx=(4, 14))
        ttk.Label(limits, text="整份兜底 tokens").pack(side="left")
        var_tokens = tk.StringVar(value=str(int(
            cfg.get("max_tokens") or 8192)))
        ttk.Spinbox(limits, textvariable=var_tokens, from_=1024, to=100000,
                    increment=1024, width=8).pack(side="left", padx=(4, 14))
        ttk.Label(limits, text="每题 tokens").pack(side="left")
        var_q_tokens = tk.StringVar(value=str(int(
            cfg.get("question_max_tokens") or 3072)))
        ttk.Spinbox(limits, textvariable=var_q_tokens, from_=512, to=100000,
                    increment=512, width=8).pack(side="left", padx=(4, 0))

        ttk.Label(frm, text="「每题 tokens」是单道题的上限（上限 100000）：一道题写不完"
                            "只影响这一题，不会再因为某一题啰嗦把整份作业挤断。",
                  style="Muted.TLabel", wraplength=540,
                  justify="left").grid(row=11, column=0, columnspan=2,
                                       sticky="w", pady=(0, 6))

        status = ttk.Label(frm, text="", style="Muted.TLabel",
                           wraplength=540, justify="left")
        status.grid(row=12, column=0, columnspan=2, sticky="w", pady=(2, 0))
        btns = ttk.Frame(frm)
        btns.grid(row=13, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def set_status(text, bad=False):
            try:
                status.configure(
                    text=text,
                    foreground=(self.pal.get("danger") or "#C0392B") if bad
                    else (self.pal.get("muted") or "#6B7280"))
            except Exception:
                pass

        def err_text(e):
            hint = getattr(e, "hint", None)
            return str(e) + (("\n建议：" + hint) if hint else "")

        # ---- 异步执行：网络请求不能堵住界面 ----
        q = queue.Queue()

        def poll():
            done = None
            try:
                done, val, err = q.get_nowait()
            except queue.Empty:
                pass
            if done is not None:
                try:
                    if top.winfo_exists():
                        done(val, err)
                except Exception:
                    pass
            # 处理完一个结果也要继续排队，否则第二次点「测试连接」就没人收结果了
            try:
                if top.winfo_exists():
                    top.after(100, poll)
            except Exception:
                pass

        def run_async(work, done):
            def runner():
                try:
                    q.put((done, work(), None))
                except Exception as e:            # noqa: BLE001
                    q.put((done, None, e))
            threading.Thread(target=runner, daemon=True,
                             name="ai-settings").start()

        def open_key():
            p = by_name.get(var_prov.get()) or {}
            url = p.get("key_url") or ""
            if not url:
                messagebox.showinfo(
                    "自定义服务商", "自定义服务商没有固定入口，\n"
                    "去它的控制台复制 API Key 即可。", parent=top)
                return
            try:
                import webbrowser
                webbrowser.open(url)
                set_status("已在浏览器打开 %s 的 Key 页面。" % p.get("name"))
            except Exception as e:                # noqa: BLE001
                set_status("打开浏览器失败：%s\n地址：%s" % (e, url), True)

        def on_provider(_e=None):
            p = by_name.get(var_prov.get())
            if not p:
                return
            if p["id"] == "custom":
                model_box.configure(values=[])
                set_status("自定义：地址要填到 /v1（程序会自动补 "
                           "/chat/completions），模型名照服务商文档填。")
                return
            var_base.set(p["base_url"])
            vals = list(p.get("models") or [])
            model_box.configure(values=vals)
            if vals:
                var_model.set(vals[0])
            set_status("%s：去「去哪拿 Key…」复制 Key，粘贴到上面即可。"
                       % p["name"])

        def fetch_models():
            base = var_base.get().strip()
            key = var_key.get().strip()
            if not key:
                set_status("先填 API Key，再获取模型列表。", True)
                return
            btn_models.configure(state="disabled")
            set_status("正在向服务商获取模型列表…")

            def done(ids, err):
                btn_models.configure(state="normal")
                if err is not None:
                    set_status("获取模型失败：" + err_text(err), True)
                    return
                model_box.configure(values=ids)
                if var_model.get().strip() not in ids:
                    var_model.set(ids[0])
                set_status("共 %d 个模型，已选 %s；可下拉换一个。"
                           % (len(ids), var_model.get()))

            run_async(lambda: llm_client.list_models(base, key, timeout=20),
                      done)

        def test_conn():
            base = var_base.get().strip()
            key = var_key.get().strip()
            mdl = var_model.get().strip()
            if not key:
                set_status("先填 API Key，再测试连接。", True)
                return
            if not mdl:
                set_status("先选一个模型，再测试连接。", True)
                return
            try:
                wait = min(45.0, max(10.0, float(var_timeout.get())))
            except (TypeError, ValueError):
                wait = 30.0
            btn_test.configure(state="disabled")
            t0 = time.monotonic()

            def tick():
                if btn_test.cget("state") != "disabled":
                    return
                try:
                    set_status("正在测试：%s @ %s … 已等待 %d 秒（最长 %.0f 秒）"
                               % (mdl, base, time.monotonic() - t0, wait))
                    top.after(1000, tick)
                except Exception:
                    pass

            tick()

            def done(res, err):
                btn_test.configure(state="normal")
                if err is not None:
                    set_status("连接失败：" + err_text(err), True)
                    return
                set_status("连接成功：%s 回复「%s」，耗时 %d ms。"
                           % (res["model"], res["reply"] or "（空）",
                              res["elapsed_ms"]))

            run_async(lambda: llm_client.test_connection(
                base, key, mdl, timeout=wait), done)

        def save():
            base = var_base.get().strip()
            key = var_key.get().strip()
            mdl = var_model.get().strip()
            if not base:
                set_status("接口地址不能为空：选一个服务商即可自动填。", True)
                return
            if not key:
                set_status("还没有填 API Key。", True)
                return
            if not mdl:
                set_status("还没有模型名：点「获取模型」或手填。", True)
                return
            try:
                timeout = float(var_timeout.get())
                max_tokens = int(var_tokens.get())
                q_tokens = int(var_q_tokens.get())
            except (TypeError, ValueError):
                messagebox.showerror("数值不合法",
                                     "等待上限要是秒数，tokens 上限要是整数",
                                     parent=top)
                return
            if max_tokens > 100000 or q_tokens > 100000:
                max_tokens = min(max_tokens, 100000)
                q_tokens = min(q_tokens, 100000)
                set_status("上限超过 100000，已按 100000 保存。", True)
            if q_tokens > max_tokens:
                set_status("「每题 tokens」比「整份兜底」还大，按每题上限走没问题，"
                           "但整份兜底建议 ≥ 每题上限。", True)
            p = by_name.get(var_prov.get()) or {}
            think = think_by_label.get(var_think.get(), "auto")
            try:
                path = llm_client.save_config(
                    base, key, mdl, provider=p.get("id") or "custom",
                    timeout=timeout, max_tokens=max_tokens,
                    question_max_tokens=q_tokens, thinking=think)
            except Exception as e:                # noqa: BLE001
                messagebox.showerror("保存失败", str(e), parent=top)
                return
            self.log("AI 配置已保存：%s（%s / %s / %s / 等待 %.0f 秒 / "
                     "整份兜底 %d tokens / 每题 %d tokens）"
                     % (path, p.get("name") or "自定义", mdl,
                        llm_client.THINKING_LABELS.get(think, think),
                        timeout, max_tokens, q_tokens))
            messagebox.showinfo("已保存", "AI 配置已保存到：\n%s" % path,
                                parent=top)
            top.destroy()

        prov_box.bind("<<ComboboxSelected>>", on_provider)
        btn_test = ttk.Button(btns, text="测试连接", command=test_conn)
        btn_test.pack(side="left", padx=4)
        ttk.Button(btns, text="保存", command=save, style="Accent.TButton").pack(
            side="left", padx=4)
        ttk.Button(btns, text="取消", command=top.destroy).pack(side="left")
        set_status("%s：地址和模型已填好，只需粘贴 API Key。"
                   % (cur.get("name") or "自定义"))
        poll()                                    # 唯一的轮询循环，随窗口销毁结束
        top.grab_set()
        try:
            top.focus_force()
        except Exception:
            pass

    # ------------------------------------------------------------ 进度气泡
    # ------------------------------------------------------------ 提示层
    def _toast_color(self, kind):
        pal = self.pal or {}
        return {
            "success": pal.get("success", "#6E9E78"),
            "warn": pal.get("warn", "#C9A227"),
            "danger": pal.get("danger", "#D9675C"),
            "info": pal.get("accent", "#C97B4E"),
        }.get(kind or "info", pal.get("accent", "#C97B4E"))

    def _toast(self, text, ms=2600, kind="info"):
        """右上角轻提示：主色/语义色左边条 + 可手动关闭 + 淡出，不挡内容。

        相同文案不重复叠、不刷屏（只是把倒计时重置）。
        """
        try:
            pal = self.pal or {}
            if self._toast_after:
                try:
                    self.root.after_cancel(self._toast_after)
                except Exception:
                    pass
                self._toast_after = None
            win = self._toast_win
            if win is None or not win.winfo_exists():
                win = tk.Toplevel(self.root)
                win.overrideredirect(True)
                try:
                    win.attributes("-topmost", True)
                except Exception:
                    pass
                frame = tk.Frame(win, bg=pal.get("toast_bg", "#FFFFFF"),
                                 highlightthickness=1,
                                 highlightbackground=pal.get("toast_border",
                                                             "#EFE4D6"))
                frame.pack(fill="both", expand=True)
                stripe = tk.Frame(frame, width=3,
                                  bg=pal.get("accent", "#C97B4E"))
                stripe.pack(side="left", fill="y")
                lbl = tk.Label(frame, text="",
                               bg=pal.get("toast_bg", "#FFFFFF"),
                               fg=pal.get("text", "#3A322C"),
                               font=(self.font_family, 10),
                               justify="left", anchor="w",
                               padx=12, pady=9, wraplength=360)
                lbl.pack(side="left", fill="both", expand=True)
                close = tk.Label(frame, text="✕",
                                 bg=pal.get("toast_bg", "#FFFFFF"),
                                 fg=pal.get("faint", "#B5A89B"),
                                 font=(self.font_family, 9),
                                 padx=8, pady=9, cursor="hand2")
                close.pack(side="right", fill="y")
                close.bind("<Button-1>", lambda e: self._toast_hide())
                self._toast_win = win
                self._toast_label = lbl
                self._toast_stripe = stripe
                self._toast_frame = frame
                self._toast_close = close
            color = self._toast_color(kind)
            try:
                self._toast_stripe.configure(bg=color)
                self._toast_close.configure(
                    fg=pal.get("faint", "#B5A89B"))
            except Exception:
                pass
            self._toast_label.configure(text=text)
            win.update_idletasks()
            w, h = win.winfo_width(), win.winfo_height()
            # 固定右上角：不进工具栏、不压 PDF 内容区顶部（留 12px 边距）
            rx = self.root.winfo_rootx() + self.root.winfo_width()
            ry = self.root.winfo_rooty() + 64
            win.geometry("+%d+%d" % (max(0, rx - w - 22), max(0, ry)))
            try:
                win.attributes("-alpha", 1.0)
            except Exception:
                pass
            win.deiconify()
            win.lift()
            self._toast_after = self.root.after(ms, self._toast_hide)
        except Exception:
            pass

    def _toast_hide(self):
        self._toast_after = None
        win = self._toast_win
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
        except Exception:
            return
        # 淡出（系统关掉动画时立即隐藏）
        try:
            ms = _theme.motion_ms("fast", self.root) if _theme is not None else 120
        except Exception:
            ms = 120
        if ms <= 0:
            try:
                win.withdraw()
            except Exception:
                pass
            return
        steps = 6

        def step(i=1):
            try:
                win.attributes("-alpha", max(0.0, 1.0 - i / float(steps)))
            except Exception:
                pass
            if i >= steps:
                try:
                    win.withdraw()
                    win.attributes("-alpha", 1.0)
                except Exception:
                    pass
                return
            try:
                self.root.after(max(12, int(ms / steps)), lambda: step(i + 1))
            except Exception:
                pass

        step()

    def _bubble(self, text, x=None, y=None, ms=900):
        """鼠标旁的短暂小气泡（缩放百分比这类即时反馈），不拦截任何事件。"""
        try:
            pal = self.pal or {}
            win = getattr(self, "_bubble_win", None)
            if win is None or not win.winfo_exists():
                win = tk.Toplevel(self.root)
                win.overrideredirect(True)
                try:
                    win.attributes("-topmost", True)
                except Exception:
                    pass
                lbl = tk.Label(win, text="", bg=pal.get("text", "#3A322C"),
                               fg=pal.get("card", "#FFFFFF"),
                               font=(self.font_family, 9), padx=8, pady=3)
                lbl.pack()
                self._bubble_win = win
                self._bubble_label = lbl
            self._bubble_label.configure(text=text)
            win.update_idletasks()
            bw, bh = win.winfo_width(), win.winfo_height()
            if x is None or y is None:
                x = self.canvas.winfo_rootx() + self.canvas.winfo_width() // 2
                y = self.canvas.winfo_rooty() + 40
            else:
                x = self.canvas.winfo_rootx() + x
                y = self.canvas.winfo_rooty() + y
            win.geometry("+%d+%d" % (int(max(0, x + 14)),
                                     int(max(0, y - bh - 10))))
            win.deiconify()
            win.lift()
            if getattr(self, "_bubble_after", None):
                try:
                    self.root.after_cancel(self._bubble_after)
                except Exception:
                    pass
            self._bubble_after = self.root.after(ms, self._bubble_hide)
        except Exception:
            pass

    def _bubble_hide(self):
        self._bubble_after = None
        try:
            if getattr(self, "_bubble_win", None) is not None:
                self._bubble_win.withdraw()
        except Exception:
            pass


    def _ask_more_tokens(self, number, page, limit):
        """单题撞 tokens 上限：问一次，之后本轮作业都按这个答复走。

        以前每撞一次弹一次，长作业要连点好几个框；现在把答复记在
        ``self._token_answer`` 里（"double" 翻倍 / ("value", n) 固定值 /
        "skip" 跳过），后面的题直接套用，不再打扰。
        """
        memo = getattr(self, "_token_answer", None)
        if memo is not None:
            kind = memo if isinstance(memo, str) else memo[0]
            if kind == "skip":
                self.log("第 %s 页 第 %s 题又超上限：按上次的选择跳过（不再提示）。"
                         % (page + 1, number))
                return None
            if kind == "value":
                want = int(memo[1])
            else:
                want = 0
            # 记忆值必须比当前上限大才会触发重解，否则继续翻倍
            return max(int(limit) * 2, int(limit) + 1024, want)

        ans = messagebox.askyesnocancel(
            "这一题写不下了",
            "第 %s 页 第 %s 题 输出到 %d tokens 就被截断了，答案不完整。\n\n"
            "要加大上限重解吗？（选一次就记住，本次作业后面不再问）\n"
            "「是」= 这一题上限翻倍再解一次\n"
            "「否」= 自己填一个上限\n"
            "「取消」= 跳过这题，后面超限也自动跳过" % (page + 1, number, limit),
            parent=self.root)
        if ans is None:
            self._token_answer = "skip"
            self.log("已选择：本次作业后面再超上限就自动跳过。")
            return None
        if ans:
            self._token_answer = "double"
            self.log("已选择：后面超上限的题都自动翻倍重解，不再提示。")
            return max(int(limit) * 2, int(limit) + 1024)
        try:
            val = simpledialog.askinteger(
                "给这一题多少 tokens", "第 %s 页 第 %s 题的新上限：" % (page + 1, number),
                initialvalue=int(limit) * 2, minvalue=512, maxvalue=100000,
                parent=self.root)
        except Exception:
            val = None
        if not val or int(val) <= int(limit):
            return None
        self._token_answer = ("value", int(val))
        self.log("已选择：后面超上限的题都用 %d tokens 重解，不再提示。" % int(val))
        return int(val)

    def ai_solve(self):
        """一键 AI 作答：逐题调模型，解一题填一题，缓存已解题不重复花钱。"""
        if self._busy:
            self.log("正在忙，稍后再点。")
            return
        if not self.spec or not self.questions:
            self._warn("先打开作业页并自动划题，再点 AI 自动作答。")
            return
        try:
            llm_client, ai_prompt = self._llm_modules()
        except Exception as e:
            self._warn("AI 模块不可用：%s" % e)
            return
        if not llm_client.available():
            if messagebox.askyesno(
                    "还没有配置 AI 模型",
                    "没有检测到答题模型（API Key）。\n\n"
                    "现在去配置吗？\n（选一个服务商，把 API Key 粘进去即可）",
                    parent=self.root):
                self._dlg_ai_settings()
            return
        cfg = llm_client.public_config()
        self._ai_started = time.monotonic()
        self._ai_limit = float(cfg.get("timeout") or 300.0)
        self._ai_cancel = False
        self._token_answer = None       # 每轮重新问一次，之后就照这轮的答复走
        self._ai_progress = (0, 0)
        self._set_busy(True, "AI 正在逐题作答…（%s）" % cfg.get("model"))
        self.log("AI 逐题作答：%s @ %s（%s / 每题 %d tokens，超上限只问一次）"
                 % (cfg.get("model"), cfg.get("base_url"),
                    cfg.get("thinking_label") or "默认",
                    cfg.get("question_max_tokens")))

        import queue
        import threading

        self._ai_queue = queue.Queue()
        # 空白答题页模式下，提示词不再受原页那条「1 行答题区」限制
        prompt_spec = self.spec
        if self._answer_mode() == worksheet.ANSWER_MODE_BLANK:
            prompt_spec = dict(self.spec)
            prompt_spec["answer_mode"] = worksheet.ANSWER_MODE_BLANK

        qq = self._ai_queue
        cache = self._ai_cache
        total_holder = {"total": len(self.questions)}

        def on_event(kind, **info):
            qq.put(("event", kind, info, None))

        def ask_more_tokens(number, page, limit):
            if self._ai_cancel:
                return None
            holder = {"event": threading.Event(), "value": None}
            qq.put(("ask", "tokens", {"number": number, "page": page,
                                      "limit": limit}, holder))
            while not holder["event"].wait(0.2):
                if self._ai_cancel:
                    return None
            return holder["value"]

        def worker():
            try:
                got = llm_client.solve_worksheet_progressive(
                    prompt_spec, cache=cache, on_event=on_event,
                    ask_more_tokens=ask_more_tokens,
                    stop=lambda: self._ai_cancel)
                qq.put(("done", None, got, None))
            except Exception as e:                       # noqa: BLE001
                qq.put(("done", None, None, e))

        threading.Thread(target=worker, daemon=True, name="ai-solve").start()
        self.root.after(80, self._ai_poll)
        self.root.after(1000, self._ai_tick)

    def _ai_tick(self):
        """AI 作答期间每秒刷新一次已等待时间，避免用户以为程序卡死。"""
        if getattr(self, "_ai_queue", None) is None:
            return
        try:
            elapsed = time.monotonic() - self._ai_started
            done, total = self._ai_progress
            where = ("已解 %d/%d 题" % (done, total)) if total else "正在准备"
            self.status_label.configure(
                text="AI 正在作答… %s · 已等待 %d 秒（上限 %.0f 秒）"
                     % (where, int(elapsed), self._ai_limit))
        except Exception:
            pass
        try:
            self.root.after(1000, self._ai_tick)
        except Exception:
            pass

    def _ai_poll(self):
        """主线程轮询 AI 事件队列：跨线程只传 queue，避免 tkinter 线程安全问题。"""
        q = getattr(self, "_ai_queue", None)
        if q is None:
            return
        drain = 0
        while drain < 40:
            try:
                kind, sub, payload, holder = q.get_nowait()
            except Exception:
                break
            drain += 1
            if kind == "event":
                self._ai_event(sub, payload)
            elif kind == "ask":
                value = self._ask_more_tokens(payload["number"],
                                              payload["page"],
                                              payload["limit"])
                holder["value"] = value
                holder["event"].set()
            elif kind == "done":
                self._ai_queue = None
                self._ai_done(payload, holder)
                return
        try:
            self.root.after(100, self._ai_poll)
        except Exception:
            pass

    def _ai_event(self, kind, info):
        """把工作线程发来的进度事件翻成界面动作。"""
        idx = int(info.get("index") or 0)
        total = int(info.get("total") or 0)
        number = info.get("number")
        page = int(info.get("page") or 0)
        if total:
            self._ai_progress = (max(0, idx - (1 if kind in ("start",) else 0)),
                                 total)
        if kind == "start":
            try:
                self.status_label.configure(
                    text="AI 正在做第 %d/%d 题（第 %d 页 第 %s 题）…"
                         % (idx, total, page + 1, number))
            except Exception:
                pass
            return
        if kind == "done":
            ans = str(info.get("answer") or "")
            qid = None
            for q in self.questions:
                if str(q.get("number")) == str(number) or str(q.get("id")) == str(info.get("question")):
                    qid = str(q.get("id"))
                    break
            if qid is not None and ans.strip():
                self.answers[qid] = ans
                self._ai_used = True
                try:
                    self._rebuild_question_views()
                    self._sync_editor_from_current()
                    self._schedule_live_preview(True, 200)
                except Exception:
                    pass
            self._ai_progress = (idx, total)
            self._toast("已完成第 %d 页 第 %s 题（%d/%d）"
                        % (page + 1, number, idx, total))
            self.log("第 %d 页 第 %s 题 已完成（%d/%d，%s tokens，%.1f 秒）"
                     % (page + 1, number, idx, total, info.get("limit"),
                        (info.get("elapsed_ms") or 0) / 1000.0))
            return
        if kind == "cached":
            self._ai_progress = (idx, total)
            self.log("第 %d 页 第 %s 题 命中缓存，跳过" % (page + 1, number))
            return
        if kind == "token_limit":
            self.log("第 %d 页 第 %s 题 撞到 %s tokens 上限"
                     % (page + 1, number, info.get("limit")))
            return
        if kind == "skipped":
            self.log("第 %d 页 第 %s 题 未作答：%s"
                     % (page + 1, number, info.get("limit")))
            self._toast("第 %d 页 第 %s 题 跳过" % (page + 1, number), 1500)
            return

    def _ai_done(self, got, err):
        self._set_busy(False)
        if err is not None:
            hint = getattr(err, "hint", None)
            msg = str(err) + (("\n\n建议：" + hint) if hint else "")
            self.log("AI 作答失败：" + str(err))
            self._warn("AI 作答失败：\n" + msg)
            self._update_status()
            return
        answers = (got or {}).get("answers") or {}
        qs = [{"id": q.get("id"), "number": q.get("number")}
              for q in self.questions]
        try:
            matches, _w, _u, _m = worksheet.normalize_answers(answers, qs)
        except Exception:
            matches = {str(k): v for k, v in answers.items()}
        if not matches:
            self._warn("AI 返回的答案没有匹配到题目，请检查题号。")
            self._update_status()
            return
        filled = 0
        for qid, text in matches.items():
            if isinstance(text, str) and text.strip():
                self.answers[str(qid)] = text
                filled += 1
        if filled:
            self._ai_used = True
        self._rebuild_question_views()
        # 注意：不能走 select_question()——它会 _commit_editor()，
        # 把 AI 刚写入的当前题答案又用（旧的）空编辑器内容覆盖掉。
        try:
            idx = self.current if self.current is not None else 0
            if 0 <= idx < len(self.questions):
                self.current = int(idx)
                q = self.questions[self.current]
                self.page = int(q.get("page") or 0)
                self.generated_mode = False
                self._generated_img = None
                self.qlist.select(self.current)
                self._sync_editor_from_current()
                self._redraw_canvas()
        except Exception:
            pass
        self._update_status()
        self._schedule_live_preview(True, 80)
        meta = (got or {}).get("meta") or {}
        failed = (got or {}).get("failed") or {}
        short = (got or {}).get("token_short") or []
        cached_n = len((got or {}).get("cached") or [])
        self.log("AI 作答完成：%d 题（%s ms，模型 %s，缓存跳过 %d 题）"
                 % (filled, meta.get("elapsed_ms"), meta.get("model"), cached_n))
        if failed:
            self.log("未作答 %d 题：%s" % (len(failed), "、".join(
                "第%s题" % k for k in list(failed)[:10])))
            if short:
                self._warn("有 %d 题超出单题 tokens 上限没写完整：%s\n\n"
                           "可以在「AI 设置」里把「每题 tokens」调大，"
                           "再点一次「AI 自动作答」——已经解好的题会直接跳过。"
                           % (len(short), "、".join(str(x) for x in short[:10])))
        try:
            self.status_label.configure(
                text="AI 已答 %d 题%s · 可手动修改后点「生成手写作答」"
                     % (filled, ("（%d 题未完整）" % len(failed)) if failed else ""))
        except Exception:
            pass
        self._toast("AI 作答结束：%d 题完成%s"
                    % (filled, ("，%d 题待补" % len(failed)) if failed else ""),
                    2600)

    def _dlg_generate(self):
        """「另存为…」：按当前输出格式临时选位置，并把选择回填到界面。"""
        if not self.spec or not self.questions:
            self._warn("先打开作业页并自动划题。")
            return
        png = self._out_fmt() == "png"
        ext = ".png" if png else ".pdf"
        name = (self.var_outname.get() or self._stamped_name())
        root, cur = os.path.splitext(name)
        if cur.lower() in (".pdf", ".png", ".jpg", ".jpeg"):
            name = root + ext
        else:
            name += ext
        try:
            path = filedialog.asksaveasfilename(
                parent=self.root,
                title=("生成手写作答（另存图片）" if png
                       else "生成手写作答（另存 PDF）"),
                defaultextension=ext,
                initialdir=self._dialog_dir(),
                initialfile=name,
                filetypes=([("PNG 图片", "*.png")] if png
                           else [("PDF", "*.pdf")]))
        except Exception as exc:
            self._warn("打不开「另存为」对话框：\n%r\n\n"
                       "把输出目录改成已存在的文件夹，或直接点「生成」。" % (exc,))
            return
        if path:
            path = os.path.abspath(path)
            self.var_outdir.set(os.path.dirname(path))
            self.var_outname.set(os.path.basename(path))
            self._outname_custom = True
            self.generate(out_pdf=path, fmt=("png" if png else "pdf"))

    def _build_overrides(self, matched_ids):
        """按题目 id 给出字号/对齐覆盖：{qid: (size|None, align|None)}。"""
        overrides = {}
        for pg in (self.spec or {}).get("pages") or []:
            for q in pg.get("questions") or []:
                qid = str(q.get("id"))
                if qid not in matched_ids:
                    continue
                size = self.sizes.get(qid)
                align = self.aligns.get(qid)
                custom_size = (size is not None
                               and abs(float(size) - DEFAULT_SIZE_PT) > 1e-6)
                custom_align = (align in ("center", "right"))
                if custom_size or custom_align:
                    overrides[qid] = (float(size) if custom_size else None,
                                      align if custom_align else None)
        return overrides

    def generate(self, out_pdf=None, preview_png=None, fmt=None):
        """用户主动生成手写作答：按输出格式写 PDF，或逐页导出图片。"""
        if self._busy:
            self.log("正在忙，稍后再点。")
            return None
        if not self.spec or not self.questions:
            self._warn("先打开作业页并自动划题。")
            return None
        self._commit_editor()
        answers = {qid: text for qid, text in self.answers.items()
                   if (text or "").strip()}
        if not answers:
            self._warn("还没有填写答案：先在右侧编辑框里写几题，再点生成。")
            return None
        png_mode = str(fmt or self._out_fmt()).lower() == "png"
        if not out_pdf:
            out_pdf = self._default_generate_path()
        out_pdf = os.path.abspath(os.path.expanduser(os.path.expandvars(
            str(out_pdf))))
        root, cur = os.path.splitext(out_pdf)
        if png_mode:
            if cur.lower() not in (".png", ".jpg", ".jpeg"):
                out_pdf = root + ".png"
        elif cur.lower() != ".pdf":
            out_pdf = root + ".pdf"
        folder = os.path.dirname(out_pdf) or OUT_DIR
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as exc:
            self._warn("找不到输出目录，没法保存：\n%s\n\n%s\n\n"
                       "请点输出目录旁的文件夹按钮，换一个已存在的文件夹。"
                       % (folder, "%s: %s" % (type(exc).__name__, exc)))
            return None
        if not os.path.isdir(folder):
            self._warn("输出目录不是文件夹：\n%s\n\n"
                       "请点输出目录旁的文件夹按钮，换一个已存在的文件夹。"
                       % folder)
            return None
        lead = "图片" if png_mode else "PDF"
        self._set_busy(True, "正在生成手写%s（%d 题）…" % (lead, len(answers)))
        image_paths = []
        try:
            overrides = self._build_overrides(set(answers))
            shim = (make_page_model_shim(overrides)
                    if overrides else None)
            mode = self._answer_mode()
            paper = (self._paper_cfg()
                     if mode == worksheet.ANSWER_MODE_BLANK else None)
            if png_mode:
                image_paths, warnings, coverage = \
                    worksheet.render_answer_images(
                        self.spec, answers, out_png=out_pdf, page_model=shim,
                        answer_mode=mode, preferred_sizes=self.sizes,
                        ink=tuple(self.ink_rgb), paper=paper)
                generated = image_paths[0] if image_paths else out_pdf
            else:
                generated, warnings, coverage = worksheet.render_answers(
                    self.spec, answers, out_pdf=out_pdf, page_model=shim,
                    answer_mode=mode, preferred_sizes=self.sizes,
                    ink=tuple(self.ink_rgb), paper=paper)
        except Exception:
            tb = traceback.format_exc()
            self._set_busy(False)
            self._warn("生成失败：\n" + tb)
            self._update_status()
            return None
        self.generated_path = generated or out_pdf
        self.generated_paths = list(image_paths)
        self.generated_kind = "png" if png_mode else "pdf"
        if png_mode:
            self.preview_png_path = None
        self.last_coverage = coverage
        if png_mode:
            self.log("已生成 %d 张图片（%d/%d 题有答案，覆盖率 %.0f%%）："
                     % (len(image_paths), coverage.get("answered", 0),
                        coverage.get("questions", 0),
                        100.0 * float(coverage.get("coverage") or 0.0)))
            for path in image_paths[:20]:
                self.log("  " + path)
        else:
            self.log("已生成 PDF：%s（%d/%d 题有答案，覆盖率 %.0f%%）"
                     % (self.generated_path, coverage.get("answered", 0),
                        coverage.get("questions", 0),
                        100.0 * float(coverage.get("coverage") or 0.0)))
        for src, outs in (coverage.get("blank_pages") or {}).items():
            self.log("空白答题页：第 %d 页作业 → 输出第 %s 页"
                     % (int(src) + 1,
                        "、".join(str(int(x) + 1) for x in outs)))
        for w in warnings[:20]:
            self.log("[warning] " + str(w))
        self._record_history(answers, coverage)
        self._mark_dirty(False)
        self._toast("已生成%s：%d/%d 题有答案"
                    % ("图片" if png_mode else "手写作答",
                       coverage.get("answered", 0),
                       coverage.get("questions", 0)), kind="success")
        preview_page = self._first_answered_page(answers)
        self.page = preview_page
        self._generated_page = 0
        if png_mode:
            try:
                with Image.open(self.generated_path) as im:
                    self._generated_img = im.convert("RGB")
            except Exception:
                self._generated_img = None
                self.log("[warning] 图片预览失败：\n"
                         + traceback.format_exc())
        else:
            # 预览：渲染 PDF 里「第一道有答案的题」所在页；空白答题页模式下
            # 要换算成插入后的输出页号（源页后面多了空白页）。
            out_page = preview_page
            blank_map = (coverage or {}).get("blank_pages") or {}
            try:
                outs = (blank_map.get(preview_page)
                        or blank_map.get(str(preview_page)) or [])
                if outs:
                    out_page = int(outs[0])
            except Exception:
                out_page = preview_page
            self._generated_page = int(out_page)
            try:
                self._generated_img = self._render_pdf_page_image(
                    self.generated_path, out_page)
            except Exception:
                self._generated_img = None
                self.log("[warning] 生成预览失败：\n"
                         + traceback.format_exc())
            # 另存一张预览 PNG（可选，便于分享/核对；这是用户主动生成后的产物）
            if preview_png is None:
                preview_png = (os.path.splitext(self.generated_path)[0]
                               + "_预览.png")
            if preview_png and self._generated_img is not None:
                try:
                    folder = os.path.dirname(os.path.abspath(preview_png))
                    if folder:
                        os.makedirs(folder, exist_ok=True)
                    self._generated_img.save(preview_png)
                    self.preview_png_path = preview_png
                    self.log("预览 PNG：%s" % preview_png)
                except Exception:
                    self.log("[warning] 预览 PNG 保存失败：\n"
                             + traceback.format_exc())
        self.generated_mode = True
        self._set_busy(False)
        self._redraw_canvas()
        self._update_status()
        return self.generated_path


    # ------------------------------------------------------------ 做题历史
    def _history_load(self):
        try:
            return worksheet_history.load()
        except Exception:
            self.log("[warning] 读取做题历史失败：\n" + traceback.format_exc())
            return []

    def _dlg_history(self):
        """做题历史：回看成品，或把某次的答案/样式载回界面继续改。"""
        win = getattr(self, "_history_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    return
            except Exception:
                pass
            self._history_win = None
        top = tk.Toplevel(self.root)
        self._history_win = top
        top.title("做题历史")
        top.transient(self.root)
        top.configure(bg=self.pal.get("bg", "#F6EDDD"))
        try:
            top.minsize(660, 420)
            top.geometry("880x560")
        except Exception:
            pass

        wrap = ttk.Frame(top, padding=(14, 12))
        wrap.pack(fill="both", expand=True)
        head = ttk.Frame(wrap)
        head.pack(fill="x")
        ttk.Label(head, text="做题历史",
                  style=self._style("brand", "Brand.TLabel")).pack(side="left")
        self._hist_count = ttk.Label(
            head, text="", style=self._style("muted", "Muted.TLabel"))
        self._hist_count.pack(side="right")

        filter_row = ttk.Frame(wrap)
        filter_row.pack(fill="x", pady=(8, 6))
        ttk.Label(filter_row, text="筛选",
                  style=self._style("muted", "Muted.TLabel")).pack(side="left")
        self._hist_filter = tk.StringVar(value="")
        self._hist_search = ttk.Entry(filter_row,
                                      textvariable=self._hist_filter)
        self._hist_search.pack(side="left", fill="x", expand=True,
                               padx=(6, 0))
        self._hist_search.bind(
            "<KeyRelease>", lambda e: self._history_refresh_list())

        body = ttk.PanedWindow(wrap, orient="horizontal")
        body.pack(fill="both", expand=True)

        def _fit_history_sash(attempt=0):
            """列表固定约 360 逻辑 px；窗口还没布局时重试几次。"""
            try:
                width = body.winfo_width()
                if width <= 1:
                    if attempt < 8:
                        top.after(60, lambda: _fit_history_sash(attempt + 1))
                    return
                pos = int(min(max(300, 360 * max(1.0, float(self._dpi))),
                              max(240, width * 0.46)))
                body.sashpos(0, pos)
            except Exception:
                pass

        top.after(60, _fit_history_sash)
        left = ttk.Frame(body)
        body.add(left, weight=1)
        right = ttk.Frame(body)
        body.add(right, weight=1)

        list_frame = ttk.Frame(left)
        list_frame.pack(fill="both", expand=True)
        self._hist_list = tk.Listbox(
            list_frame, bd=0, relief="flat", highlightthickness=1,
            activestyle="none", exportselection=False,
            font=(self.font_family, 10),
            bg=self.pal.get("card", "#FFFCF4"),
            fg=self.pal.get("text", "#322C24"),
            selectbackground=self.pal.get("accent_soft", "#DBEFEE"),
            selectforeground=self.pal.get("text", "#322C24"))
        list_sb = ttk.Scrollbar(list_frame, orient="vertical",
                                command=self._hist_list.yview)
        self._hist_list.configure(yscrollcommand=list_sb.set)
        list_sb.pack(side="right", fill="y")
        self._hist_list.pack(side="left", fill="both", expand=True)
        self._hist_list.bind("<<ListboxSelect>>",
                             lambda e: self._history_show_selected())
        self._hist_list.bind("<Double-Button-1>",
                             lambda e: self._history_resume_selected())
        self._hist_list.bind("<Return>",
                             lambda e: self._history_resume_selected())
        self._hist_list.bind("<Delete>",
                             lambda e: self._history_delete_selected())

        detail_frame = ttk.Frame(right)
        detail_frame.pack(fill="both", expand=True, padx=(10, 0))
        self._hist_detail = tk.Text(
            detail_frame, wrap="word", bd=0, relief="flat",
            highlightthickness=1, state="disabled", height=14,
            padx=10, pady=8,
            font=(self.font_family, 10),
            bg=self.pal.get("card", "#FFFCF4"),
            fg=self.pal.get("text", "#322C24"))
        detail_sb = ttk.Scrollbar(detail_frame, orient="vertical",
                                  command=self._hist_detail.yview)
        self._hist_detail.configure(yscrollcommand=detail_sb.set)
        detail_sb.pack(side="right", fill="y")
        self._hist_detail.pack(side="left", fill="both", expand=True)

        foot = ttk.Frame(wrap)
        foot.pack(fill="x", pady=(10, 0))
        self._hist_btn_resume = self._button(
            foot, "载入并续做", self._history_resume_selected,
            self._style("accent_button", "Accent.TButton"),
            icon="history", tone="on_accent")
        self._hist_btn_resume.pack(side="left")
        self._hist_btn_open = self._button(
            foot, "打开成品", self._history_open_selected,
            self._style("button", "TButton"), icon="open")
        self._hist_btn_open.pack(side="left", padx=(6, 0))
        self._hist_btn_dir = self._button(
            foot, "打开位置", self._history_open_dir_selected,
            self._style("ghost_button", "Ghost.TButton"),
            icon="out", tone="muted")
        self._hist_btn_dir.pack(side="left", padx=(6, 0))
        self._button(foot, "关闭", self._history_close,
                     self._style("button", "TButton")).pack(side="right")
        self._hist_btn_clear = self._button(
            foot, "清空", self._history_clear,
            self._style("ghost_button", "Ghost.TButton"),
            icon="trash", tone="muted")
        self._hist_btn_clear.pack(side="right", padx=(0, 6))
        self._hist_btn_del = self._button(
            foot, "删除", self._history_delete_selected,
            self._style("ghost_button", "Ghost.TButton"),
            icon="trash", tone="muted")
        self._hist_btn_del.pack(side="right", padx=(0, 6))

        self._hist_records = self._history_load()
        self._hist_shown = []
        top.bind("<Escape>", lambda e: self._history_close())
        top.protocol("WM_DELETE_WINDOW", self._history_close)
        self._history_refresh_list()
        try:
            top.focus_force()
        except Exception:
            pass

    def _history_close(self):
        top = getattr(self, "_history_win", None)
        self._history_win = None
        if top is not None:
            try:
                top.destroy()
            except Exception:
                pass

    def _history_selected(self):
        lb = getattr(self, "_hist_list", None)
        if lb is None:
            return None
        try:
            sel = lb.curselection()
        except Exception:
            return None
        if not sel:
            return None
        index = int(sel[0])
        shown = getattr(self, "_hist_shown", [])
        return shown[index] if 0 <= index < len(shown) else None

    def _history_refresh_list(self, select_id=None):
        lb = getattr(self, "_hist_list", None)
        if lb is None:
            return
        if select_id is None:
            current = self._history_selected()
            select_id = current.get("id") if current else None
        query = ""
        if getattr(self, "_hist_filter", None) is not None:
            query = (self._hist_filter.get() or "").strip().lower()
        shown = [rec for rec in getattr(self, "_hist_records", [])
                 if not query or query in worksheet_history.search_blob(rec)]
        try:
            lb.delete(0, "end")
            for rec in shown:
                lb.insert("end", worksheet_history.summarize(rec))
        except Exception:
            pass
        self._hist_shown = shown
        index = None
        for i, rec in enumerate(shown):
            if select_id and str(rec.get("id")) == str(select_id):
                index = i
                break
        if index is None and shown:
            index = 0
        if index is not None:
            try:
                lb.selection_set(index)
                lb.activate(index)
                lb.see(index)
            except Exception:
                pass
        total = len(getattr(self, "_hist_records", []))
        try:
            self._hist_count.configure(
                text=("%d / %d 条" % (len(shown), total)) if query
                else ("共 %d 条" % total))
        except Exception:
            pass
        self._history_show_selected()
        self._history_sync_buttons()

    def _history_show_selected(self):
        widget = getattr(self, "_hist_detail", None)
        if widget is None:
            return
        rec = self._history_selected()
        if rec is None:
            query = ""
            if getattr(self, "_hist_filter", None) is not None:
                query = (self._hist_filter.get() or "").strip()
            if query and not getattr(self, "_hist_shown", []):
                text = "没有匹配「%s」的记录。" % query
            elif getattr(self, "_hist_records", []):
                text = "选中左侧一条记录查看详情。"
            else:
                text = ("还没有做题记录。\n\n"
                        "生成一次手写作答后会自动记在这里；\n"
                        "之后可以回看成品，也可以「载入并续做」。")
            self._history_set_detail(text)
            return
        text = worksheet_history.detail_text(rec)
        missing = [p for p in worksheet_history.output_paths(rec)
                   if p and not os.path.exists(p)]
        if missing:
            text += "\n\n⚠ 成品文件已不在原路径：\n" + "\n".join(missing[:3])
        self._history_set_detail(text)

    def _history_set_detail(self, text):
        widget = getattr(self, "_hist_detail", None)
        if widget is None:
            return
        try:
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("1.0", text)
            widget.configure(state="disabled")
        except Exception:
            pass

    def _history_sync_buttons(self):
        has = self._history_selected() is not None
        for name in ("_hist_btn_resume", "_hist_btn_open",
                     "_hist_btn_dir", "_hist_btn_del"):
            widget = getattr(self, name, None)
            if widget is None:
                continue
            try:
                widget.configure(state="normal" if has else "disabled")
            except Exception:
                pass
        widget = getattr(self, "_hist_btn_clear", None)
        if widget is not None:
            try:
                widget.configure(
                    state=("normal" if getattr(self, "_hist_records", [])
                           else "disabled"))
            except Exception:
                pass

    def _history_open_selected(self):
        rec = self._history_selected()
        if rec is None:
            return
        paths = [p for p in worksheet_history.output_paths(rec)
                 if p and os.path.exists(p)]
        if not paths:
            self._warn("这条记录的成品文件不在了：\n"
                       + ("\n".join(worksheet_history.output_paths(rec))
                          or "（没有记录成品路径）"))
            return
        try:
            os.startfile(paths[0])
        except Exception as exc:
            self._warn("打不开成品：%r" % (exc,))

    def _history_open_dir_selected(self):
        rec = self._history_selected()
        if rec is None:
            return
        paths = worksheet_history.output_paths(rec)
        folder = os.path.dirname(paths[0]) if paths else ""
        if not folder or not os.path.isdir(folder):
            self._warn("成品目录不存在：\n%s"
                       % (folder or "（没有记录路径）"))
            return
        try:
            os.startfile(folder)
        except Exception as exc:
            self._warn("打不开目录：%r" % (exc,))

    def _history_delete_selected(self):
        rec = self._history_selected()
        if rec is None:
            return
        if not messagebox.askyesno(
                "删除这条记录",
                "只删除历史记录，不删除已生成的文件。\n\n%s\n\n确定删除？"
                % worksheet_history.summarize(rec),
                parent=getattr(self, "_history_win", None) or self.root):
            return
        try:
            self._hist_records = worksheet_history.remove(rec.get("id"))
        except Exception:
            self._warn("删除历史记录失败：\n" + traceback.format_exc())
            return
        self._history_refresh_list()
        self.log("已删除一条做题历史：%s"
                 % worksheet_history.summarize(rec))

    def _history_clear(self):
        if not getattr(self, "_hist_records", []):
            return
        if not messagebox.askyesno(
                "清空做题历史",
                "清空全部 %d 条历史记录？\n（只删记录，不删除已生成的文件）"
                % len(self._hist_records),
                parent=getattr(self, "_history_win", None) or self.root):
            return
        try:
            worksheet_history.clear()
        except Exception:
            self._warn("清空做题历史失败：\n" + traceback.format_exc())
            return
        self._hist_records = []
        self._history_refresh_list()
        self.log("做题历史已清空。")

    def _history_resume_selected(self):
        rec = self._history_selected()
        if rec is None:
            self._hint("先选中一条做题历史")
            return
        self._history_resume(rec)

    def _history_resume(self, rec):
        """重新打开作业页，把这次记录的答案/字号/笔色/纸张灌回界面。"""
        win = getattr(self, "_history_win", None)
        src = str(rec.get("source") or "")
        src_ok = bool(src) and os.path.exists(src)
        if not src_ok:
            if not self.spec:
                self._warn("作业页已不在原路径：\n%s\n\n"
                           "先把这份作业页打开，再载入这次答案。"
                           % (src or "（记录里没有作业页路径）"))
                return
            if not messagebox.askyesno(
                    "作业页不在原路径",
                    "原作业页找不到：\n%s\n\n"
                    "要把这次答案套到当前打开的作业页吗？\n（按题号匹配）"
                    % src,
                    parent=win or self.root):
                return
        else:
            current = os.path.abspath(self.source) if self.source else ""
            if (not self.spec
                    or os.path.normcase(current)
                    != os.path.normcase(os.path.abspath(src))):
                if not self.load_source(src,
                                        numbers=(rec.get("numbers") or None)):
                    return
        filled = self._history_apply_answers(rec)
        self._history_apply_style(rec)
        self._rebuild_question_views()
        self._sync_editor_from_current()
        self._update_out_stats()
        self._update_status()
        self._invalidate_live()
        self._schedule_live_preview(True, 80)
        if win is not None:
            self._history_close()
        if filled <= 0:
            self._warn("这次历史记录里的答案没有匹配到当前作业页的题号"
                       "（当前 %d 题）。" % len(self.questions))
        else:
            self.log("已载入做题历史：%s（%d 题有答案）"
                     % (os.path.basename(src or self.source or "当前作业页"),
                        filled))
            self._hint("已载入历史记录：%d 题有答案，修改后可重新生成"
                       % filled, log=True)

    def _history_apply_answers(self, rec):
        """把历史里的答案/字号/对齐按题号（或 id）映射到当前版面。"""
        try:
            matches, _warn, _unmatched, _missing = \
                worksheet.normalize_answers(rec.get("answers") or {},
                                            self._questions_full())
        except Exception:
            matches = {}
        self.answers = {str(qid): str(text)
                        for qid, text in matches.items()
                        if str(text).strip()}
        key_to_id = {}
        for q in self.questions:
            try:
                key_to_id[str(self._display_key(q))] = str(q.get("id"))
            except Exception:
                continue
        self.sizes = {}
        for key, value in (rec.get("sizes") or {}).items():
            qid = key_to_id.get(str(key))
            if qid is None:
                continue
            try:
                self.sizes[qid] = round(float(value), 2)
            except (TypeError, ValueError):
                pass
        self.aligns = {}
        for key, value in (rec.get("aligns") or {}).items():
            qid = key_to_id.get(str(key))
            value = str(value or "").lower()
            if qid is not None and value in ("left", "center", "right"):
                self.aligns[qid] = value
        self.current = 0 if self.questions else None
        for i, q in enumerate(self.questions):
            if str(q.get("id")) in self.answers:
                self.current = i
                break
        if self.current is not None:
            self.page = int(self.questions[self.current].get("page") or 0)
        self.generated_mode = False
        self._generated_img = None
        self._generated_page = 0
        return len(self.answers)

    def _history_apply_style(self, rec):
        """把历史里的笔色/纸张/答案位置/输出格式灌回控件。"""
        ink = rec.get("ink")
        if isinstance(ink, (list, tuple)) and len(ink) >= 3:
            try:
                self.ink_rgb = tuple(max(0, min(255, int(v)))
                                     for v in ink[:3])
            except (TypeError, ValueError):
                pass
        paper = rec.get("paper") if isinstance(rec.get("paper"), dict) else {}
        size = str(paper.get("size") or "auto")
        self.paper_size = size if size in PM.PAPER_SIZES else "auto"
        self.paper_landscape = bool(paper.get("landscape"))
        material = str(paper.get("material") or "clean")
        if material in PM.PAPER_MATERIALS:
            self.paper_kind = material
        want_blank = (str(rec.get("answer_mode") or "").lower()
                      == worksheet.ANSWER_MODE_BLANK)
        changed = (self._answer_mode()
                   != (worksheet.ANSWER_MODE_BLANK if want_blank
                       else worksheet.ANSWER_MODE_INLINE))
        self.var_blank.set(want_blank)
        try:
            label = (PAPER_FOLLOW_LABEL if self.paper_size == "auto"
                     else PM.paper_size_label(self.paper_size))
            self.var_paper_size.set(label)
        except Exception:
            pass
        self.var_paper_land.set(self.paper_landscape)
        self._update_style_chips()
        self._sync_paper_controls()
        self._draw_paper_preview()
        kind = "png" if str(rec.get("kind") or "").lower() == "png" else "pdf"
        self.var_outfmt.set("图片 PNG" if kind == "png" else "PDF")
        self._on_out_format_change()
        out = str(rec.get("output") or "")
        if out:
            folder, name = os.path.split(out)
            if folder:
                self.var_outdir.set(folder)
            stem = os.path.splitext(name)[0]
            self.var_outname.set("%s_续做%s" % (stem, self._out_ext()))
            self._outname_custom = True
        if changed:
            self._on_answer_mode_change()

    def _record_history(self, answers, coverage):
        """生成成功后记一条历史；失败只写日志，不影响刚生成的成品。"""
        try:
            keyed_answers = {}
            keyed_sizes = {}
            keyed_aligns = {}
            for q in self.questions:
                qid = str(q.get("id"))
                key = str(self._display_key(q))
                text = answers.get(qid)
                if text is not None and str(text).strip():
                    keyed_answers[key] = str(text)
                if qid in self.sizes:
                    keyed_sizes[key] = self.sizes[qid]
                if qid in self.aligns:
                    keyed_aligns[key] = self.aligns[qid]
            rec = worksheet_history.make_record(
                source=self.source,
                output=self.generated_path or "",
                outputs=self.generated_paths,
                kind=self.generated_kind or "pdf",
                questions=int((coverage or {}).get("questions")
                              or len(self.questions)),
                answered=int((coverage or {}).get("answered")
                             or len(answers)),
                coverage=(coverage or {}).get("coverage"),
                answer_mode=self._answer_mode(),
                ink=self.ink_rgb,
                paper=self._paper_cfg(),
                answers=keyed_answers,
                sizes=keyed_sizes,
                aligns=keyed_aligns,
                numbers=(self.var_numbers.get() or "").strip(),
                pages=len((self.spec or {}).get("pages") or []),
                ai=self._ai_used,
                app_version=APP_VERSION)
            records = worksheet_history.add(rec)
            self.log("已记入做题历史（共 %d 条）：%s"
                     % (len(records),
                        worksheet_history.default_history_path()))
        except Exception:
            self.log("[warning] 做题历史写入失败：\n"
                     + traceback.format_exc())

    def _first_answered_page(self, answers):
        for pg in (self.spec or {}).get("pages") or []:
            for q in pg.get("questions") or []:
                if str(q.get("id")) in answers:
                    return int(pg.get("page") or 0)
        return 0

    def _render_pdf_page_image(self, pdf_path, page_idx, dpi=110):
        if _fitz is None:
            raise RuntimeError("没有 PyMuPDF，无法渲染生成预览")
        doc = _fitz.open(pdf_path)
        try:
            idx = max(0, min(int(page_idx), len(doc) - 1))
            page = doc[idx]
            zoom = float(dpi) / 72.0
            pix = page.get_pixmap(matrix=_fitz.Matrix(zoom, zoom),
                                  alpha=False)
            return Image.frombytes("RGB", (pix.width, pix.height),
                                   pix.samples)
        finally:
            doc.close()


# ======================================================================
# 入口
# ======================================================================
def main(argv=None):

    # === ZTi 授权校验（由 激活系统/tools/install_to_host.py 插入，勿手改）===
    from zti_lic import require as _zti_require
    _zti_require("ziti", ui="tk", argv=argv, app_version=APP_VERSION)
    # === ZTi 授权校验结束 ===
    parser = argparse.ArgumentParser(
        prog="做题窗口.py",
        description="独立的做题窗口：打开作业页 → 自动划题 → 手改答案 → 手动生成手写作答")
    parser.add_argument("--open", default=None,
                        help="启动后自动打开的作业页（PDF/图片）")
    parser.add_argument("--numbers", default=None,
                        help='扫描件题号，逗号分隔：--numbers "4.2.1,4.2.2"')
    parser.add_argument("--page", default="all",
                        help="分析页：all（默认）或页号（从 0 开始）")
    parser.add_argument("--smoke", action="store_true",
                        help="打包自检：无窗口构建一次后退出（打包测试用）")
    parser.add_argument("--ai-smoke", default=None, metavar="PDF",
                        help="打包自检：打开作业→AI 自动作答→写结果文件后退出")
    parser.add_argument("--selftest", default=None, metavar="PDF",
                        help="打包自检：打开作业→填答案→生成手写作答→写结果后退出")
    args = parser.parse_args(argv if argv is not None else None)
    if args.selftest:
        root = tk.Tk()
        root.withdraw()
        app = WorksheetWindow(root)
        app.live_preview_on = False
        ok = app.load_source(args.selftest, numbers=args.numbers)
        pdf = None
        if ok:
            for q in app.questions:
                app.answers[str(q.get("id"))] = "自检答案 220/10 = 22"
            pdf = app.generate(out_pdf=os.path.join(
                APP_BASE, "selftest_手写作答.pdf"))
        base = (os.path.dirname(sys.executable)
                if getattr(sys, "frozen", False) else APP_BASE)
        with open(os.path.join(base, "selftest_result.txt"), "w",
                  encoding="utf-8") as f:
            f.write("LOAD=%s\nQUESTIONS=%d\nPDF=%s\nPDF_OK=%s\n"
                    % (bool(ok), len(app.questions), pdf or "",
                       bool(pdf and os.path.exists(pdf)
                            and os.path.getsize(pdf) > 1000)))
        try:
            root.destroy()
        except Exception:
            pass
        return 0 if (ok and pdf and os.path.exists(pdf)) else 1
    if args.ai_smoke:
        root = tk.Tk()
        root.withdraw()
        app = WorksheetWindow(root)
        app.live_preview_on = False
        app.load_source(args.ai_smoke, numbers=args.numbers)
        app.ai_solve()
        import time as _time
        try:
            import llm_client as _llm
            _limit = float(_llm.config().get("timeout") or 300.0) + 30.0
        except Exception:
            _limit = 330.0
        t0 = _time.time()
        while app._busy and _time.time() - t0 < _limit:
            root.update()
            _time.sleep(0.05)
        for _ in range(40):
            root.update()
            _time.sleep(0.02)
        filled = sum(1 for v in app.answers.values() if (v or "").strip())
        base = (os.path.dirname(sys.executable)
                if getattr(sys, "frozen", False) else HERE)
        with open(os.path.join(base, "smoke_ai.txt"), "w",
                  encoding="utf-8") as f:
            f.write("AI_FILLED=%d\\nTOTAL=%d" % (filled, len(app.questions)))
        try:
            root.destroy()
        except Exception:
            pass
        return 0 if filled else 1
    root = tk.Tk()
    if args.smoke:
        root.withdraw()
        app = WorksheetWindow(root)
        app.live_preview_on = False
        root.update_idletasks()
        root.update()
        try:
            root.destroy()
        except Exception:
            pass
        base = (os.path.dirname(sys.executable)
                if getattr(sys, "frozen", False) else HERE)
        try:
            with open(os.path.join(base, "smoke_ws.txt"), "w",
                      encoding="utf-8") as f:
                f.write("SMOKE OK")
        except Exception:
            pass
        print("SMOKE OK")
        return 0
    app = WorksheetWindow(root)
    if args.open:
        root.after(80, lambda: app.load_source(args.open,
                                               numbers=args.numbers,
                                               page=args.page))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
