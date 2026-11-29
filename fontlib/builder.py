# -*- coding: utf-8 -*-
"""builder.py — 归一化字块 → 多套 glyf TTF。

一个字的最终形状由三层决定（都能在界面上看到/改）：

    scan 里写的大小与位置
      × 库缩放 scale（自动按中位字高算，可拖）
      × 该字微调 scale / dx / dy（个别字歪了才动）
      → 贴到 1000 units 的 em 里：水平居中到 500，墨迹底边落在 baseline

矢量化和现有 ZTi-Han/ZTi-Sym 一致：按「行条带的矩形」直接写 glyf，
不依赖 potrace/opencv，孔洞（口/日）靠非零环绕自然保留。
"""
from __future__ import annotations

import datetime
import json
import os
import statistics

import numpy as np
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

UPM = 1000
ASCENT, DESCENT = 800, -200
CELL_NORM = 240


def gname(cp):
    return "uni%04X" % cp if cp <= 0xFFFF else "u%05X" % cp


# ---------------------------------------------------------------- 矢量
def mask_to_glyph(mask, scale, baseline, dx=0.0, dy=0.0,
                  max_ink=980.0):
    """掩膜 → (glyph, 墨迹像素数)。

    mask     CELL_NORM×CELL_NORM 的 bool 掩膜（原点左上）
    scale    缩放：1 个掩膜像素 = scale 个 font units
    baseline 墨迹底边的 font units 坐标
    dx/dy    该字微调（font units）
    """
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return TTGlyphPen(None).glyph(), 0
    ink_w = (xs.max() - xs.min() + 1) * scale
    ink_h = (ys.max() - ys.min() + 1) * scale
    # 防止个别写大了的字撑出 em：按墨迹长边收一下
    fit = min(1.0, max_ink / ink_w if ink_w else 1.0,
              max_ink / ink_h if ink_h else 1.0)
    if fit < 1.0:
        scale *= fit
        ink_w = (xs.max() - xs.min() + 1) * scale
    x_off = (UPM / 2.0 + dx) - (xs.min() + (xs.max() - xs.min() + 1) / 2.0) * scale
    y_top = baseline + dy + (ys.max() + 1) * scale

    pen = TTGlyphPen(None)
    active = {}                       # (x0, x1) -> [r0, r1]

    def emit(key, r0, r1):
        x0, x1 = key
        X0, X1 = x_off + x0 * scale, x_off + x1 * scale
        Y0, Y1 = y_top - r1 * scale, y_top - r0 * scale
        pen.moveTo((X0, Y0))
        pen.lineTo((X1, Y0))
        pen.lineTo((X1, Y1))
        pen.lineTo((X0, Y1))
        pen.closePath()

    for r in range(int(ys.min()), int(ys.max()) + 1):
        row = mask[r]
        d = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
        starts = np.where(d == 1)[0]
        ends = np.where(d == -1)[0]
        runs = set(zip(starts.tolist(), ends.tolist()))
        for key in list(active):
            if key not in runs or active[key][1] != r - 1:
                emit(key, active[key][0], active[key][1] + 1)
                del active[key]
        for key in runs:
            if key in active:
                active[key][1] = r
            else:
                active[key] = [r, r]
    for key, (r0, r1) in active.items():
        emit(key, r0, r1 + 1)
    return pen.glyph(), int(len(xs))


