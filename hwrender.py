# -*- coding: utf-8 -*-
"""hwrender.py — 手写风格文本层渲染引擎（PDF-Layer 本地重建版）

设计目标：把一段文本渲染成「远看是手写」的透明 PNG，并可注回 PDF 原版面空白区。

相对交接稿 5 节的升级（对应 6.1 / 6.2）：
  6.1 同字异形：逐字独立采样 基线漂移 / 水平偏移 / 字号抖动 / 单字旋转 / 墨色深浅
  6.2 笔画层扰动：整行低频正弦弯曲 + 微剪切 + 行首宽行尾紧的字距渐变
  6.5 字形合并：使用 *-merged.ttf（已把 Ω φ √ ≈ ∠ ² ³ 等符号并入中文手写字体），
      不再需要逐字符回退 DejaVuSans，符号也是手写字形。

单位约定：外部坐标一律 pt；内部渲染 SCALE 倍超采样。
"""
import math
import os
import random
import re

from PIL import Image, ImageDraw, ImageFont

import fontcal
import formula
import handstroke

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")

# 基础参数只留一份：字号与超采样倍率在 fontcal 里定义（校准、公式层都用它）。
# 以前 fontcal.REF_PX=54、这里 12.4pt×4=49.6，两套数差 9%，字库一换就露馅。
SCALE = fontcal.SCALE          # 1pt = 4px
# 手写字要比印刷正文大一号：真人很难把字写得跟印刷体一样小、一样匀。
# 12.4pt 是「明显大于印刷体」又不夸张的值。
DEFAULT_SIZE_PT = fontcal.BASE_SIZE_PT

# 数字/拉丁/希腊字形（来自 ZTi-Sym 手写符号库）比汉字笔画略粗：
# 实测同字号下笔宽 4.5px vs 汉字 4.0px（4x 画布），整段看起来「数字发黑」。
# 渲染时对这类字形把 alpha 收边 SYMBOL_THIN px（4x 像素；0 = 关闭）。
# 只影响非汉字（数字/拉丁/希腊），汉字、标点、公式层不动。
# 2026-11-26 起设为 0：三套字库换成同一支笔后，实测笔宽都是 4px（见
# fontcal.pen_width_at），再收边反而让符号比汉字淡。用户反馈「浓厚不一致」。
SYMBOL_THIN = 0.0
DEFAULT_LINE_PT = 23.0         # 行距保持约 1.85 倍字号
INK = (16, 16, 18)             # 墨色 RGB：黑笔（alpha 逐字抖动）
PAGE_LEFT_PT = 64.0
PAGE_RIGHT_PT = 468.0
BLOCK_GAP_PT = 15.0
PAGE_BOTTOM_PT = 676.0         # 触发降字号重排的底限（页码在 ~690pt）

NO_LINE_START = "，。；、：？！）》」』”’%,.;:?!)]}"
NO_LINE_END = "（《「『“‘([{"


def _is_ascii_word_char(ch):
    """ASCII 字母/数字：这些字符组成的「词」不许从中间断开。"""
    return ch.isascii() and ch.isalnum()


def _no_break_between(prev, nxt):
    """这两个相邻 token 之间不许断行（比 NO_LINE_START/END 更强的一层）。

    用户反复反馈的「换行不对」，其实是三类具体毛病，全是**从中间断开**：

    1. 行首是空格 —— 断开处正好落在 ``$...$`` 与后面的单位之间，下一行顶格
       多一个空格，看起来像多缩进了一格；
    2. 数字和单位分家 —— ``600`` 在行尾、``mm`` 落到下一行行首（``22``/``A``
       同理）。数字+单位是一个整体，AI 写的物理量几乎都长这样；
    3. 英文/型号从中间劈开 —— ``3.6V``、``R1=10`` 这类串被切开后根本读不出来。

    这里按「token 对」直接禁止断点，比在 DP 里加罚分可靠：罚分只是变贵，
    阈值一变就又排得出来了（这就是「某些版本修好了、某些版本又坏了」的根因）。
    """
    prev = prev or ""
    nxt = nxt or ""
    if not nxt:
        return True
    # 1. 空格不进行首
    if not nxt.strip():
        return True
    # 2. ASCII 词内部不断：两侧都是字母/数字
    if _is_ascii_word_char(prev[-1]) and _is_ascii_word_char(nxt[0]):
        return True
    return False


def _strip_line(line):
    """去掉行首尾空格：断在空格旁时，行首会多一个空格，看起来像缩进。"""
    return (line or "").strip(" \t\u3000")


def _no_break_across_space(tokens, i):
    """跨一个空格判断「数字 单位」是否要粘住（tokens[i] 前是空格 token）。"""
    if i < 2:
        return False
    prev = tokens[i - 1]
    if prev and prev.strip():
        return False
    head = tokens[i - 2] or ""
    cur = tokens[i] or ""
    if not head or not cur:
        return False
    if _is_ascii_word_char(head[-1]) and _is_ascii_word_char(cur[0]):
        # 只粘「短的单位/型号」（mm, A, V, kg, ms…），长英文单词照常断
        return len(cur.strip()) <= 4
    return False
# 语义硬换行标记（U+2028）：worksheet 用它表达「一句话/一步算式写完，必须另起一行」。
# 不能复用 '\n' —— _paragraphs() 把单个 '\n' 当作编辑器软换行合并掉（见下方注释），
# 句号后就算插了 '\n' 也会被拼回同一行。这个字符只在作答排版链路里出现，
# 手写生成器里用户自己拖框排的文本不受影响。
HARD_BREAK = "\u2028"
# 「句末软断点」：一句话/一个算式写完的位置。排版时**优先**在这里断行，
# 但上一行还很空（<~70%）时允许下一句接着写，避免一句话只占半行、
# 后面一大片留白（用户反馈「句子突然中间断开、大片留白」）。
SOFT_BREAK = "\u2029"
_TILE_PAD = 6                   # 单字贴图四周的透明内边距（px），排版时不能算进字距
_JITTER_INFLATE = 0.02          # 逐字扰动（缩放/位移/防重叠右推）平均把行宽撑大的比例
_LINE_HEIGHT_RATIO = 1.85
# 行与行之间**墨迹**的最小间隙（px，4x 画布）。真人两行之间大约留
# 1/3 个字高（12.4pt 时 ≈15px），比它小就会显得挤；字号越大留得越多。
_LINE_GAP_PX = 8.0
_LINE_GAP_EM = 0.30
# 每行画布在墨迹上下各留的余量（px）。公式的实测 asc/desc 与真实墨迹会差
# 几像素，留出来才不会把分式的分子切掉。
_LINE_PAD = 6
# 小字号补笔宽的比例：1.0 = 完全补到正文笔宽。取 0.9 是因为 0.6 倍的角标
# 只有正文一半大，笔宽补满 4px 后笔画会糊住字孔（尤其 m、e 这类小字母），
# 3.6px 与正文 4px 肉眼几乎分不出来，字形还保得住。
_SMALL_PEN_RATIO = 0.9
# 墨迹高不到标准汉字高这一比例的「平字」（一、二…），要放在字身框中间而不是
# 压基线；否则「一」看起来就是一条下划线。
_FLAT_GLYPH_RATIO = 0.35

# ---- 上下标 ----
_SUP_SCALE = 0.60          # 上下标字号 = 正文 × 0.6
_SUP_RISE = 0.42           # 上标基线上移量（em）
_SUB_DROP = 0.12           # 下标基线下移量（em）
# 字体里本来就按「角标」画的字符。scanfont 建库时把墨迹底边当基线，
# 所以 ² ³ ° ′ ″ 这些原本该浮在上面的字，全被压到基线上了——
# 实测 ° 的 bbox 是 81..114（基线 114），而数字是 57..114，
# 也就是 ° 只有半个字高且坐在基线上，看着像字母 o（30° 被读成 30o/300）。
# 这里统一把它们抬起 0.38em，恢复到角标位置。
_RAISE_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹°′″ⁿ˚"
_RAISE_EM = 0.38

# 贴底标点：它们没有「字高」概念，只需坐在基线附近。
# 不能参与逐字高度闭环——闭环会把它们放大，底边跟着上移，
# 句号就会从底部浮到中间（用户反馈「句号没贴着底部」）。
# 全角中文标点（，。、；：？！…—～）也必须在这里：它们同样没有字高概念，
# 若走「按回退字体同字高度缩放」会被老 ZTi 的小标点带偏（实测全角冒号缩到 9px）。
_BOTTOM_MARKS = "。，、．,.;:…·；：？！—～－"

# 贴底小标点的目标高度（占汉字字身框的比例）。
# 建库时每个字都被缩放到同一个字身框，句号这种本来只有指甲盖大的标点也被
# 放大成「大圆圈」（用户反馈「句号太大」）。这里只压不放：量出来比目标高
# 10% 以上才缩，正常大小的标点不动。逗号/问号/叹号不在此表里，保持原样。
_MARK_TARGET_EM = {
    "。": 0.30, "．": 0.30,
    "、": 0.30,
    "；": 0.52, "：": 0.42,
}

# 纯文本里哪些字符改用公式渲染（与 $...$ 完全同源，保证粗细墨色一致）。
# 汉字不走——公式引擎的汉字来自字体度量，和手写汉字库风格不搭。
_FORMULA_CHARS = set(
    "0123456789"
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "+-−×÷=≠≈≡<>≤≥±∓·/\\"
    "()[]{}|.,;:!?"
    "αβγδεζηθικλμνξοπρστυφχψωΓΔΘΛΞΠΣΦΨΩ"
    "√∞∂∇∑∏∫∬°℃%‰"
)
# 这些字符在 LaTeX 里要转义
_TEX_ESCAPE = {"%": r"\%", "#": r"\#", "&": r"\&", "_": r"\_",
               "{": r"\{", "}": r"\}", "$": r"\$"}


