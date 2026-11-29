# -*- coding: utf-8 -*-
"""worksheet_history.py — 做题历史（M7）：生成成功后的本地作答记录。

记什么
------
· 作业页、生成时间、成品路径（PDF 一份；图片模式是多页文件列表）；
· 题数 / 有答案题数 / 覆盖率、输出格式、答案位置；
· 笔色、纸张（空白答题页用）、每题字号与对齐；
· **答案快照**（与「保存答案 JSON」相同的按题号写法），所以历史不依赖
  out/ 里的临时 JSON——源作业页还在，就能「载入并续做」。

存哪
----
%LOCALAPPDATA%\\ZTi\\做题历史.json（每个用户一份，与授权数据放在一起）。
环境变量 ZTI_HISTORY_FILE 可指到别的文件（测试用）；没有 LOCALAPPDATA
时退回 ~/.ziti/。最多保留 MAX_RECORDS 条，新的在前。

写盘用临时文件 + os.replace 原子替换；文件损坏时改名成 *.bad-时间戳 留档
再返回空列表，不阻塞做题窗口。

边界
----
· 本模块只做纯数据读写，不 import worksheet / tkinter / page_model；
  界面在 做题窗口.py；纸张材质的中文名在这里保留一份（测试对齐 page_model）。
· 历史只记录「用户主动生成」的成品；打开作业页、实时预览都不写记录。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime

MAX_RECORDS = 200
HISTORY_VERSION = 1
HISTORY_FILENAME = "做题历史.json"
ENV_OVERRIDE = "ZTI_HISTORY_FILE"

# 单题答案写进历史的长度上限；正常作业远低于这个值
MAX_ANSWER_CHARS = 8000

# 与 page_model.PAPER_MATERIALS 的 label 保持一致（tests 里会比对）
_PAPER_LABELS = {
    "clean": "纯白",
    "warm": "米白",
    "ivory": "象牙",
    "kraft": "牛皮",
    "recycled": "再生",
    "rice": "宣纸",
}

_ALIGNS = ("left", "center", "right")


# ---------------------------------------------------------------- 路径
def default_history_path() -> str:
    """历史文件位置：环境变量 > %LOCALAPPDATA%\\ZTi > ~/.ziti。"""
    override = (os.environ.get(ENV_OVERRIDE) or "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(os.path.expandvars(override)))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        base = os.path.join(local, "ZTi")
    else:
        base = os.path.join(os.path.expanduser("~"), ".ziti")
    return os.path.join(base, HISTORY_FILENAME)


def _abspath(path) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    return os.path.abspath(os.path.expanduser(os.path.expandvars(text)))


# ---------------------------------------------------------------- 组装
def make_record(*, source, output, outputs=(), kind="pdf", questions=0,
                answered=0, coverage=None, answer_mode="inline", ink=None,
                paper=None, answers=None, sizes=None, aligns=None,
                numbers="", pages=0, ai=False, app_version="", now=None):
    """把一次成功生成整理成历史记录（字段见模块 docstring）。

    answers / sizes / aligns 的键用作业页里的「显示题号」（唯一时）或题目 id，
    与 _display_key / 保存答案 JSON 的口径一致，跨次分析也能按题号对回去。
    """
    created = now or datetime.now()
    if created.tzinfo is None:
        created = created.astimezone()
    stamp = created.strftime("%Y%m%d_%H%M%S")
    rid = "H%s_%s" % (stamp, uuid.uuid4().hex[:6])
    created_at = created.isoformat(timespec="seconds")

    out_list = []
    for item in outputs or ():
        path = _abspath(item)
        if path and path not in out_list:
            out_list.append(path)
    out_main = _abspath(output)
    if out_main:
        out_list = [out_main] + [path for path in out_list
                                 if path != out_main]
    if not out_main and out_list:
        out_main = out_list[0]

    clean_answers = {}
    for key, text in (answers or {}).items():
        if text is None:
            continue
        text = str(text)
        if not text.strip():
            continue
        key = str(key)
        clean_answers[key] = (text if len(text) <= MAX_ANSWER_CHARS
                              else text[:MAX_ANSWER_CHARS - 1] + "…")

    clean_sizes = {}
    for key, value in (sizes or {}).items():
        try:
            clean_sizes[str(key)] = round(float(value), 2)
        except (TypeError, ValueError):
            continue

    clean_aligns = {}
    for key, value in (aligns or {}).items():
        value = str(value or "").strip().lower()
        if value in _ALIGNS:
            clean_aligns[str(key)] = value

    ink_rgb = None
    if isinstance(ink, (list, tuple)) and len(ink) >= 3:
        try:
            ink_rgb = [max(0, min(255, int(v))) for v in ink[:3]]
        except (TypeError, ValueError):
            ink_rgb = None

    paper_cfg = {"size": "auto", "landscape": False, "material": "clean"}
    if isinstance(paper, dict):
        paper_cfg["size"] = str(paper.get("size") or "auto")
        paper_cfg["landscape"] = bool(paper.get("landscape"))
        material = str(paper.get("material") or "clean")
        paper_cfg["material"] = (material if material in _PAPER_LABELS
                                 else "clean")

    kind = str(kind or "pdf").strip().lower()
    if kind not in ("png", "pdf"):
        kind = "png" if kind in ("image", "img", "图片") else "pdf"
    mode = str(answer_mode or "inline").strip().lower()
    if mode not in ("inline", "blank"):
        mode = "inline"

    cov = None
    try:
        cov = max(0.0, min(1.0, float(coverage)))
    except (TypeError, ValueError):
        cov = None

    source_path = _abspath(source)
    return {
        "id": rid,
        "version": HISTORY_VERSION,
        "created_at": created_at,
        "created_ts": float(created.timestamp()),
        "source": source_path,
        "source_name": os.path.basename(source_path) if source_path else "",
        "output": out_main,
        "outputs": out_list,
        "kind": kind,
        "answer_mode": mode,
        "pages": int(pages or 0),
        "questions": int(questions or 0),
        "answered": int(answered or 0),
        "coverage": cov,
        "ink": ink_rgb,
        "paper": paper_cfg,
        "answers": clean_answers,
        "sizes": clean_sizes,
        "aligns": clean_aligns,
        "numbers": str(numbers or "").strip(),
        "ai": bool(ai),
        "app_version": str(app_version or ""),
    }


# ---------------------------------------------------------------- 读写
def _sort_key(record):
    try:
        return float(record.get("created_ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _quarantine(path):
    """坏文件改名留档；改不了也不抛异常。"""
    try:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        os.replace(path, "%s.bad-%s" % (path, stamp))
    except OSError:
        pass


def load(path=None):
    """读全部历史，返回按时间倒序的 dict 列表；坏文件留档后返回 []。"""
    target = path or default_history_path()
    try:
        with open(target, "r", encoding="utf-8-sig") as fp:
            obj = json.load(fp)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        _quarantine(target)
        return []

    if isinstance(obj, dict):
        records = obj.get("records")
    elif isinstance(obj, list):          # 兼容手写的纯列表
        records = obj
    else:
        records = []
    if not isinstance(records, list):
        return []
    out = [rec for rec in records if isinstance(rec, dict)]
    out.sort(key=_sort_key, reverse=True)
    return out[:MAX_RECORDS]


def save(records, path=None):
    """整表落盘（临时文件 + 原子替换），返回文件路径。"""
    target = path or default_history_path()
    folder = os.path.dirname(target)
    if folder:
        os.makedirs(folder, exist_ok=True)
    payload = {
        "version": HISTORY_VERSION,
        "records": list(records or [])[:MAX_RECORDS],
    }
    tmp = "%s.tmp-%d" % (target, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2,
                      default=str)
        os.replace(tmp, target)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return target


def add(record, path=None):
    """插入一条记录（同 id 或同成品路径的旧记录会被替换），返回新列表。"""
    target = path or default_history_path()
    rid = str(record.get("id") or "")
    out = str(record.get("output") or "")
    records = load(target)
    kept = []
    for old in records:
        if rid and str(old.get("id") or "") == rid:
            continue
        if out and str(old.get("output") or "") == out:
            continue
        kept.append(old)
    kept.insert(0, record)
    kept = kept[:MAX_RECORDS]
    save(kept, target)
    return kept


def remove(record_id, path=None):
    """按 id 删一条，返回新列表。"""
    target = path or default_history_path()
    rid = str(record_id or "")
    records = [rec for rec in load(target)
               if str(rec.get("id") or "") != rid]
    save(records, target)
    return records


def clear(path=None):
    """清空历史（保留一个空表，不直接删文件）。"""
    target = path or default_history_path()
    save([], target)
    return []


def get(records, record_id):
    rid = str(record_id or "")
    for rec in records or ():
        if str(rec.get("id") or "") == rid:
            return rec
    return None


# ---------------------------------------------------------------- 展示
def output_paths(record):
    """这条记录的全部成品路径（第一项为主成品）。"""
    paths = []
    for item in (record or {}).get("outputs") or ():
        text = str(item or "").strip()
        if text and text not in paths:
            paths.append(text)
    main = str((record or {}).get("output") or "").strip()
    if main and main not in paths:
        paths.insert(0, main)
    return paths


def format_time(record, fmt="%m-%d %H:%M"):
    raw = str((record or {}).get("created_at") or "").strip()
    if raw:
        try:
            return datetime.fromisoformat(raw).strftime(fmt)
        except ValueError:
            pass
    ts = (record or {}).get("created_ts")
    if ts in (None, ""):
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime(fmt)
    except (TypeError, ValueError, OSError):
        return "—"


def summarize(record):
    """列表里的一行：时间 + 作业页名 + 题数/格式（+AI）。"""
    record = record or {}
    when = format_time(record)
    name = os.path.basename(str(record.get("source_name")
                              or record.get("source") or "")) or "（未知作业页）"
    if len(name) > 22:
        name = name[:20] + "…"
    count = int(record.get("questions") or 0)
    kind = "图片" if str(record.get("kind") or "") == "png" else "PDF"
    tag = " · AI" if record.get("ai") else ""
    return "%s  %s  %d题 · %s%s" % (when, name, count, kind, tag)


def search_blob(record):
    """筛选框用的可搜索文本（不含答案正文）。"""
    record = record or {}
    parts = [
        str(record.get("source_name") or ""),
        str(record.get("source") or ""),
        str(record.get("output") or ""),
        str(record.get("created_at") or ""),
        format_time(record),
        str(record.get("numbers") or ""),
        "ai" if record.get("ai") else "",
        "图片" if str(record.get("kind") or "") == "png" else "pdf",
    ]
    return " ".join(parts).lower()


def _paper_text(record):
    paper = (record or {}).get("paper") or {}
    size = str(paper.get("size") or "auto")
    if size == "auto":
        size_text = "跟随作业页"
    else:
        size_text = size + (" 横向" if paper.get("landscape") else " 纵向")
    material = str(paper.get("material") or "clean")
    return "%s · %s" % (size_text, _PAPER_LABELS.get(material, material))


def _one_line(text, limit=90):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def detail_text(record):
    """历史详情面板的多行文本。"""
    record = record or {}
    lines = []
    src = str(record.get("source") or "")
    lines.append("作业页：%s" % (src or "（未记录）"))
    outputs = output_paths(record)
    if outputs:
        lines.append("成品：%s" % outputs[0])
        for extra in outputs[1:4]:
            lines.append("　　　%s" % extra)
        if len(outputs) > 4:
            lines.append("　　　… 另有 %d 个文件" % (len(outputs) - 4))
    else:
        lines.append("成品：（未记录）")
    lines.append("时间：%s" % format_time(record, "%Y-%m-%d %H:%M:%S"))
    count = int(record.get("questions") or 0)
    answered = int(record.get("answered") or 0)
    cover = ""
    try:
        if record.get("coverage") is not None:
            cover = "，覆盖率 %.0f%%" % (100.0 * float(record["coverage"]))
    except (TypeError, ValueError):
        cover = ""
    lines.append("题数：%d 题（%d 题有答案%s）" % (count, answered, cover))
    kind = "图片 PNG" if str(record.get("kind") or "") == "png" else "PDF"
    mode = ("空白答题页" if str(record.get("answer_mode") or "") == "blank"
            else "写回原页")
    lines.append("格式：%s · %s" % (kind, mode))

    ink = record.get("ink")
    if isinstance(ink, (list, tuple)) and len(ink) >= 3:
        try:
            lines.append("笔色：#%02x%02x%02x"
                         % tuple(int(v) for v in ink[:3]))
        except (TypeError, ValueError):
            pass
    paper_note = ("（空白答题页）"
                  if str(record.get("answer_mode") or "") == "blank"
                  else "（原页不生效）")
    lines.append("纸张：%s%s" % (_paper_text(record), paper_note))

    sizes = record.get("sizes") or {}
    if sizes:
        shown = list(sizes.items())[:10]
        text = "、".join("%s %.1fpt" % (key, float(value))
                         for key, value in shown
                         if isinstance(value, (int, float)))
        if text:
            if len(sizes) > len(shown):
                text += " …"
            lines.append("字号：" + text)
    aligns = {key: value for key, value in (record.get("aligns") or {}).items()
              if value in ("center", "right")}
    if aligns:
        label = {"center": "居中", "right": "右对齐"}
        shown = list(aligns.items())[:8]
        text = "、".join("%s %s" % (key, label[value])
                         for key, value in shown)
        if len(aligns) > len(shown):
            text += " …"
        lines.append("对齐：" + text)
    if record.get("numbers"):
        lines.append("题号：%s" % record.get("numbers"))
    lines.append("作答：%s" % ("AI 自动作答" if record.get("ai") else "手动作答"))

    answers = record.get("answers") or {}
    if answers:
        lines.append("")
        lines.append("答案快照（%d 题，可「载入并续做」）：" % len(answers))
        for key, text in list(answers.items())[:12]:
            lines.append("  %s  %s" % (key, _one_line(text)))
        if len(answers) > 12:
            lines.append("  … 还有 %d 题" % (len(answers) - 12))
    return "\n".join(lines)


__all__ = [
    "MAX_RECORDS", "HISTORY_VERSION", "HISTORY_FILENAME", "ENV_OVERRIDE",
    "default_history_path", "make_record", "load", "save", "add", "remove",
    "clear", "get", "output_paths", "format_time", "summarize",
    "search_blob", "detail_text",
]