def _build_ttf(path, char_to_mask, family, ps_name, params, tweaks,
               created="", char_to_glyph=None):
    """组装一份标准 glyf TTF；返回 {字符: 墨迹像素}。

    ``char_to_glyph``：直接给现成字形（合并老库时用**轮廓**，不栅格化）。
    它和 ``char_to_mask`` 分别是两批字的来源，最终都写进同一个 TTF。
    """
    import copy
    scale_base = float(params.get("scale", 1.0)) * (UPM / float(CELL_NORM))
    baseline = float(params.get("baseline", 100))
    char_to_glyph = char_to_glyph or {}
    chars = sorted(set(char_to_mask) | set(char_to_glyph),
                   key=lambda c: ord(c))
    cmap, glyphs, ink_stats = {}, {}, {}
    for ch in chars:
        if ch in char_to_glyph:
            g = copy.deepcopy(char_to_glyph[ch])
            glyphs[gname(ord(ch))] = g
            cmap[ord(ch)] = gname(ord(ch))
            ink_stats[ch] = 0
            continue
        tw = (tweaks or {}).get(ch) or {}
        s = scale_base * float(tw.get("scale", 1.0))
        g, ink = mask_to_glyph(char_to_mask[ch], s, baseline,
                               dx=float(tw.get("dx", 0.0)),
                               dy=float(tw.get("dy", 0.0)))
        n = gname(ord(ch))
        glyphs[n] = g
        cmap[ord(ch)] = n
        ink_stats[ch] = ink

    order = [".notdef"] + [gname(ord(c)) for c in chars]
    glyph_set = {".notdef": TTGlyphPen(None).glyph()}
    glyph_set.update(glyphs)

    fb = FontBuilder(UPM, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    fb.setupGlyf(glyph_set)
    # 按**真实字形范围**定 ascender/descender。
    # 以前写死 800：写大的字（并 1.105 em、我 1.066 em）比 ascender 高，
    # 渲染时行的上半截被裁掉，用户看到的是「有的字缺上半截」。
    # 这里把 ascent 抬到最高字形（+24 单位余量），descent 同理。
    y_min, y_max = 0, 0
    glyf_table = fb.font["glyf"]
    for gl in glyph_set.values():
        if getattr(gl, "numberOfContours", 0) == 0:
            continue
        try:
            gl.recalcBounds(glyf_table)
        except Exception:
            continue
        y_min = min(y_min, int(getattr(gl, "yMin", 0)))
        y_max = max(y_max, int(getattr(gl, "yMax", 0)))
    ascent = max(ASCENT, y_max + 24)
    descent = min(DESCENT, y_min - 24)
    fb.setupHorizontalMetrics({g: (UPM, 0) for g in order})
    fb.setupHorizontalHeader(ascent=ascent, descent=descent, lineGap=0)
    fb.setupNameTable({
        1: family, 2: "Regular", 3: "%s %s" % (family, ps_name),
        4: "%s %s" % (family, ps_name),
        5: "Version 1.0（%s）" % (created or _today()),
        6: ps_name,
        8: "自建字库工作台",
        9: "作者亲笔",
        10: "作者亲笔手写，保留所有权利；仅限本机本项目使用，不得再分发。",
        11: "自建字库工作台（fontlib）",
        13: "Proprietary. Personal handwriting; all rights reserved.",
    })
    fb.setupOS2(sTypoAscender=ascent, sTypoDescender=descent,
                usWinAscent=ascent, usWinDescent=-descent, usWeightClass=400)
    fb.setupPost()
    fb.setupMaxp()
    fb.save(path)
    return ink_stats


def _today():
    return datetime.date.today().isoformat()


# ---------------------------------------------------------------- 选样本
def group_samples(cells):
    """{字符: [(pass, page, mask, meta)]}，同字不同遍攒在一起。"""
    by = {}
    for ch, mask, meta in cells:
        if meta.get("blank"):
            continue
        by.setdefault(ch, []).append(
            (meta.get("pass", 1), meta.get("page", 0), mask, meta))
    for ch in by:
        by[ch].sort(key=lambda t: (t[0], t[1]))
    return by


def _source_glyph_em(path, sample=400):
    """源字体的「字面高 / upem」中位数（只统计汉字）。

    不同来源的字体字面大小差很多：老 ZTi-Han 约 0.64 em，新写的格子字约
    0.70 em。导入时不按源字体自己的字面高补偿，合并后就会一大一小——这正是
    「新字和老字不和谐」的第一根因。
    """
    try:
        from fontTools.ttLib import TTFont
        f = TTFont(path)
        upem = float(f["head"].unitsPerEm or 1000)
        glyf = f["glyf"]
        cm = f.getBestCmap() or {}
        vals = []
        for cp in sorted(cm):
            if not (0x4E00 <= cp <= 0x9FFF):
                continue
            gl = glyf[cm[cp]]
            gl.recalcBounds(glyf)
            h = gl.yMax - gl.yMin
            if h > 0:
                vals.append(h / upem)
            if len(vals) >= sample:
                break
        f.close()
        if vals:
            import statistics
            return statistics.median(vals)
    except Exception:
        pass
    return 0.70


def import_fonts(font_paths, params, max_glyphs=30000):
    """把现有字库的字形「搬进」新库（补字/合并用）。

    按 **源字体自己的字面高** 反推渲染字号，让搬进来的字与新写字的墨迹高
    都落在 ``TARGET_H``（700 units）——只按 ``params['scale']`` 反推会让
    0.64em 的老字库比 0.70em 的新字小 9%，合并后一大一小。
    位置不重要：建库时统一按墨迹外框居中/贴底线。
    """
    from PIL import Image, ImageDraw, ImageFont
    try:
        from . import charsets
        visible = charsets.is_visible
    except Exception:
        def visible(ch):
            return bool(ch and not ch.isspace())

    s = float(params.get("scale") or 1.0)
    s = max(0.5, min(2.5, s))
    out = {}
    total = 0
    for p in font_paths or []:
        try:
            from fontTools.ttLib import TTFont
            cm = TTFont(p).getBestCmap() or {}
        except Exception:
            continue
        em = max(0.3, min(1.2, _source_glyph_em(p)))
        # 墨迹高 = em × px × s × (1000/CELL_NORM) = TARGET_H
        target_h = 700
        try:
            from .autotune import TARGET_H as target_h
        except Exception:
            pass
        px = int(round(target_h * CELL_NORM / (1000.0 * s * em)))
        px = max(48, min(520, px))
        try:
            font = ImageFont.truetype(p, px)
        except Exception:
            continue
        for cp in sorted(cm):
            if total >= max_glyphs:
                break
            ch = chr(cp)
            if not visible(ch):
                continue
            tile = Image.new("L", (CELL_NORM, CELL_NORM), 0)
            try:
                ImageDraw.Draw(tile).text(
                    (CELL_NORM / 2.0, CELL_NORM / 2.0), ch, font=font,
                    fill=255, anchor="mm")
            except Exception:
                continue
            m = np.asarray(tile, dtype=np.uint8) > 96
            if not m.any():
                continue
            out.setdefault(ch, []).append(m)
            total += 1
    return out


def _font_stroke_units(path, px=600, sample=120):
    """字体在 1000 units/em 下的中位笔宽（用距离场量，几何量，不受字形繁简影响）。"""
    import statistics

    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    try:
        from fontTools.ttLib import TTFont
        from scipy import ndimage
        cm = TTFont(path).getBestCmap() or {}
        font = ImageFont.truetype(path, px)
    except Exception:
        return 0.0
    vals = []
    try:
        for cp in sorted(cm):
            if not (0x4E00 <= cp <= 0x9FFF):
                continue
            ch = chr(cp)
            bb = font.getbbox(ch)
            if not bb:
                continue
            im = Image.new("L", (bb[2] - bb[0] + 16, bb[3] - bb[1] + 16), 0)
            ImageDraw.Draw(im).text((8 - bb[0], 8 - bb[1]), ch, fill=255,
                                    font=font)
            m = np.asarray(im) > 128
            if not m.any():
                continue
            d = ndimage.distance_transform_edt(m)
            vals.append(float(np.percentile(d[m], 90)) * 2 * 1000.0 / px)
            if len(vals) >= sample:
                break
    except Exception:
        return 0.0
    return statistics.median(vals) if vals else 0.0


def import_outlines(font_paths, target_h=700, baseline=100, max_glyphs=30000,
                    info=None):
    """把现有字库的字形以**轮廓**搬进新库（不栅格化）。

    为什么不用 ``import_fonts`` 的掩膜方案：老库的字是 640 units 字面、
    新写的是 700 units，掩膜方案要么把老字放大到 700 后**变虚**，要么保持
    640 导致「新字比老字大一圈」；而笔宽也会跟着字号一起偏。
    直接缩放轮廓：字面高统一到 target_h，笔宽同比放大 ≈ 新字的笔宽，
    既没有二次栅格化损失，也天然和手写新字同一把尺子。

    ``info``：可选的 dict，会写入 ``stroke_units``（缩放后的老库笔宽，
    供 build_library 把新写的字收细到同一笔宽）。

    返回 {字符: [glyph, ...]}，每个源字体一套（多遍 = 多形态）。
    """
    import copy

    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.ttLib import TTFont

    try:
        from . import charsets
        visible = charsets.is_visible
    except Exception:
        def visible(ch):
            return bool(ch and not ch.isspace())

    out = {}
    total = 0
    strokes = []
    for path in font_paths or []:
        try:
            f = TTFont(path)
            cmap = f.getBestCmap() or {}
            gs = f.getGlyphSet()
        except Exception:
            continue
        # 源字体的汉字字面高中位数（font units）
        heights = []
        for cp in sorted(cmap):
            if not (0x4E00 <= cp <= 0x9FFF):
                continue
            bp = BoundsPen(gs)
            try:
                gs[cmap[cp]].draw(bp)
            except Exception:
                continue
            if bp.bounds:
                heights.append(bp.bounds[3] - bp.bounds[1])
            if len(heights) >= 400:
                break
        if not heights:
            continue
        heights.sort()
        med = heights[len(heights) // 2] or 1.0
        k = float(target_h) / float(med)
        try:
            su = _font_stroke_units(path)
            if su > 0:
                strokes.append(su * k)
        except Exception:
            pass
        for cp in sorted(cmap):
            if total >= max_glyphs:
                break
            ch = chr(cp)
            if not visible(ch):
                continue
            bp = BoundsPen(gs)
            try:
                gs[cmap[cp]].draw(bp)
            except Exception:
                continue
            if not bp.bounds:
                continue
            x0, y0, x1, y1 = bp.bounds
            dx = (UPM / 2.0) - k * (x0 + x1) / 2.0
            dy = float(baseline) - k * y0
            pen = TTGlyphPen(None)
            try:
                gs[cmap[cp]].draw(TransformPen(pen, (k, 0, 0, k, dx, dy)))
                g = pen.glyph()
            except Exception:
                continue
            if not getattr(g, "numberOfContours", 0):
                continue
            out.setdefault(ch, []).append(copy.deepcopy(g))
            total += 1
    if info is not None and strokes:
        strokes.sort()
        info["stroke_units"] = strokes[len(strokes) // 2]
    return out


def choose(by_char, passes):
    """每遍挑一个样本：第 k 遍用该字第 k 个样本，不够就跨遍复用。"""
    out = []
    for k in range(1, passes + 1):
        chosen = {}
        for ch, samples in by_char.items():
            chosen[ch] = samples[(k - 1) % len(samples)][2]
        out.append(chosen)
    return out


# ---------------------------------------------------------------- 主流程
# ---------------------------------------------------------------- 笔宽协调
def _mask_stroke(mask):
    """掩膜的中位笔画宽（按行连续墨迹段的中位数，和 fontcal 同口径）。"""
    runs = []
    for row in mask:
        r = 0
        for v in row:
            if v:
                r += 1
            elif r:
                runs.append(r)
                r = 0
        if r:
            runs.append(r)
    if not runs:
        return 0.0
    runs.sort()
    return float(runs[len(runs) // 2])


def _mask_stroke_geom(mask):
    """掩膜的几何笔宽（距离场 90 分位 ×2，单位=掩膜像素）。

    和 ``_font_stroke_units`` 同一套量法；行段中位数会被「横多竖少的字」
    带偏，跨来源比较必须用几何量。
    """
    try:
        from scipy import ndimage
        m = np.asarray(mask, dtype=bool)
        if not m.any():
            return 0.0
        d = ndimage.distance_transform_edt(m)
        return float(np.percentile(d[m], 90)) * 2.0
    except Exception:
        return _mask_stroke(mask)


def harmonize_stroke(cells, target_units, units_per_px, max_iter=4, tol=0.04):
    """把新写字的笔宽迭代对齐到老库（以 mask 几何笔宽为准）。

    腐蚀/加粗对「掩膜→轮廓」的影响不是严格线性的（半像素取整、字形结构都
    会参与），所以不靠一次公式算死，而是量一次、调一次、再量，最多 4 轮。
    返回 (cells, info)。
    """
    info = {"imported_units": round(float(target_units), 2)}
    cur = list(cells)
    for it in range(max_iter):
        vals = sorted(_mask_stroke_geom(m) for _, m, _ in cur)
        vals = [v for v in vals if v > 0]
        if not vals:
            break
        units = vals[len(vals) // 2] * units_per_px
        info["new_units"] = round(units, 2)
        info["iter"] = it + 1
        diff = units - float(target_units)
        if abs(diff) <= tol * float(target_units):
            break
        delta = max(-2.5, min(2.5, (diff / units_per_px) / 2.0))
        if abs(delta) < 0.1:
            break
        cur = [(ch, _thin_mask(m, delta), meta) for ch, m, meta in cur]
        info["delta_px"] = round(delta, 3)
    return cur, info


def _thin_mask(mask, delta, ss=2):
    """把笔画收细/加粗 delta 像素（亚像素精度）。

    直接做二值腐蚀只能整像素、一次 -2px，而「老字 14px、新字 16px」需要
    的正是 -1px。做法：2× 上采样 → 距离场按 delta×ss 收边 → 降采样时
    偏移半个像素取整。降采样造成的 0.5px 整体位移在建库阶段会被
    「墨迹外框重新居中」抵消，不会让字跑位。
    """
    try:
        from scipy import ndimage
    except Exception:
        return mask
    if abs(delta) < 0.15:
        return mask
    mask = np.asarray(mask, dtype=bool)
    H, W = mask.shape
    if not mask.any():
        return mask
    big = np.repeat(np.repeat(mask, ss, axis=0), ss, axis=1)
    r = abs(delta) * ss
    if delta > 0:
        d = ndimage.distance_transform_edt(big)
        out = d > r
    else:
        d = ndimage.distance_transform_edt(~big)
        out = big | (d <= r)
    if not out.any():
        return mask
    # 偏移半像素降采样：2×2 块里过半是墨才算墨
    off = 1 if ss > 1 else 0
    padded = np.pad(out, ((0, ss), (0, ss)), mode="constant")
    sub = padded[off:off + H * ss, off:off + W * ss]
    small = sub.reshape(H, ss, W, ss).mean(axis=(1, 3)) >= 0.5
    return small


def harmonize_sources(cells, max_delta=2.0):
    """把「导入的老字」和「新写的字」的笔宽对齐（返回新的 cells 列表）。

    两组字来源不同（老库是历史建库、新字是这次手写），除了字面高，
    笔宽也会差 10–25%——同一行里就能看出「这批字更粗」。这里以**导入组**
    （现有字库）的笔宽为准，把另一组整体收/放同样的量；
    只有一组来源时原样返回。
    """
    groups = {"imported": [], "new": []}
    for i, (ch, mask, meta) in enumerate(cells):
        groups["imported" if meta.get("imported") else "new"].append(i)
    if not groups["imported"] or not groups["new"]:
        return cells
    stroke = {}
    for key, idxs in groups.items():
        vals = [_mask_stroke(cells[i][1]) for i in idxs]
        vals = [v for v in vals if v > 0]
        if vals:
            vals.sort()
            stroke[key] = vals[len(vals) // 2]
    if "imported" not in stroke or "new" not in stroke:
        return cells
    diff = stroke["new"] - stroke["imported"]
    if abs(diff) < 0.8:          # <0.8px 肉眼看不出，不动
        return cells
    delta = max(-max_delta, min(max_delta, diff / 2.0))
    out = []
    for i, (ch, mask, meta) in enumerate(cells):
        if not meta.get("imported"):
            mask = _thin_mask(mask, delta)
        out.append((ch, mask, meta))
    return out


def _built_stroke(path, chars, px=600, sample=2000):
    """从建好的 TTF 实测一组字的几何笔宽（font units / 1000 em）。"""
    import statistics

    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    try:
        from scipy import ndimage
        font = ImageFont.truetype(path, px)
    except Exception:
        return 0.0
    vals = []
    for ch in sorted(chars)[:sample]:
        bb = font.getbbox(ch)
        if not bb:
            continue
        im = Image.new("L", (bb[2] - bb[0] + 16, bb[3] - bb[1] + 16), 0)
        ImageDraw.Draw(im).text((8 - bb[0], 8 - bb[1]), ch, fill=255, font=font)
        m = np.asarray(im) > 128
        if not m.any():
            continue
        d = ndimage.distance_transform_edt(m)
        vals.append(float(np.percentile(d[m], 90)) * 2 * 1000.0 / px)
    return statistics.median(vals) if vals else 0.0


def build_library(cells, out_dir, lib_id, name, passes=2, params=None,
                  tweaks=None, family=None, progress=None,
                  write_preview=True, merge_glyphs=None,
                  merge_stroke_units=None):
    """把切好的字块建成本地字库。

    ``merge_glyphs``：``import_outlines()`` 的结果（老库的字形轮廓）。
    同一字两边都有时**用新写的**（写在纸上的覆盖旧库），其余老字直接进新库。
    ``merge_stroke_units``：老库缩放后的中位笔宽（font units）。新写的字
    如果笔更粗/更细，先按它收/放匀（老库是这套字的观感基准）。

    返回
    ----
    {"id","dir","passes":[路径],"chars":[...],"missing":[...],
     "calibration":{路径: {...}},"stats":{...}}
    """
    os.makedirs(out_dir, exist_ok=True)
    params = dict(params or {})
    params.setdefault("scale", 1.0)
    params.setdefault("baseline", 100)
    params.setdefault("dx", 0.0)
    params.setdefault("dy", 0.0)
    tweaks = dict(tweaks or {})
    family = family or name or lib_id
    cells = harmonize_sources(cells)
    harmonize_info = {}
    by_char = group_samples(cells)
    glyphs = {ch: gs for ch, gs in (merge_glyphs or {}).items()
              if ch not in by_char}
    all_chars = set(c for c, _, _ in cells) | set(glyphs)
    have = set(by_char) | set(glyphs)
    units_per_px = float(params["scale"]) * UPM / float(CELL_NORM)
    pass_deltas = [0.0] * max(1, int(passes))

    def build_passes():
        paths, recs = [], []
        chosen_passes = choose(by_char, max(1, int(passes)))
        for k, chosen in enumerate(chosen_passes, 1):
            p = os.path.join(out_dir, "pass%d.ttf" % k)
            d = pass_deltas[k - 1]
            masks = chosen if not d else {
                ch: _thin_mask(m, d) for ch, m in chosen.items()}
            gp = {ch: gs[(k - 1) % len(gs)] for ch, gs in glyphs.items()}
            ink = _build_ttf(p, masks, "%s%d" % (family, k),
                             ("%s%d" % (family, k)).replace(" ", ""),
                             params, tweaks, char_to_glyph=gp)
            paths.append(p)
            inks = [v for v in ink.values() if v > 0]
            recs.append({"pass": k, "file": os.path.basename(p),
                         "chars": len(chosen) + len(gp),
                         "imported": len(gp),
                         "ink_min": min(inks) if inks else 0})
            if progress:
                progress(k, len(chosen_passes), "第 %d 遍" % k)
        return paths, recs

    pass_paths, pass_recs = build_passes()

    # 笔宽对齐：先建一版、量出两批字的实测笔宽，再在掩膜上收/放匀。
    # 掩膜→矢量的响应是非线性的，所以用**两次探测 + 割线插值**定位 delta，
    # 而不是拍一个系数（实测：delta 1.2→48.5、1.6→42.2，目标 44.8 → 1.44）。
    if merge_stroke_units and cells and glyphs and by_char:
        def _mean_stroke(chars):
            vals = [_built_stroke(p, chars) for p in pass_paths]
            vals = [v for v in vals if v > 0]
            return sum(vals) / len(vals) if vals else 0.0

        old_u = _mean_stroke(set(glyphs))
        hist = [(0.0, _mean_stroke(set(by_char)))]
        if old_u > 0 and hist[0][1] > 0 \
                and abs(hist[0][1] - old_u) > 0.05 * old_u:
            sign = 1.0 if hist[0][1] > old_u else -1.0

            def rebuild(delta):
                nonlocal pass_paths, pass_recs
                pass_deltas[:] = [delta] * len(pass_deltas)
                pass_paths, pass_recs = build_passes()
                hist.append((delta, _mean_stroke(set(by_char))))

            for probe in (0.8, 1.6):
                rebuild(sign * probe)
                if abs(hist[-1][1] - old_u) <= 0.04 * old_u:
                    break
            # 曲线非线性：在有解区间内做 2 次线性插值（每次重建后取更近的括号）
            for _refine in range(2):
                if abs(hist[-1][1] - old_u) <= 0.04 * old_u:
                    break
                pts = sorted(hist)
                below = [(d, n) for d, n in pts if n < old_u]
                above = [(d, n) for d, n in pts if n > old_u]
                if not below or not above:
                    break
                d_hi, n_hi = min(below, key=lambda p: p[0])
                d_lo, n_lo = max(above, key=lambda p: p[0])
                if abs(n_hi - n_lo) < 0.3 or abs(d_hi - d_lo) < 0.05:
                    break
                d_new = d_lo + (old_u - n_lo) * (d_hi - d_lo) / (n_hi - n_lo)
                d_new = max(-2.5, min(2.5, d_new))
                rebuild(d_new)
            harmonize_info = {
                "imported_units": round(old_u, 2),
                "probes": [(round(d, 2), round(n, 2)) for d, n in hist],
                "delta_px": round(pass_deltas[0], 3),
            }

    report = {"passes": pass_recs, "chars": {}, "created": _today(),
              "params": params, "harmonize": harmonize_info,
              "missing": sorted(all_chars - have)}

    for ch, samples in sorted(by_char.items(), key=lambda kv: ord(kv[0])):
        report["chars"][ch] = {"samples": len(samples),
                               "forms": min(len(samples), passes),
                               "meta": [{kk: vv for kk, vv in s[3].items()
                                         if kk in ("h", "w", "bottom", "cx",
                                                   "edge", "ink")}
                                        for s in samples]}
    for ch, gs in glyphs.items():
        report["chars"][ch] = {"samples": len(gs),
                               "forms": min(len(gs), passes),
                               "imported": True, "meta": []}

    # 校准值：建完立即算，渲染侧马上能用
    cal = {}
    try:
        from . import autotune
        cal = autotune.calibration_for(pass_paths)
    except Exception as e:
        report["calibration_error"] = repr(e)

    meta = {
        "id": lib_id,
        "name": name,
        "kind": "han",
        "dir": os.path.basename(out_dir),
        "passes": [os.path.basename(p) for p in pass_paths],
        "char_count": len(have),
        "chars": sorted(have, key=ord),
        "params": params,
        "tweaks": tweaks,
        "calibration": {os.path.basename(p): v
                        for p, v in cal.items()},
        "created": _today(),
        "license": "author",
        "source": "self-built",
        "stats": {"cells": len(cells), "usable": len(by_char),
                  "imported": len(glyphs), "missing": len(all_chars - have)},
    }
    with open(os.path.join(out_dir, "字库.json"), "w", encoding="utf-8") as fp:
        json.dump(meta, fp, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "build_report.json"), "w",
              encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=2)

    preview_path = ""
    if write_preview:
        try:
            preview_path = glyph_sheet(pass_paths[0], out_dir)
        except Exception:
            preview_path = ""

    meta["dir"] = out_dir
    meta["passes_abs"] = pass_paths
    meta["calibration"] = cal
    meta["report"] = report
    meta["preview"] = preview_path
    return meta


def glyph_sheet(font_path, out_dir, chars=None, cols=16, cell=64,
                size_pt=44):
    """字库字形总览（每格一个字，核对有没有歪/缺）。"""
    from PIL import Image, ImageDraw, ImageFont
    try:
        from fontTools.ttLib import TTFont
        cm = TTFont(font_path).getBestCmap() or {}
    except Exception:
        return ""
    pool = [chr(cp) for cp in sorted(cm)]
    if chars:
        pool = [c for c in chars if c in pool]
    if not pool:
        return ""
    rows = int(np.ceil(len(pool) / float(cols)))
    img = Image.new("RGB", (cols * cell, rows * (cell + 12)), "white")
    d = ImageDraw.Draw(img)
    try:
        f = ImageFont.truetype(font_path, size_pt)
    except Exception:
        return ""
    for i, ch in enumerate(pool):
        c, r = i % cols, i // cols
        x, y = c * cell, r * (cell + 12)
        d.rectangle((x, y, x + cell - 1, y + cell - 1),
                    outline=(232, 232, 232))
        try:
            bb = d.textbbox((0, 0), ch, font=f)
            d.text((x + (cell - (bb[2] - bb[0])) / 2 - bb[0],
                    y + (cell - (bb[3] - bb[1])) / 2 - bb[1]),
                   ch, font=f, fill=(20, 20, 22))
        except Exception:
            continue
    p = os.path.join(out_dir, "预览_字形.png")
    img.save(p)
    return p
