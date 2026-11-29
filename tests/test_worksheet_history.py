# -*- coding: utf-8 -*-
"""tests/test_worksheet_history.py — 做题历史（M7）本地记录的回归。

跑法（在 源码/pdf-layer 下）：
    py -3 tests\test_worksheet_history.py

只跑纯数据层（worksheet_history），不建窗口、不调模型、不写真实用户目录。
临时文件直接放系统 TEMP 根下（沙箱会拒写 TEMP 的子目录）。
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import page_model          # noqa: E402
import worksheet_history as wh   # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name
          + (("   [" + str(detail) + "]") if detail else ""))


def _tmp_file():
    fd, path = tempfile.mkstemp(prefix="zw_hist_", suffix=".json")
    os.close(fd)
    os.unlink(path)
    return path


def _rec(**kw):
    now = kw.pop("now", datetime(2026, 11, 29, 15, 26, 39).astimezone())
    base = dict(
        source=r"C:\home\作业A.pdf",
        output=r"C:\out\做题窗口_20261129.pdf",
        kind="pdf", questions=4, answered=3, coverage=0.75,
        answer_mode="inline", ink=(170, 42, 46),
        paper={"size": "auto", "landscape": False, "material": "clean"},
        answers={"4.2.1": "220/10 = 22"},
        sizes={"4.2.1": 14.0}, aligns={"4.2.1": "center"},
        numbers="4.2.1,4.2.2", pages=2, ai=True, app_version="1.7",
        now=now)
    base.update(kw)
    return wh.make_record(**base)


def main():
    old_env = os.environ.get(wh.ENV_OVERRIDE)
    tmp_path = _tmp_file()
    os.environ[wh.ENV_OVERRIDE] = tmp_path
    made = [tmp_path]
    try:
        # ---- 排序 / 时间 ----
        check("环境变量可指定历史文件",
              wh.default_history_path() == os.path.abspath(tmp_path),
              wh.default_history_path())
        early = _rec(output=r"C:\out\早.pdf",
                     now=datetime(2026, 11, 29, 15, 0, 0).astimezone())
        late = _rec(output=r"C:\out\晚.pdf",
                    now=datetime(2026, 11, 29, 16, 0, 0).astimezone())
        wh.add(early, tmp_path)
        wh.add(late, tmp_path)
        recs = wh.load(tmp_path)
        check("新的记录排在最前", recs[0]["created_at"] >
              recs[1]["created_at"], [r["created_at"] for r in recs])
        check("时间显示为 月-日 时:分",
              wh.format_time(late) == "11-29 16:00", wh.format_time(late))

        # ---- make_record 归一化 ----
        rec = _rec(
            output=r"C:\out\成品.pdf",
            outputs=[r"C:\out\成品_2.png", r"C:\out\成品.pdf"],
            kind="PNG", questions="4", answered="3", coverage=1.5,
            answers={"1": "答案", "2": "   ", "3": None},
            sizes={"1": "14.06", "2": "坏值"},
            aligns={"1": "center", "2": "bad"},
            ink=(300, -5, 16), answer_mode="blank")
        check("id 带日期且唯一", rec["id"].startswith("H20261129_")
              and len({r["id"] for r in (rec, _rec())}) == 2, rec["id"])
        check("题数可接受字符串", rec["questions"] == 4, rec["questions"])
        check("覆盖率夹到 0~1", rec["coverage"] == 1.0, rec["coverage"])
        check("空答案不记录", rec["answers"] == {"1": "答案"}, rec["answers"])
        check("字号转成数字", rec["sizes"] == {"1": 14.06}, rec["sizes"])
        check("非法对齐被丢弃", rec["aligns"] == {"1": "center"},
              rec["aligns"])
        check("笔色夹到 0~255", rec["ink"] == [255, 0, 16], rec["ink"])
        check("纸张键归一化", rec["paper"] == {
            "size": "auto", "landscape": False, "material": "clean"},
            rec["paper"])
        check("成品列表主文件在前且不重复",
              rec["outputs"][0].endswith("成品.pdf")
              and len(set(rec["outputs"])) == 2, rec["outputs"])
        check("作业页名单独存", rec["source_name"] == "作业A.pdf",
              rec["source_name"])
        check("答案位置=空白页", rec["answer_mode"] == "blank")

        long_rec = _rec(answers={"1": "x" * (wh.MAX_ANSWER_CHARS + 50)})
        text = long_rec["answers"]["1"]
        check("超长答案截断并加省略号",
              len(text) == wh.MAX_ANSWER_CHARS and text.endswith("…"),
              len(text))

        # ---- 同成品去重 ----
        p = _tmp_file()
        made.append(p)
        r1 = _rec(output=r"C:\out\同一个.pdf")
        r2 = _rec(output=r"C:\out\别的.pdf")
        wh.add(r1, p)
        wh.add(r2, p)
        wh.add(_rec(output=r"C:\out\同一个.pdf"), p)
        recs = wh.load(p)
        check("同一成品路径只留最新一条",
              len([r for r in recs
                   if r["output"].endswith("同一个.pdf")]) == 1
              and len(recs) == 2, [r["output"] for r in recs])

        # ---- 上限 ----
        old_max = wh.MAX_RECORDS
        wh.MAX_RECORDS = 3
        try:
            for i in range(5):
                wh.add(_rec(output=r"C:\out\%d.pdf" % i), p)
            check("最多保留 MAX_RECORDS 条", len(wh.load(p)) == 3,
                  len(wh.load(p)))
        finally:
            wh.MAX_RECORDS = old_max

        # ---- 删除 / 清空 / get ----
        recs = wh.load(p)
        target = recs[1]["id"]
        left = wh.remove(target, p)
        check("按 id 删除", len(left) == len(recs) - 1
              and wh.get(left, target) is None, len(left))
        wh.clear(p)
        check("清空后为空表", wh.load(p) == [])

        # ---- 坏文件留档 ----
        bad = _tmp_file()
        made.append(bad)
        with open(bad, "w", encoding="utf-8") as fp:
            fp.write("{这不是 JSON")
        check("坏文件读出空表", wh.load(bad) == [])
        folder = os.path.dirname(bad)
        prefix = os.path.basename(bad) + ".bad-"
        quarantined = [name for name in os.listdir(folder)
                       if name.startswith(prefix)]
        check("坏文件改名留档且不丢原文件内容", len(quarantined) == 1,
              quarantined)
        for name in quarantined:
            made.append(os.path.join(folder, name))

        # ---- 兼容纯列表 ----
        bare = _tmp_file()
        made.append(bare)
        with open(bare, "w", encoding="utf-8") as fp:
            json.dump([_rec(), _rec(output=r"C:\out\bare2.pdf")], fp,
                      ensure_ascii=False)
        check("兼容纯列表写法", len(wh.load(bare)) == 2, len(wh.load(bare)))

        # ---- 摘要 / 详情 / 搜索 ----
        full = _rec(answers={"4.2.1": "220/10 = 22"},
                    paper={"size": "B5", "landscape": True,
                           "material": "kraft"})
        line = wh.summarize(full)
        check("摘要含时间/作业名/题数/格式",
              "11-29 15:26" in line and "作业A.pdf" in line
              and "4题" in line and "PDF" in line and "AI" in line, line)
        detail = wh.detail_text(full)
        check("详情含题数与覆盖率",
              "题数：4 题（3 题有答案，覆盖率 75%）" in detail)
        check("详情含笔色", "笔色：#aa2a2e" in detail)
        check("详情含纸张中文名", "纸张：B5 横向 · 牛皮" in detail, detail)
        check("详情含答案快照", "答案快照" in detail and "220/10" in detail)
        check("搜索能按作业名命中", "作业a" in wh.search_blob(full))
        check("搜索不含答案正文",
              "220/10" not in wh.search_blob(full))

        # ---- 纸张中文名与 page_model 对齐 ----
        labels = {key: spec["label"]
                  for key, spec in page_model.PAPER_MATERIALS.items()}
        check("纸张中文名与 page_model 一致", wh._PAPER_LABELS == labels,
              (wh._PAPER_LABELS, labels))

        # ---- 成品路径 ----
        check("成品路径主文件在前",
              wh.output_paths(full)[0] == full["output"])
    finally:
        for path in made:
            try:
                os.remove(path)
            except OSError:
                pass
        if old_env is None:
            os.environ.pop(wh.ENV_OVERRIDE, None)
        else:
            os.environ[wh.ENV_OVERRIDE] = old_env

    bad = [item for item in RESULTS if not item[1]]
    print("\n%d 项：PASS %d，FAIL %d"
          % (len(RESULTS), len(RESULTS) - len(bad), len(bad)))
    for name, _ok, detail in bad:
        print("  FAIL", name, detail)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