def _formula_ready(ch):
    """该字符是否适合交给公式渲染。"""
    return ch in _FORMULA_CHARS


def _tex_char(ch):
    """把单个字符转成可安全解析的 LaTeX 片段。"""
    return _TEX_ESCAPE.get(ch, ch)       # 行距 = 字号 × 该比例（字号调大时行距自动跟随）

# 常见固定说法：换行时尽量不把它们从中间劈开（真人手写宁可挤一点也不拆词）。
# 不追求完整词典，只收本科理科作业里高频的搭配，避免 DP 为填满行而硬拆。
_PHRASES = (
    "三相电路", "线电压", "相电压", "相电流", "线电流", "有功功率", "无功功率",
    "视在功率", "功率因数", "星形联结", "三角形联结", "并联接入", "三相电源",
    "中性线", "阻抗", "电阻", "电感", "电容", "频率", "相位", "有效值",
    "最大值", "平均值", "瞬时值", "参考方向", "关联参考方向", "基尔霍夫",
    "节点电压", "回路电流", "叠加定理", "戴维南", "诺顿", "最大功率",
    "串联", "并联", "混联", "负载", "电源", "电路", "如图", "所示", "已知",
    "试求", "求", "解", "因此", "所以", "因为", "由于", "可得", "代入",
    "整理得", "即", "故", "则", "当", "若", "设", "令",
    # ---- 2026-11-29 扩充（用户反馈「拆词严重」）----
    "看进去", "进去", "出来", "起来", "下去", "上来", "过来", "回去",
    "进来", "开来", "得到", "可以", "可知", "解得", "化简", "整理",
    "电流源", "电压源", "受控源", "独立源", "储能元件", "时间常数",
    "等效电阻", "等效电路", "开路电压", "短路电流", "置零", "断路", "短路",
    "开路", "相量", "相量和", "中性线电流", "中线", "节点", "支路", "网孔",
    "回路", "内阻", "额定", "功率", "因数", "谐振", "暂态", "稳态",
    "放电", "充电", "感抗", "容抗", "导纳", "角频率", "相位差", "瞬时",
    "电压表", "电流表", "分压", "分流", "欧姆", "瓦特", "积分", "微分",
    "导数", "函数", "曲线", "坐标", "投影", "分量", "方向", "大小", "等于",
    "大于", "小于", "约等于", "同时", "此时", "然后", "最后", "首先",
    "其次", "注意", "根据", "按照", "表示", "计算", "结果", "答案", "方法",
    "步骤", "如果", "但是", "而且", "或者", "于是", "并且", "以及",
)


def _build_cut_table(phrases):
    """phrase 的每个切点 -> {右半段: [左半段, ...]}，查表 O(8) 次。"""
    table = {}
    for ph in phrases:
        for cut in range(1, len(ph)):
            table.setdefault(ph[cut:], []).append(ph[:cut])
    return table


_CUT_TABLE = _build_cut_table(_PHRASES)


def _split_word_len(left, right):
    """断裂处在 left|right 之间时，被切断的最长词长（0 = 没切断）。"""
    best = 0
    for k in range(1, min(len(right), 8) + 1):
        for ls in _CUT_TABLE.get(right[:k], ()):
            if left.endswith(ls):
                best = max(best, len(ls) + k)
    return best
_SYM_CP = set(ord(c) for c in "Ωφω√≈∠²³·×−°θΔΣπ±≤≥≠∞→∘⌀")

# ---- 汉字识别 / 基准字高 ----
# 手写汉字字库（ZTi-Han 等）只覆盖有限字表，缺字时按 han_fallback_fonts 回退；
# 回退字体与主字体的字高不同，需要一个「主字体汉字基准高」来对齐。
_CJK_REF_SAMPLE = "相电压功率流生电的"     # 366 字表内的常用字，用于量主字体汉字高度


def _is_plain_symbol(ch):
    """是否为「数字/拉丁/希腊」字形（这些来自 ZTi-Sym，笔画偏粗，需要收边）。"""
    return (ch.isascii() and ch.isalnum()) or ("\u0370" <= ch <= "\u03ff")


def _line_gap(px):
    """行与行之间墨迹的最小空隙（px）：固定 1pt 起，字号越大留得越多。"""
    return max(_LINE_GAP_PX, px * _LINE_GAP_EM)


def _thin_alpha_tile(img, amount):
    """把 RGBA 贴图按「笔画粗细自适应」调细（与公式层同一套口径）。

    只收粗笔画外沿；细笔画保持原样。amount：0=关闭，1=默认，越大越细。
    像素运算在 inkproc.thin_rgba，和公式层共用一份，避免两边漂移。
    """
    if amount <= 0:
        return img
    try:
        import inkproc
        return inkproc.thin_rgba(img, max(0.5, float(amount) * 2.0))
    except Exception:
        return img


def _is_cjk(ch):
    """是否表意汉字（只认基本区：回退链/校准都只针对这些字）。"""
    cp = ord(ch)
    return 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF


def _is_cjk_punct(ch):
    """全角中文标点/括号：本身占满字面或贴底，不能按「数字 0.86 倍」缩小。

    这些字符在换用回退字体量高度时若乘 0.86，括号会缩成 36px（正常 44px）。
    """
    cp = ord(ch)
    return (0x3000 <= cp <= 0x303F          # 、。〈〉《》「」【】〜
            or 0xFF01 <= cp <= 0xFF20       # ！＂＃…＠（全角半区）
            or 0xFF3B <= cp <= 0xFF40       # ［＼］＾＿｀
            or 0xFF5B <= cp <= 0xFF65       # ｛｜｝～…
            or 0x2018 <= cp <= 0x201F       # ‘’“”
            or cp in (0x2013, 0x2014, 0x2026, 0x00B7))



# ---------------------------------------------------------------- 字体管理
_font_cache = {}


def _registry_font(kind):
    """注册表里当前启用的字库主字体（没有就返回 None）。"""
    try:
        from fontlib import registry
        return registry.active_font(kind)
    except Exception:
        return None


def _pick_math_font(font_path):
    """给公式挑一款拉丁字形更清楚的手写字体。

    现在符号/拉丁都来自作者亲笔的 ZTi-Sym（204 字含全部 ASCII），
    公式优先用它；不再依赖任何第三方字体。找不到就退回正文字体。
    """
    cand = _registry_font("sym")
    if cand and os.path.exists(cand) \
            and os.path.abspath(cand) != os.path.abspath(font_path):
        return cand
    d = os.path.dirname(os.path.abspath(font_path))
    for rel in ("ZTi-Sym/pass2.ttf", os.path.join("..", "..", "字体输出",
                                                   "ZTi-Sym", "pass2.ttf")):
        p = os.path.normpath(os.path.join(d, rel))
        if os.path.exists(p) and os.path.abspath(p) != os.path.abspath(font_path):
            return p
    return font_path


def _ttf(path, px):
    key = (path, px)
    f = _font_cache.get(key)
    if f is None:
        f = ImageFont.truetype(path, px)
        _font_cache[key] = f
    return f


class Hand:
    """一套手写字体 + 渲染参数。"""

    def __init__(self, font_path, size_pt=DEFAULT_SIZE_PT, ink=INK,
                 jitter=1.0, seed=20261118, math_font_path=None,
                 variant_fonts=None, symbol_font_path=None,
                 han_fallback_fonts=None, punct_ref_font=None,
                 symbol_thin=SYMBOL_THIN):
        self.font_path = font_path
        self.size_pt = size_pt
        self.ink = ink
        self.jitter = jitter          # 全局扰动强度倍率，0 = 印刷体
        self.rng = random.Random(seed)
        # 公式里的拉丁字母/数字换一款字形更清楚的同族手写字体（默认龙藏体）：
        # 马善政楷书的连笔 I 会被读成 9，公式里 I（电流）出现频率极高，必须可辨。
        self.math_font_path = math_font_path or _pick_math_font(font_path)
        # ---- 同字多形：额外几套「真人笔迹」字库（字嗨写 4 遍 / scanfont 扫 4 张）----
        # 主字体恒为第 0 套，并始终作为换行与字距的度量基准：多套字库的 advance
        # 可能略有差异，若逐字按各自字宽度量，行宽会漂移、禁则也会错位。
        self.variant_fonts = [font_path]
        for p in (variant_fonts or []):
            if os.path.abspath(p) != os.path.abspath(font_path):
                self.variant_fonts.append(p)
        self._char_seen = {}          # 字符 -> 已出现次数（决定下一次用哪套）
        self._cmap_cache = {}         # 字体路径 -> Unicode 覆盖集合
        self._cjk_ref_cache = {}      # 字号 -> 主字体汉字基准墨迹高（px）
        # 汉字缺字回退链：主字体（手写 366 字表）里没有的字，依次用这些字体补，
        # 都补不到才回退到主字体（会渲染成空白/豆腐块，正常字表内的字不会走到这里）。
        self.han_fallback_fonts = [p for p in (han_fallback_fonts or [])
                                   if p and os.path.exists(p)]
        # 中文标点/括号的大小参照字体（旧默认是马善政）。手写汉字库和符号库都
        # 不含「同字不同套」的标点大小基准，括号若按回退字体量高度会缩水 20%；
        # 传旧默认字体进来，标点大小就与接入前一致。
        self.punct_ref_font = (punct_ref_font
                               if punct_ref_font and os.path.exists(punct_ref_font)
                               else None)
        self.symbol_font_path = symbol_font_path or self._pick_symbol_font(font_path)
        # 数字/拉丁/希腊收边量（4x 像素）；0 = 原始粗细
        self.symbol_thin = float(symbol_thin or 0.0)
        self._variants_active = True  # 风格一致性护栏，见 _check_style_consistency

    def _with_fallback(self, ch, path):
        """主字体缺字时换全字表字体（自写字库如 ZTi 只覆盖部分汉字）。

        自写字库通常只覆盖正文用到的几十上百个字；拿它当主字体时，
        未覆盖的字若直接渲染会得到 .notdef 豆腐块。这里统一回退到
        symbol_font_path（全字表 *-merged 字体）。variants 激活时
        _variant_for 已有同类回退，这里补上单套模式与度量路径的缺口。
        """
        c0 = self._cmap(path)
        if c0 is not None and ord(ch) not in c0:
            fb = self.symbol_font_path
            fc = self._cmap(fb)
            if fc is None or ord(ch) in fc:
                return fb
        return path

    def _pick_symbol_font(self, font_path):
        """挑一份「肯定含数学符号」的字体，供缺字时兜底。

        用户手写/扫描的字库通常只覆盖正文那几十个字，不会去描 Ω √ ∑ 这类符号；
        若主字体和变体字体都缺符号，笔迹化拿不到轮廓，会渲染出豆腐块。
        主字体若已含符号就直接用它；否则用注册表启用的符号库（ZTi-Sym，
        作者亲笔）。第三方合并字体已全部移出字库。
        """
        c = self._cmap(font_path)
        if c is not None and all(ord(s) in c for s in "Ω√≈"):
            return font_path
        cand = _registry_font("sym")
        if cand and os.path.exists(cand):
            return cand
        for p in (os.path.join(FONT_DIR, "ZTi-Sym", "pass2.ttf"),
                  os.path.normpath(os.path.join(
                      FONT_DIR, "..", "..", "字体输出", "ZTi-Sym", "pass2.ttf"))):
            if os.path.exists(p):
                return p
        return font_path

    def _cmap(self, path):
        """字库的 Unicode 覆盖集合，用于缺字回退；读不到则返回 None（不回退）。"""
        key = os.path.abspath(path)
        if key not in self._cmap_cache:
            try:
                from fontTools.ttLib import TTFont
                self._cmap_cache[key] = set(TTFont(path).getBestCmap() or {})
            except Exception:
                self._cmap_cache[key] = None
        return self._cmap_cache[key]

    def _variant_for(self, ch):
        """按「该字第几次出现」循环挑一套字库；自动跳过缺字的套。

        返回 None 表示沿用引擎默认的 _font_for(ch)（不启用同字多形）。
        拉丁字母/数字默认不参与循环：引擎专门让它们走 math_font_path 的硬笔
        写法以避免毛笔连笔刷体，这里不能把那条调参覆盖掉。

        注意：字库覆盖率不足时会被 _check_style_consistency 整体关掉——
        混排毛笔体（主字体）与硬笔体（ZTi）会明显风格割裂。
        """
        if not self._variants_active:
            return None
        if ch.isascii() and ch.isalnum():
            return None
        n = self._char_seen.get(ch, 0)
        self._char_seen[ch] = n + 1
        cp = ord(ch)
        usable = []
        for p in self.variant_fonts:
            c = self._cmap(p)
            if c is None or cp in c:
                usable.append(p)
        if not usable:
            # 所有套都缺这个字：回退到全字表保底字体，否则会渲染出豆腐块。
            fb = self.symbol_font_path
            fc = self._cmap(fb)
            usable = [fb if (fc is None or cp in fc) else self.font_path]
        return usable[n % len(usable)]

    def _check_style_consistency(self, text, threshold=0.75):
        """风格一致性护栏：字库风格不符或覆盖率不足时关掉多套循环。

        两道检查，风格指纹在前（更根本）：
        1. **风格指纹**：校准只能统一色号/粗细/字号，改不了书写工具。
           毛笔体的笔画有粗细起伏、墨迹占比高；硬笔体是等宽线、墨迹占比低。
           实测马善政 vs ZTi：笔画宽只有 0.36–0.45 倍、墨迹占比 0.29–0.41 倍，
           放大+膨胀只会得到「变粗的硬笔线」，风格照样割裂。
        2. **覆盖率**：ZTi 只覆盖 137 个汉字，未覆盖的字回退到主字体，同样割裂。

        任何一项不通过就整体退回单套（保持风格统一）。
        """
        if len(self.variant_fonts) <= 1:
            self._variants_active = False
            self.style_note = "单套模式"
            return 0.0

        # 1) 风格指纹：与主字体不是同一种书写工具就拒绝混排
        for p in self.variant_fonts[1:]:
            ok, why = fontcal.style_compatible(self.font_path, p)
            if not ok:
                self._variants_active = False
                self.style_note = "%s %s，已退回单套" % (os.path.basename(p), why)
                return 0.0

        # 2) 覆盖率
        cov = fontcal.coverage(self.variant_fonts, text)
        self._variants_active = cov >= threshold
        self.style_note = ("多套循环（覆盖率 %.0f%%）" % (cov * 100)
                           if self._variants_active
                           else "覆盖率仅 %.0f%%，已退回单套" % (cov * 100))
        return cov

    def reset_variants(self):
        """清空同字多形出现计数（同一 Hand 渲染多篇独立文档时调用）。"""
        self._char_seen.clear()

    # 6.1 每个字的独立形变参数
    def _char_params(self, ch, px):
        r = self.rng
        j = self.jitter
        return dict(
            # 上下起伏要克制：±0.8px 时每个字像各写各的，收到 ±0.3px 更像同一支笔
            dy=r.uniform(-0.3, 0.3) * j * SCALE / 4.0,
            dx=r.uniform(-0.6, 0.6) * j * SCALE / 4.0,
            scale=1.0 + r.uniform(-0.035, 0.035) * j,
            # 单字旋转要小：±1.2° 叠在整行剪切上会让字看起来「东倒西歪」
            rot=r.uniform(-0.22, 0.22) * j,
            # 墨色深浅抖动收窄：220–255 时同段落里有字明显偏淡，看起来「粗细不统一」
            alpha=int(r.uniform(242, 255) if j > 0 else 250),
            rgb=tuple(max(0, min(255, c + r.randint(-3, 3) * (1 if j > 0 else 0)))
                      for c in self.ink),
            adv_jit=r.uniform(-0.12, 0.12) * j,                # em
            seed=r.randrange(1 << 30),                         # 供符号笔迹采样用
        )

    def _char_tile(self, ch, px, p, font_path=None, body_px=None):
        """生成单个字符的贴图，返回 (RGBA 图, ox, oy)。

        同字多形时不同字库的同一字符高度差很大（实测 13~31%），
        轮换起来像「忽大忽小」而不是「同字异形」。所以这里做**贴图闭环**：
        画完量墨迹高度，与目标高度比，按比例调字号重画（最多 3 轮）。
        这样只保留笔迹差异，大小严格统一。

        body_px：正文（未缩小）的渲染字号。画角标时传正文 px 进来，
        贴图会把笔宽补回正文笔宽——同一支笔写的大字和小字，笔画一样粗。
        """
        body_px = body_px or px
        base = font_path or self._font_for(ch)
        if _is_cjk(ch):                 # 只对汉字做缺字回退；标点/数字保持原路径
            base = self._with_fallback(ch, base)
        cal = dict(fontcal.params_for(base))
        is_cjk = _is_cjk(ch)
        # 主字体自身可能有 size_scale（手写汉字库的字面只有 0.64 em，要放大到与
        # 旧默认马善政体同样的观感大小）。量目标高度必须用「放大后」的字号，
        # 否则闭环会把数字/符号的目标压小一圈。
        main_scale = fontcal.params_for(self.font_path).get("size_scale", 1.0) or 1.0
        # 两个参照字号，别混：
        # · ref_cjk_px：主字体**实际渲染**的字号（汉字要和主字体自己的字高比）；
        # · ref_px：旧默认（马善政，size_scale=1）的字号。数字/符号/标点的目标
        #   高度一直是在这个字号下量的，换成新手写汉字后不能跟着放大 1.38 倍，
        #   否则数字会比以前大一圈。
        ref_cjk_px = max(4, int(round(px * main_scale)))
        ref_px = max(4, int(round(px)))

        # 目标高度：基准字体在参照字号下这个字的墨迹高。
        # 汉字 ×1.0；数字/符号 ×0.86（中文手写里数字通常比汉字略小）；标点 ×1.0。
        target_h = None
        # 小标点按「占字身框的比例」定大小（见 _MARK_TARGET_EM），只在偏大时缩。
        mark_t = _MARK_TARGET_EM.get(ch)
        if mark_t:
            target_h = mark_t * fontcal.HAN_INK_EM * px
        ratio = (1.0 if (is_cjk or ch in _BOTTOM_MARKS or _is_cjk_punct(ch))
                 else fontcal.ASCII_HEIGHT_RATIO)
        # 贴底标点：不做「按回退字体同字高」的闭环，避免被老 ZTi 的小标点带偏
        # （实测逗号会缩到 7px）。符号字库本来就是同一个人写的，大小直接信它
        # 自己的校准；只有显式给了 _MARK_TARGET_EM 的才按比例收一点。
        if base != self.font_path and ch in _BOTTOM_MARKS:
            pass
        elif base != self.font_path:
            try:
                if is_cjk:
                    # 汉字：优先对齐主字体「同一个字」的高度；字表外的字主字体没有，
                    # 就对齐主字体汉字中位高（回退字体只补字形，大小仍跟主字体一致）。
                    tgt = fontcal.ink_height_at(self.font_path, ch, ref_cjk_px)
                    if not tgt:
                        tgt = self._cjk_ref_h(ref_cjk_px)
                else:
                    # 数字/符号：主字体（手写汉字库）通常不含这些字符，
                    # 依次退到回退字体，在**旧默认字号**下量「同一个字」的高度作基准。
                    # 中文标点/括号有专门的大小参照字体（旧默认字体）时优先用它，
                    # 否则括号会比接入前小 20%（缩到 42px，正常 52px）。
                    ref = (self.punct_ref_font if (_is_cjk_punct(ch)
                                                   and self.punct_ref_font)
                           else self._ref_font_for(ch))
                    tgt = (fontcal.ink_height_at(ref, ch, ref_px)
                           if ref is not None else None)
                if tgt:
                    target_h = tgt * ratio
                    cal["size_scale"] = cal["size_scale"] * fontcal.glyph_scale(base, ch)
            except Exception:
                target_h = None

        boost = 1.0
        tile = None
        ox = oy = 0.0
        k = 1.0
        for attempt in range(3):
            size = max(4, int(round(px * p["scale"] * boost * cal["size_scale"] * k)))
            tile, ox, oy = self._render_glyph_tile(ch, size, p, base, cal, px,
                                                   body_px)
            if tile is None:
                return None, 0, 0
            if target_h is None or attempt == 2:
                break
            bb = tile.getbbox()
            if bb is None:
                break
            got = bb[3] - bb[1]
            if got <= 0:
                break
            if mark_t and got < target_h:     # 标点只压不放
                break
            ratio = target_h / got
            if abs(ratio - 1.0) <= 0.04:      # 差 4% 以内就够了
                break
            k *= ratio
            k = max(0.5, min(2.5, k))
        return tile, ox, oy

    def _render_glyph_tile(self, ch, size, p, base, cal, px, body_px=None):
        """按给定字号画一次贴图（不含量高闭环）。"""
        # 合并字体里的数学符号是印刷体轮廓，走「骨架 → 变宽笔道」重绘
        if handstroke.available(ch):
            sym_path = base
            c = self._cmap(base)
            if c is not None and ord(ch) not in c:
                sym_path = self.symbol_font_path
            tile, ox, oy = handstroke.tile(
                ch, size, self.ink + (p["alpha"],), sym_path,
                seed=p.get("seed", 0))
            if tile is not None:
                return fontcal.finish_tile(tile, ox, oy, cal)
        f = _ttf(base, size)
        try:
            l, t, r, b = f.getbbox(ch)
        except Exception:
            return None, 0, 0
        pad = _TILE_PAD
        w = max(1, r - l) + pad * 2
        h = max(1, b - t) + pad * 2
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.text((pad - l, pad - t), ch, font=f, fill=p["rgb"] + (p["alpha"],))
        if abs(p["rot"]) > 0.05:
            img = img.rotate(p["rot"], resample=Image.BICUBIC, expand=True)
        # 数字/拉丁/希腊：ZTi-Sym 的笔画比汉字略粗，这里收掉一点边
        if self.symbol_thin > 0 and _is_plain_symbol(ch):
            img = _thin_alpha_tile(img, self.symbol_thin)
        # 字形在「主字体 advance」内居中，避免字距忽紧忽松
        if cal["size_scale"] != 1.0:
            base_adv = _ttf(self.font_path, int(round(px))).getlength(ch)
            cur_adv = f.getlength(ch)
            if cur_adv > 0 and abs(cur_adv - base_adv) > 0.5:
                l = l + (base_adv - cur_adv) / 2.0
        # ox/oy 是「相对笔位」偏移，单位是**画布 px**：贴图是按渲染字号
        # （可能乘过 size_scale）画出来的位图，贴回画布时是 1:1 像素，
        # 不能再除以 size_scale（除过一次会让放大过的字库整体下沉：
        # 实测汉字下沉 13px，行距被吃掉）。垂直方向按**基线对齐**：
        # 主字体 ascent 与字形字体 ascent 的差要补回来，否则放大过的字库
        # 因为 ascender 高于主字体而浮起来/沉下去。
        asc_base = _ttf(self.font_path, max(4, int(round(px)))).getmetrics()[0]
        asc_font = f.getmetrics()[0]
        # 同一支笔：角标/压小的标点按字号等比变细了（0.6 倍角标只剩 2.4px），
        # 和正文 4px 的笔画一比就像换了支细笔。补回笔宽，并补一点墨色
        # （小字边缘占比高，平均 alpha 天生偏低）。
        try:
            ref_font_px = (body_px or px) * (cal.get("size_scale", 1.0) or 1.0)
            # 句号这类小标点是「圈」，加粗会把中间的孔糊死；标点只缩不放粗。
            if ref_font_px > size + 1 and ch not in _MARK_TARGET_EM:
                pen_em = fontcal.pen_em_ratio(base,
                                              max(4, int(round(ref_font_px))))
                shrink = min(1.0, max(0.0, 1.0 - size / ref_font_px))
                img = fontcal.thicken_alpha(
                    img, _SMALL_PEN_RATIO * pen_em * (ref_font_px - size) / 2.0,
                    gain=1.0 + min(0.08, 0.12 * shrink))
        except Exception:
            pass
        # 「一」这类只有一两笔横的平字：建库时墨迹底边被对齐到基线，
        # 于是它贴着行底，看起来像一条下划线（用户反馈「一 就贴底了」）。
        # 真人写「一」是落在字身框中间的，所以这里把它的墨迹在汉字字身框里居中。
        lift = 0.0
        if _is_cjk(ch) and os.path.abspath(base) == os.path.abspath(self.font_path):
            band = fontcal.HAN_INK_EM * px
            ink_h = b - t
            if 0 < ink_h < band * _FLAT_GLYPH_RATIO:
                lift = (band - ink_h) / 2.0
        return fontcal.finish_tile(img, pad - l,
                                   pad - t + (asc_font - asc_base) + lift, cal)

    def _font_for(self, ch):
        """拉丁字母/数字用「正常人笔写」的字体，汉字用毛笔手写体。

        马善政楷书的拉丁小写是连笔刷体（`a` 带大尾巴、`g` 是单层圈），
        正常人写不出来；龙藏体的拉丁是规整的硬笔写法，更像日常手写。
        所以正文里 ASCII 字母数字走 math_font_path，CJK 仍走 font_path。

        汉字走手写字库时，字表外的字（入/总/部…）主字体没有，
        按 han_fallback_fonts 依次回退，避免渲染成空白。
        """
        if ch.isascii() and ch.isalnum():
            return self.math_font_path
        if _is_cjk(ch) and self.han_fallback_fonts:
            ref = self._ref_font_for(ch)
            if ref is not None:
                return ref
        return self.font_path

    def _ref_font_for(self, ch):
        """量目标字高/取字形用的基准字体：主字体有这个字就用主字体，
        没有就按回退链找到第一个有它的字体；全都没有返回 None。
        """
        c = self._cmap(self.font_path)
        if c is None or ord(ch) in c:
            return self.font_path
        for fb in self.han_fallback_fonts:
            fc = self._cmap(fb)
            if fc is None or ord(ch) in fc:
                return fb
        return None

    def _cjk_ref_h(self, px):
        """主字体在给定字号下的汉字基准墨迹高（中位，px）。

        用于缺字回退/变体字形对齐：手写汉字库不含拉丁/数字，
        量不到「同一个字」的高度，就用主字体汉字的中位高当目标。
        """
        key = max(4, int(round(px)))
        if key in self._cjk_ref_cache:
            return self._cjk_ref_cache[key]
        cm = self._cmap(self.font_path)
        vals = []
        for ch in _CJK_REF_SAMPLE:
            if cm is not None and ord(ch) not in cm:
                continue
            h = fontcal.ink_height_at(self.font_path, ch, key)
            if h:
                vals.append(h)
        val = sorted(vals)[len(vals) // 2] if vals else None
        self._cjk_ref_cache[key] = val
        return val

    # ------------------------------------------------------ 换行与标点悬挂
    def wrap(self, text, width_pt):
        """按「行尾参差最小」做换行（动态规划），而不是贪心塞满。

        两种断点（2026-11-29 起区分）：
          · **HARD_BREAK**：AI 自己换的行（一步一行）——必须另起一行；
          · **SOFT_BREAK**：句末/算式算完的位置——**优先**在这里断，但上一行
            还空着时允许下一句接着写。以前句末一律硬断，短句子句句独占一行，
            页面上到处是半行留白；现在长句会接着上一行写，只在快写满时才断。
        同一段（硬断行块）内所有句子一起做 DP，按「行尾空白² + 句中断行罚
        －句末断行奖」挑最优切法。
        """
        px = self.size_pt * SCALE
        font = _ttf(self.font_path, int(round(px)))
        # 逐字扰动会把实际行宽撑大几个百分点，换行时按同一比例预留，
        # 否则渲染出来会越过列宽（旧版就是因此每行右侧被裁掉约三成）。
        max_px = width_pt * SCALE / (1.0 + _JITTER_INFLATE * self.jitter)
        lines = []
        for chunk in (text.split(HARD_BREAK) if HARD_BREAK in text else (text,)):
            if not chunk.strip():
                continue
            for para in _paragraphs(chunk):
                if not para.strip():
                    lines.append("")
                    continue
                tokens, soft = [], set()
                for piece in para.split(SOFT_BREAK):
                    if not piece.strip():
                        continue
                    toks = _tokenize(piece)
                    # 超宽原子（长 $...$ 公式、长数字串）先拆开，否则 DP 只能
                    # 把它整行放下 → 块比列宽还宽 → 末尾几个字写到纸外。
                    toks = self._explode_wide_tokens(toks, font, px, max_px)
                    tokens.extend(toks)
                    if tokens:
                        soft.add(len(tokens))     # 这一句结束处 = 优先断点
                if tokens:
                    lines.extend(self._wrap_para(tokens, font, px, max_px, soft))
        return lines

    def _explode_wide_tokens(self, tokens, font, px, max_px):
        """把「一个原子就比列宽还宽」的 token 拆成能放下的几段。

        以前 `_wrap_para` 对这种情况是「允许大幅超出列宽」，`render_block`
        再把画布加宽去兜——整块就比答题区宽，排版时从左边起画，末尾直接写到
        纸外（用户反馈「有一句太长到屏幕外」）。这里在换行前就拆掉：
        公式只在顶层 `= , + -` 等分隔处断（不切进 {}、不切断 \\command），
        普通文本按字符断。
        """
        out = []
        for tk in tokens:
            if len(tk) <= 1 or self._token_width(tk, font, px) <= max_px:
                out.append(tk)
                continue
            out.extend(self._split_wide_token(tk, font, px, max_px))
        return out

    def _split_wide_token(self, tk, font, px, max_px):
        """单个超宽 token → 若干段（每段尽量 ≤ max_px）。"""
        if not _is_formula(tk):
            # 普通文本（长数字串/长英文串）：按字符贪心切
            parts, cur = [], ""
            for ch in tk:
                if cur and self._text_width(cur + ch, px) > max_px:
                    parts.append(cur)
                    cur = ch
                else:
                    cur += ch
            if cur:
                parts.append(cur)
            return parts
        disp = _is_display_formula(tk)
        body = tk[2:-2] if disp else tk[1:-1]
        opener, closer = ("$$", "$$") if disp else ("$", "$")
        pieces, cur = [], ""
        for atom in _tex_atoms(body):
            trial = cur + atom
            cut = False
            if cur and atom[0] not in "^_)]}":
                try:
                    cut = (self._token_width(opener + trial + closer, font,
                                             px) > max_px)
                except Exception:
                    cut = False          # 量不出来就别断（断了也是非法公式）
            if cut:
                pieces.append(cur)
                cur = atom
            else:
                cur = trial
        if cur:
            pieces.append(cur)
        out = []
        for p in pieces:
            if not p.strip():
                continue
            try:                          # 断出来的每一段都得能渲染
                self._token_width(opener + p + closer, font, px)
            except Exception:
                return [tk]
            out.append(opener + p + closer)
        return out or [tk]

    def _wrap_para(self, tokens, font, px, max_px, soft=None):
        """单段落的最优换行：cost = Σ(行尾空白)² + 拆词惩罚，末行空白按 0.25 权重。

        为什么要加拆词惩罚：只优化「行宽均匀」会排出很机械的结果——为了填满行，
        它会把「三相电路」「功率因数」这种固定说法从中间劈开，而真人手写到行尾
        宁可挤一点也会把词写完（用户反馈原话）。
        """
        n = len(tokens)
        if not n:
            return []
        soft = soft or set()
        widths = [self._token_width(tk, font, px) for tk in tokens]

        # 允许在 i 前断行的条件：不是行首禁则字符，且 i-1 不是行尾禁则字符
        def can_break(i):
            if i <= 0 or i >= n:
                return True
            tk = tokens[i]
            prev = tokens[i - 1]
            if tk and tk[0] in NO_LINE_START:
                return False
            if prev and prev[-1] in NO_LINE_END:
                return False
            # 空格不进行首；数字与单位、ASCII 型号不从中间劈开
            if _no_break_between(prev, tk):
                return False
            if _no_break_across_space(tokens, i):
                return False
            return True

        def split_word_len(j):
            """在 j 处断行会切断的词长（0 = 没切断）。"""
            return _split_word_len("".join(tokens[max(0, j - 8):j]),
                                   "".join(tokens[j:j + 8]))

        def break_penalty(j, slack_ratio=0.0):
            """拆词惩罚：行越满越重，行很空时不罚（宁可拆词也要填满）。"""
            if j <= 0 or j >= n:
                return 0.0
            if slack_ratio > 0.30:
                return 0.0
            ln = split_word_len(j)
            if not ln:
                return 0.0
            fade = 1.0 - max(0.0, slack_ratio) / 0.30
            return (max_px * max_px * (0.02 + 0.015 * ln)
                    * (0.35 + 0.65 * fade))

        # 标点后是天然断点：在这里断行给一点奖励，行就不会为了多塞几个字
        # 硬把一个词劈开（用户反馈「句子突然中间断开」的多半是这种）。
        _GOOD_BREAK = "，。；：、！？,;:!?"
        _GOOD_TAIL = "）)】」』”’"

        def break_bonus(j):
            if j <= 0 or j >= n:
                return 0.0
            prev = tokens[j - 1]
            if not prev:
                return 0.0
            if prev[-1] in _GOOD_BREAK:
                return max_px * max_px * 0.012
            if prev[-1] in _GOOD_TAIL:
                return max_px * max_px * 0.008
            return 0.0

        INF = float("inf")
        best = [INF] * (n + 1)
        back = [0] * (n + 1)
        best[0] = 0.0
        over_allow = max_px * 0.03          # 允许的轻微超出（刚好差一点的长句）
        for i in range(1, n + 1):
            w = 0.0
            for j in range(i - 1, -1, -1):
                w += widths[j]
                if w > max_px * 1.35:      # 再往前只会更宽，剪枝
                    break
                if not can_break(j):
                    continue
                if best[j] == INF:
                    continue
                slack = max_px - w
                if slack < -over_allow:
                    # 只有「这一行就是一个不可拆的原子（公式）」时才允许大幅超出
                    if i - j > 1:
                        continue
                    cost = max_px * max_px * 2.0
                elif slack < 0:
                    ratio = (-slack) / max(1.0, over_allow)
                    cost = ratio * ratio * max_px * max_px * 0.6
                else:
                    # 末行略降权：真人写完一句就停，不会为了填满而硬拉长
                    weight = 0.35 if i == n else 1.0
                    cost = weight * slack * slack
                # 句末断点：优先；句中断行：小罚（只在接近满行时才起作用）
                if i < n and j > 0:
                    if j in soft:
                        cost -= max_px * max_px * 0.035
                    else:
                        cost += max_px * max_px * 0.006
                # 孤行：末行只剩一两个字，宁可从前一行挪一点过来
                if i == n and j > 0 and (n - j) <= 2:
                    cost += max_px * max_px * 0.20
                # 末行太空（<30%）也不行：那是「一句还没写完就断掉」
                if i == n and j > 0 and w < max_px * 0.30:
                    cost += max_px * max_px * 0.15
                cost += break_penalty(j, (slack / max_px) if max_px else 0.0)
                cost -= break_bonus(j)
                total = best[j] + cost
                if total < best[i]:
                    best[i] = total
                    back[i] = j
        if best[n] == INF:                 # 兜底：放不下就退回贪心
            return self._wrap_greedy(tokens, font, px, max_px)
        cuts, i = [], n
        while i > 0:
            cuts.append(i)
            i = back[i]
        cuts.append(0)
        cuts.reverse()
        return [_strip_line("".join(tokens[cuts[k]:cuts[k + 1]]))
                for k in range(len(cuts) - 1)]

    def _wrap_greedy(self, tokens, font, px, max_px):
        lines, cur = [], ""
        for tk in tokens:
            if cur and self._token_width(cur + tk, font, px) > max_px:
                lines.append(_strip_line(cur))
                cur = tk
            else:
                cur += tk
        if cur:
            lines.append(_strip_line(cur))
        return lines

    # -------------------------------------------------------- 公式支持
    def _advance(self, ch, px):
        """单字前进宽度（px）。拉丁字母/数字走 math_font_path，汉字走 font_path。

        必须和 _font_for / _char_tile 保持一致：
        · 字体要一致（正文 ASCII 用龙藏体渲染，若按马善政量宽度字距会错位）
        · 字号要一致（fontcal 会把某些字体放大 1.3–1.5 倍，advance 不跟着放大
          就会出现「数字挤在一起」——实测 380V 的 3 和 8 几乎粘连）
        """
        if _formula_ready(ch):
            try:
                return formula.measure(_tex_char(ch), px, self.font_path, self.ink,
                                       self.math_font_path)[0]
            except Exception:
                pass
        path = self._font_for(ch)
        # 缺字回退要与 _char_tile 一致：.notdef 只有 0.6em，按它量宽
        # 会让含未覆盖字的行宽被低估，渲染后越出列宽。（只处理汉字，标点/数字保持原路径）
        if _is_cjk(ch):
            path = self._with_fallback(ch, path)
        p = fontcal.params_for(path)
        scale = p.get("size_scale", 1.0)
        adv = _ttf(path, max(4, int(round(px * scale)))).getlength(ch)
        # adv_scale 只收字距、不改字形：手写汉字库按整格等宽（advance=1000），
        # 放大到马善政字高后字距会松得离谱，靠它把步进收回到正常字距。
        return adv * p.get("adv_scale", 1.0)

    def _advance_formula(self, ch, px):
        """字符走公式渲染时的前进宽度。"""
        try:
            return formula.measure(_tex_char(ch), px, self.font_path, self.ink,
                                   self.math_font_path)[0]
        except Exception:
            return self._advance(ch, px)

    def _advance_with(self, ch, px, font_path):
        """按**实际使用的那套字体**量前进宽度。

        多套字库模式下，同一字符每出现一次可能换一套字体，各套 advance 不同
        （新字库窄、主字体宽）。若一律按主字体量，纯文本数字会出现明显间隙
        （实测 380 渲染成 3 8 0），而公式里却紧凑——两边不一致。
        """
        if not font_path or os.path.abspath(font_path) == os.path.abspath(self.font_path):
            return self._advance(ch, px)
        p = fontcal.params_for(font_path)
        scale = p.get("size_scale", 1.0)
        # 逐字校准可能再调一点，advance 要跟着
        scale *= fontcal.glyph_scale(font_path, ch)
        adv = _ttf(font_path, max(4, int(round(px * scale)))).getlength(ch)
        return adv * p.get("adv_scale", 1.0)

    def _text_width(self, s, px):
        return sum(self._advance(ch, px) for ch in s)

    def _token_width(self, tk, font, px):
        """一个 token 的排版宽度：普通文本按字宽累加，$...$ 交给公式层量。"""
        if _is_formula(tk):
            disp = _is_display_formula(tk)
            body = tk[2:-2] if disp else tk[1:-1]
            return formula.measure(body, px, self.font_path, self.ink,
                                   self.math_font_path, display=disp)[0]
        return self._text_width(tk, px)

    # -------------------------------------------------------- 渲染一个块
    def _line_box(self, line, font, px):
        """返回一行所需的 (宽, 基线以上, 基线以下)，公式会撑高行框。"""
        asc, desc = font.getmetrics()
        # 字库自带的 ascender 不一定包得住字形（自建库常把 ascender 写死 800，
        # 而写大的字能到 1.1 em）——不兜底的话行的上半截会被画布裁掉，
        # 用户看到的就是「有的字缺上半截」。这里用字体轮廓的真实范围兜底。
        try:
            sc = fontcal.params_for(self.font_path).get("size_scale", 1.0) or 1.0
            ext = fontcal.font_ink_extent(self.font_path)
            if ext:
                asc = max(asc, (ext[0] + 0.02) * px * sc)
                desc = max(desc, (-ext[1] + 0.02) * px * sc)
        except Exception:
            pass
        w = 0.0
        for kind, val in _atoms(line):
            if kind in ("f", "d"):
                fw, fa, fd = formula.measure(val, px, self.font_path, self.ink,
                                             self.math_font_path,
                                             display=(kind == "d"))
                w += fw
                asc = max(asc, fa)
                desc = max(desc, fd)
            elif kind == "c" and _formula_ready(val):
                fw, fa, fd = formula.measure(_tex_char(val), px, self.font_path,
                                             self.ink, self.math_font_path)
                w += fw
                asc = max(asc, fa)
                desc = max(desc, fd)
            elif kind in ("^", "_"):
                # 上下标按缩小字号量宽；上标会抬高行框上沿
                spx = px * _SUP_SCALE
                w += sum(self._advance(c, spx) for c in val)
                if kind == "^":
                    asc = max(asc, asc * _SUP_SCALE + px * _SUP_RISE)
                else:
                    desc = max(desc, desc * _SUP_SCALE + px * _SUB_DROP)
            else:
                w += self._advance(val, px)
        return w, asc, desc

    def render_block(self, text, width_pt=None, size_pt=None, line_pt=None):
        """返回 (RGBA Image, 宽pt, 高pt)。line_pt 不传时按字号自动算（1.85 倍）。"""
        if size_pt:
            self.size_pt = size_pt
        # 手写里不写「计算机斜杠」：a/b → 公式分式，其它除号 → ÷。
        # 放在这里，而不是让每个调用方自己处理：GUI、做题、预览都走本函数。
        text = humanize_division(text)
        width_pt = width_pt or (PAGE_RIGHT_PT - PAGE_LEFT_PT)
        # 风格一致性护栏：多套字库覆盖不到正文时关掉循环，避免毛笔/硬笔混排
        # （硬换行标记只是排版控制符，不参与覆盖率统计，否则会误判成缺字）
        self._check_style_consistency(
            text.replace(HARD_BREAK, "").replace(SOFT_BREAK, ""))
        lines = self.wrap(text, width_pt)
        px = self.size_pt * SCALE
        font = _ttf(self.font_path, int(round(px)))
        # 行距跟随字号：行距 = 字号 × 1.85（显式传 line_pt 则优先用它）。
        # 这是**最小行距**；含分式/根号的行按实际墨迹再加高（见 _stack_lines）。
        if line_pt:
            base_lh = float(line_pt) * SCALE
        else:
            base_lh = self.size_pt * _LINE_HEIGHT_RATIO * SCALE

        metrics = [self._line_box(line, font, px) if line else (0.0, 0.0, 0.0)
                   for line in lines]
        # 画布宽度先给足：逐字扰动/防重叠右推会让实际墨迹比估算宽几 pt。
        est = max([m[0] for m in metrics] + [width_pt * SCALE])
        W = int(math.ceil(est + 0.02 * px * 8 + 24))
        for attempt in range(3):
            rendered, need_w = self._layout_lines(lines, metrics, font, px,
                                                  base_lh, W)
            if need_w < W - 1 or attempt == 2:
                break
            W = int(max(W + 48, need_w + 24))   # 顶到右缘，加宽重排
        out = self._stack_lines(rendered, base_lh, W, px)
        bb = out.getbbox()
        if bb:
            # 右侧留 6px 白边：贴着画布边缘会被误看成「字被切了」
            out = out.crop((0, 0, min(out.width, bb[2] + 6),
                            min(out.height, bb[3] + 2)))
        return out, out.size[0] / SCALE, out.size[1] / SCALE

    def _layout_lines(self, lines, metrics, font, px, base_lh, W):
        """逐行渲染并量出**真实墨迹**范围，返回 ([item|None], 最右墨迹)。

        item = (行图, 图内基线, 墨迹顶, 墨迹底)，顶/底相对基线（顶为负）。
        行图先按估算的 asc/desc 给高度，画完再量——估算与真实差几像素时，
        以真实墨迹为准，这样行距永远不会压到笔画。
        """
        out, need_w = [], 0
        for i, line in enumerate(lines):
            if not line:
                out.append(None)
                continue
            _w, asc, desc = metrics[i]
            pad = _LINE_PAD
            h = int(math.ceil(asc + desc + 2 * pad + 8))
            base = int(round(asc + pad))
            img = self._render_line(line, font, px, base, W / SCALE, h)
            bb = img.getbbox()
            if bb is None:
                out.append(None)
                continue
            ink_top = bb[1] - base
            ink_bot = bb[3] - base
            need_w = max(need_w, bb[2])
            # 行距按**真实墨迹**算。asc 只是防裁的画布余量（自建库要留很高），
            # 不能拿它去排行距，否则每行都会被撑开（实测 5 行多出 23pt）。
            if bb[1] <= 1:                       # 顶到画布边：可能被裁，退回估算
                ink_top = min(ink_top, -asc)
            if bb[3] >= img.height - 1:          # 底边同理
                ink_bot = max(ink_bot, desc)
            out.append((img, base, ink_top, ink_bot))
        return out, need_w

    def _stack_lines(self, rendered, base_lh, W, px):
        """按实测墨迹排垂直位置：上一行墨迹底 + 间隙 + 本行墨迹顶。

        旧算法把「超出基准行距的部分」打 0.8 折，再把基线钉在行框 0.78 处——
        含分式/根号的行一高，分子就顶进上一行；估算的 asc 与真实墨迹再差几
        像素，压笔画就成了常态。现在改成先画、量墨迹、再落位：
            行距 = max(基准行距, 上一行墨迹底 + 本行墨迹顶 + 间隙)
        普通文本行仍是 1.85 倍字号；公式行自动让开，字号越大让得越多。
        """
        gap = _line_gap(px)
        # 每行 0–2px 的正向抖动：真人写不出机械等距，但不能是负值（会压笔画）。
        jitter = [self.rng.uniform(0.0, 2.0) * max(0.0, self.jitter)
                  for _ in rendered]
        placed = []           # (行图, 贴图 y)
        prev = None           # (基线 y, 墨迹底)
        cursor = 0.0
        for i, item in enumerate(rendered):
            if item is None:
                cursor = (prev[0] + base_lh) if prev else (cursor + base_lh)
                prev = None
                continue
            img, base, top, bot = item
            if prev is None:
                b = cursor - top + 2.0
            else:
                b = max(prev[0] + base_lh,
                        prev[0] + prev[1] + (-top) + gap + jitter[i])
            placed.append((img, int(round(b - base))))
            prev = (b, bot)
            cursor = b
        height = (cursor + (prev[1] if prev else 0)) + 3
        canvas = Image.new("RGBA", (W, max(1, int(math.ceil(height)))),
                           (0, 0, 0, 0))
        for img, top_y in placed:
            canvas.alpha_composite(img, (0, top_y))
        return canvas

    def measure_block(self, text, width_pt=None, size_pt=None, line_pt=None):
        """只算尺寸、不落像素：与 render_block 用同一套行距规则。

        给「答题区放不放得下」预估用（worksheet.estimate_answer_height）。
        比真实渲染略高 2–6px（按估算 asc/desc 算），正好当安全余量。
        返回 (宽 pt, 高 pt, 行数)。
        """
        if size_pt:
            self.size_pt = size_pt
        text = humanize_division(text)
        width_pt = width_pt or (PAGE_RIGHT_PT - PAGE_LEFT_PT)
        lines = self.wrap(text, width_pt)
        px = self.size_pt * SCALE
        font = _ttf(self.font_path, int(round(px)))
        base_lh = (float(line_pt) * SCALE if line_pt
                   else self.size_pt * _LINE_HEIGHT_RATIO * SCALE)
        max_w = 0.0
        cursor, prev, first_b, last_top, last_bot = 0.0, None, None, 0.0, 0.0
        for line in lines:
            if not line:
                cursor = (prev[0] + base_lh) if prev else (cursor + base_lh)
                prev = None
                continue
            w, asc, desc = self._line_box(line, font, px)
            max_w = max(max_w, w)
            top, bot = -(asc + 2), desc + 2
            if prev is None:
                b = cursor - top + 2.0
            else:
                b = max(prev[0] + base_lh,
                        prev[0] + prev[1] + (-top) + _line_gap(px))
            if first_b is None:
                first_b = b
            last_top, last_bot = top, bot
            prev = (b, bot)
            cursor = b
        if first_b is None:
            return max_w / SCALE, base_lh / SCALE, len(lines)
        # 返回的是「下一段该从哪儿开始」的推进高度：最后一行至少再往下让一整行
        # 行距（单行答案 = 1 个行距 22.9pt @12.4pt），但最后一行本身要是很高
        # （分式/根号），也要把它的墨迹算进去，否则下一段会压上来。
        height = (cursor - first_b) + max(base_lh, -last_top + last_bot + 2)
        return max_w / SCALE, height / SCALE, len(lines)

    def _render_line(self, line, font, px, baseline, width_pt, line_h):
        W = int(width_pt * SCALE)
        lh = int(line_h)
        img = Image.new("RGBA", (W, lh), (0, 0, 0, 0))
        ascent = font.getmetrics()[0]
        # 每行起笔位置：极其微小的左右偏移（±1.2px≈±0.3pt），只为打散「每行左端齐平」的机械感。
        # 加 2px 基底偏移，避免负值时贴图左边被画布裁掉。
        x = 2.0 + self.rng.uniform(-1.2, 1.2) * self.jitter
        atoms = _atoms(line)
        n = max(1, len(atoms))
        right = -1e9
        for k, (kind, val) in enumerate(atoms):
            if kind in ("f", "d"):
                # 公式整体当一个原子：不可拆、不与前后字重叠。
                # 公式层**固定用主符号字体**（pass2），不参与 4 套轮换：
                #   · 轮换会让同一条公式每次渲染换一套笔迹、字号跟着 size_scale 跳；
                #   · 排版宽度（_line_box / _token_width）本来就是按主动 math_font
                #     量的，绘制换一套会出现「量一套画另一套」的宽度误差。
                # 正文里的单字（数字/字母）仍照旧轮换，保留同字异形。
                disp = (kind == "d")
                used_f = self.math_font_path
                fw, _fa, _fd = formula.measure(val, px, self.font_path, self.ink,
                                               used_f, display=disp)
                if x < right:
                    x = right
                formula.draw(img, val, x, baseline, px, self.font_path, self.ink,
                             used_f, display=disp)
                right = x + fw
                x += fw
                continue
            if kind in ("^", "_"):
                # 上标 / 下标：整组按 0.6 倍字号渲染，基线抬高/压低
                spx = px * _SUP_SCALE
                shift = -px * _SUP_RISE if kind == "^" else px * _SUB_DROP
                for c in val:
                    p2 = self._char_params(c, spx)
                    tile2, ox2, oy2 = self._char_tile(c, spx, p2,
                                                      self._variant_for(c),
                                                      body_px=px)
                    if tile2 is None:
                        continue
                    bb2 = tile2.getbbox()
                    if bb2 is None:
                        continue
                    if x < right:
                        x = right
                    img.alpha_composite(
                        tile2,
                        (int(round(x - ox2)), int(round(baseline + shift - oy2))))
                    right = x - ox2 + bb2[2]
                    x += self._advance(c, spx) * p2["scale"]
                continue
            ch = val
            if ch.isspace():
                # 空格必须占位。以前贴图量不到墨迹就 continue，x 不前进，
                # 「由 $\frac…$ 得」会被挤成「由\frac…得」——公式和汉字、
                # 公式和后面的字贴在一起，看起来像重叠。
                x += max(self._advance(ch, px), px * 0.18)
                continue
            if _formula_ready(ch):
                # 走公式渲染：与 $...$ 同源，粗细墨色一致。
                # 关键：把轮换选中的那套字体传给公式层，否则公式固定用
                # math_font_path（pass2），4 套轮换等于没生效。
                tex = _tex_char(ch)
                used_f = self._variant_for(ch) or self.math_font_path
                fw, _fa, _fd = formula.measure(tex, px, self.font_path, self.ink,
                                               used_f)
                if x < right:
                    x = right
                formula.draw(img, tex, x, baseline, px, self.font_path, self.ink,
                             used_f)
                right = x + fw
                x += fw
                continue
            p = self._char_params(ch, px)
            used = self._variant_for(ch)
            tile, ox, oy = self._char_tile(ch, px, p, used)
            if tile is None:
                continue
            bb = tile.getbbox()          # 贴图内的真实墨迹范围（旋转后也算得准）
            if bb is None:
                continue
            # 6.2 字距渐变：行首略宽，行末略紧
            drift = (0.06 - 0.12 * (k / n)) * px * self.jitter
            # 字距按「实际贴图宽度」算，而不是字体 advance：
            # _char_tile 里有闭环放大（对齐字高），字体 advance 不含这部分，
            # 两者脱节就会出现纯文本数字间的空隙（380 渲染成 3 8 0）。
            # 贴图四周有 _TILE_PAD 的透明内边距，相邻字会各多出 pad，
            # 造成「3 8 0」那种空隙。字距里要扣掉这部分。
            tile_w = (bb[2] - bb[0]) - _TILE_PAD * 2
            base_adv = self._advance_with(ch, px, used) * p["scale"]
            adv = max(base_adv * 0.96, tile_w) + p["adv_jit"] * px + drift
            px_x = x + p["dx"]
            px_y = baseline - ascent + p["dy"]
            # ² ³ ° ′ ″ 这类字在字体里被压在基线上，抬起 0.38em 回到角标位置
            if ch in _RAISE_CHARS:
                px_y -= px * _RAISE_EM
            # 防重叠：按「墨迹」边缘判断。贴图四周有 _TILE_PAD 的透明边距，
            # 若把边距算进字距，每个字都会被推开一个 padding，行宽膨胀约 40%，
            # 长行会被画布右边界直接裁掉。这里用 bb 反推墨迹的绝对位置。
            ink_left = px_x - ox + bb[0]
            if ink_left < right:
                px_x += right - ink_left
            img.alpha_composite(tile, (int(round(px_x - ox)), int(round(px_y - oy))))
            right = px_x - ox + bb[2]
            x += adv
        # 6.2 整行低频弯曲 + 剪切
        img = _sine_warp(img, amp=1.5 * self.jitter, lam=300.0, phase=self.rng.uniform(0, 6.28))
        if abs(self.jitter) > 0:
            # 剪切系数 sh 就是倾斜角的正切：0.15 约 8.5°，整行会明显歪；
            # 收到 0.021（约 1.2°）只留一点自然的行倾，不破坏版面观感。
            sh = self.rng.uniform(-0.021, 0.021) * self.jitter
            img = img.transform(img.size, Image.AFFINE,
                                (1, sh, -sh * lh / 2, 0, 1, 0), resample=Image.BICUBIC)
        return img


# ---------------------------------------------------------------- 工具函数
# ---------------------------------------------------------------- 除法写法
# 手写里没有「计算机斜杠」：除以要么写成 ÷，要么写成分数（上下结构）。
# AI 输出的 "220/5"、"P1/(Ucosφ)" 直接画出来是一根又长又直的印刷斜杠，
# 既不像手写、又比汉字高一大截。这里在排版前就换掉：
#   · 两侧像算式（数字/字母/√/括号里的式子）→ $\frac{分子}{分母}$
#   · 已经在 $...$ 里 → \frac{分子}{分母}
#   · 其它夹在算式字符之间的斜杠 → ÷
#   · 中文之间的斜杠（"和/或"）保持原样，避免把叙述文字改坏
_DIV_OPERAND = (r"(?:[-+]?(?:\([^()]{1,40}\)|\{[^{}]{1,40}\}|"
                 r"\\[A-Za-z]+(?:\{[^{}]{0,30}\})?|"
                 r"[A-Za-z0-9.√φωΩθΔ][A-Za-z0-9.√°%φωΩθΔ]*))")
_DIV_RE = re.compile(r"(?P<l>" + _DIV_OPERAND + r")\s*/\s*(?P<r>" + _DIV_OPERAND + r")")
_MATH_NEI = set("0123456789abcdefghijklmnopqrstuvwxyz"
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ()[]{}|√%°+-×÷=<>")


def _strip_outer_parens(s):
    """去掉把整个操作数包起来的一层括号（分式线本身就有分组作用）。"""
    s = (s or "").strip()
    if len(s) >= 3 and s[0] == "(" and s[-1] == ")":
        depth = 0
        for i, c in enumerate(s):
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0 and i != len(s) - 1:
                    return s          # 外层没包住整个操作数
        return s[1:-1]
    return s


def _frac_tex(left, right):
    return r"\frac{%s}{%s}" % (_strip_outer_parens(left),
                               _strip_outer_parens(right))


def _conv_math_segment(seg):
    return _DIV_RE.sub(lambda m: _frac_tex(m.group("l"), m.group("r")), seg)


def _conv_text_segment(seg):
    t = _DIV_RE.sub(lambda m: "$" + _frac_tex(m.group("l"), m.group("r")) + "$",
                    seg)
    if "/" not in t:
        return t
    out = []
    for i, ch in enumerate(t):
        if ch == "/":
            prev = t[i - 1] if i > 0 else ""
            nxt = t[i + 1] if i + 1 < len(t) else ""
            out.append("÷" if (prev in _MATH_NEI and nxt in _MATH_NEI) else ch)
        else:
            out.append(ch)
    return "".join(out)


def humanize_division(text):
    """把正文里的 ASCII 斜杠改成手写写法（分式或 ÷）。

    「做题」链路在 worksheet.humanize_answer 里已有一份完整实现（分式折叠、
    链式除法、单位比值保留、裸根号包进 \\sqrt）。这里直接复用，保证
    「手写生成器」和「做题」两条入口的写法完全一致；导入失败时退回本文件的
    简化实现（只在 worksheet 不可用的极端情况下生效）。
    """
    s = str(text or "")
    if "/" not in s and "√" not in s:
        return s
    try:
        from worksheet import humanize_answer
        return humanize_answer(s)
    except Exception:
        return _fallback_humanize_division(s)


def _fallback_humanize_division(text):
    """简化版：a/b → 分式，其余算式间的斜杠 → ÷（worksheet 不可用时用）。"""
    s = str(text or "")
    if "/" not in s:
        return s
    out, i = [], 0
    while i < len(s):
        j = s.find("$", i)
        if j < 0:
            out.append(_conv_text_segment(s[i:]))
            break
        out.append(_conv_text_segment(s[i:j]))
        k = s.find("$", j + 1)
        if k < 0:                       # 不配对的 $：原样保留
            out.append(s[j:])
            break
        out.append("$" + _conv_math_segment(s[j + 1:k]) + "$")
        i = k + 1
    return "".join(out)


def _is_formula(tk):
    """$...$ 或 $$...$$ 形式的 token 视为公式。"""
    return len(tk) >= 3 and tk[0] == "$" and tk[-1] == "$"


def _is_display_formula(tk):
    """$$...$$ 视为 display 大型运算式。"""
    return len(tk) >= 5 and tk.startswith("$$") and tk.endswith("$$")


def _atoms(line):
    """把一行拆成原子：

        ('c', 单字)    普通字
        ('f', latex)   $...$ 公式（整体，不可断行）
        ('^', 文本)    上标（^ 后面的整组）
        ('_', 文本)    下标（_ 后面的整组）

    上下标规则（照顾手写输入习惯，不是严格 LaTeX）：
      · ^{11} / _{ij} 花括号整组
      · ^11  后面连续的「同类字符」全部当上标——所以 3^11 是 3 的 11 次方，
        而不是 LaTeX 那样只取一位（用户反馈：只能渲染 1 位，3^11 变成 3¹1）
      · ^a / ^Ω 单字符
    """
    out, i, n = [], 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "$":
            # $$...$$ = display 大型运算式（上下限堆叠、分式放大）
            if line.startswith("$$", i):
                j = line.find("$$", i + 2)
                if j > i:
                    out.append(("d", line[i + 2:j]))
                    i = j + 2
                    continue
            j = line.find("$", i + 1)
            if j > i:
                out.append(("f", line[i + 1:j]))
                i = j + 1
                continue
        if ch in "^_":
            i += 1
            if i >= n:
                break
            if line[i] == "{":                      # ^{...} 花括号整组
                depth, j = 1, i + 1
                while j < n and depth:
                    if line[j] == "{":
                        depth += 1
                    elif line[j] == "}":
                        depth -= 1
                    j += 1
                out.append((ch, line[i + 1:j - 1]))
                i = j
                continue
            # ^11 / ^abc：取连续的同类字符（数字连数字、字母连字母）
            j = i
            if line[j].isdigit():
                while j < n and line[j].isdigit():
                    j += 1
            elif line[j].isalpha():
                while j < n and line[j].isalpha() and not ("\u4e00" <= line[j] <= "\u9fff"):
                    j += 1
            else:
                j = i + 1
            out.append((ch, line[i:j]))
            i = j
            continue
        out.append(("c", ch))
        i += 1
    return out


def _paragraphs(text):
    """把文本切成段落：空行才是硬分段，单个换行按软换行处理（交给列宽决定断点）。

    手写排版里「换行」应当由行宽决定；源文本里的单个 \\n 往往只是编辑器折行，
    若当成硬换行会出现「一行只有两三个字」的短行，看起来很不自然。
    """
    out, buf = [], []
    for raw in text.split("\n"):
        if raw.strip():
            buf.append(raw.strip())
        else:
            if buf:
                out.append(_join_lines(buf))
                buf = []
            out.append("")
    if buf:
        out.append(_join_lines(buf))
    return out


def _join_lines(lines):
    """软换行拼接：中文之间直接相连，拉丁词之间补一个空格。"""
    s = lines[0]
    for nxt in lines[1:]:
        if not s or not nxt:
            s += nxt
            continue
        if s[-1].isascii() and s[-1].isalnum() and nxt[0].isascii() and nxt[0].isalnum():
            s += " " + nxt
        else:
            s += nxt
    return s


def _skip_tex_group(body, i):
    """body[i] == '{'：返回配对的 '}' 之后的下标（不配对就返回末尾）。"""
    depth, j, n = 1, i + 1, len(body)
    while j < n and depth:
        if body[j] == "{":
            depth += 1
        elif body[j] == "}":
            depth -= 1
        j += 1
    return j


def _tex_atoms(body):
    """把公式体拆成「不可再分的原子」：\\命令+它的参数、{整组}、上下标、单字符。

    只在原子之间断行，就永远不会把 `\\frac{1}{2}` 从中间劈开，也不会切断
    命令名——断出来的每段仍然是合法 LaTeX（`\\frac` 必须带着它的两个 {}）。
    """
    atoms, i, n = [], 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            j = i + 1
            while j < n and body[j].isalpha():
                j += 1
            if j == i + 1 and j < n:         # 转义符号，如 \\{ \\,
                j += 1
            k = j                            # 连带吃掉紧跟的 {..} 参数
            while k < n and body[k] == "{":
                k = _skip_tex_group(body, k)
            atoms.append(body[i:k])
            i = k
        elif ch in "^_":                     # 上下标连它修饰的对象一起，避免 $^{2}$
            k = i + 1
            if k < n and body[k] == "{":
                k = _skip_tex_group(body, k)
            elif k < n:
                k += 1
            if atoms:
                atoms[-1] += body[i:k]       # 粘到前一个原子上
            else:
                atoms.append(body[i:k])
            i = k
        elif ch == "{":
            k = _skip_tex_group(body, i)
            atoms.append(body[i:k])
            i = k
        else:
            atoms.append(ch)
            i += 1
    return atoms


def _tokenize(s):
    """中文逐字，连续 ASCII / 数字串不拆（避免把 220 拆开）；$...$ 整体保留。"""
    out, buf, i, n = [], "", 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "$":
            if s.startswith("$$", i):
                j = s.find("$$", i + 2)
                if j > i:
                    if buf:
                        out.append(buf)
                        buf = ""
                    out.append(s[i:j + 2])   # 含两端 $$
                    i = j + 2
                    continue
            j = s.find("$", i + 1)
            if j > i:
                if buf:
                    out.append(buf)
                    buf = ""
                out.append(s[i:j + 1])       # 含两端 $
                i = j + 1
                continue
        if ch.isascii() and (ch.isalnum() or ch in ".,+-=%/×√"):
            buf += ch
        else:
            if buf:
                out.append(buf)
                buf = ""
            out.append(ch)
        i += 1
    if buf:
        out.append(buf)
    return out


def _sine_warp(img, amp=1.5, lam=300.0, phase=0.0):
    """整行正弦弯曲：第 x 列整体上移 d(x) 像素（d 取整，超出画布的像素丢弃）。

    实现要点：相邻列取整后多为同一位移，把它们合并成一段一次性合成。
    逐列 crop+composite 与按「等位移连续段」合成在结果上逐像素等价
    （合成到透明画布时每列互不影响），但 PIL 调用次数从 W 次降到
    位移变化次数（通常个位数），整块渲染时间因此减半。
    """
    if abs(amp) < 0.05:
        return img
    W, H = img.size
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # 位移表达式与逐列版本逐字一致（不预先合并常数）：浮点舍入必须完全相同，
    # 否则 sin 恰好落在 .5 边界时取整会差 1px。
    d = int(round(amp * math.sin(phase)))
    seg = 0
    for x in range(1, W):
        nx = int(round(amp * math.sin(2 * math.pi * x / lam + phase)))
        if nx != d:
            out.alpha_composite(img.crop((seg, 0, x, H)), (seg, d))
            seg, d = x, nx
    out.alpha_composite(img.crop((seg, 0, W, H)), (seg, d))
    return out


def render_pages(texts, font_path, page_top_pt, width_pt=None,
                 size_pt=DEFAULT_SIZE_PT, seed=20261118):
    """把若干段文本作为独立块竖向排布，返回 [(Image, top_pt, w_pt, h_pt), ...]。"""
    hand = Hand(font_path, size_pt=size_pt, seed=seed)
    out, y = [], page_top_pt
    for t in texts:
        img, w, h = hand.render_block(t, width_pt=width_pt)
        out.append((img, y, w, h))
        y += h + BLOCK_GAP_PT
    return out


def paste_into_pdf(src_pdf, out_pdf, blocks_by_page, left_pt=PAGE_LEFT_PT):
    """blocks_by_page: {page_index: [(png_path_or_Image, top_pt, w_pt, h_pt), ...]}"""
    import fitz
    doc = fitz.open(src_pdf)
    for pno, blocks in blocks_by_page.items():
        page = doc[pno]
        for item, top, w, h in blocks:
            rect = fitz.Rect(left_pt, top, left_pt + w, top + h)
            if isinstance(item, str):
                page.insert_image(rect, filename=item, overlay=True, keep_proportion=False)
            else:
                import io
                buf = io.BytesIO()
                item.save(buf, format="PNG")
                page.insert_image(rect, stream=buf.getvalue(), overlay=True, keep_proportion=False)
    doc.save(out_pdf, deflate=True, garbage=3)
    doc.close()
    return out_pdf
