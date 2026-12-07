# -*- coding: utf-8 -*-
"""tests/test_zw_ui.py — 做题窗口（M7）主界面的无头回归。

跑法（在 源码/pdf-layer 下）：
    py -3 tests\\test_zw_ui.py

只验界面结构，不跑识别/AI/生成：窗口能构、顶栏是一行、图标/沙滩条在、
菜单与日志抽屉能开合、编辑区控件齐全。没有显示环境时 SKIP。
"""
import os
import subprocess
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import tempfile  # noqa: E402

import theme  # noqa: E402

# 历史文件放到临时文件，绝不碰真实 %LOCALAPPDATA%\ZTi
_HIST_FD, _HIST_PATH = tempfile.mkstemp(prefix="zw_hist_", suffix=".json")
os.close(_HIST_FD)
os.unlink(_HIST_PATH)
os.environ["ZTI_HISTORY_FILE"] = _HIST_PATH


RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name
          + (("   [" + str(detail) + "]") if detail else ""))


def managed(w):
    try:
        return bool(w.winfo_manager())
    except Exception:
        return False


def main():
    if not theme.available():
        print("SKIP 没有可用的 tkinter/显示，跳过做题窗口界面回归")
        return 0
    import tkinter as tk
    import 做题窗口 as zw

    root = tk.Tk()
    root.withdraw()
    app = None
    try:
        app = zw.WorksheetWindow(root)
        root.update()
        check("窗口构建成功", True)

        # ---- 顶栏 ----
        check("顶栏只有一行（高度 < 90）", app.toolbar.winfo_reqheight() < 90,
              app.toolbar.winfo_reqheight())
        for name in ("btn_ai", "btn_generate", "page_entry", "page_total_label",
                     "log_text", "text_editor", "size_spin", "align_box"):
            check("控件存在：" + name, getattr(app, name, None) is not None)
        check("题号输入收进弹窗（顶栏不再占位）",
              not hasattr(app, "numbers_entry") or app.numbers_entry is None)
        check("更多菜单锚点存在", app._more_anchor is not None)
        try:
            orient = str(app.right_paned.cget("orient"))
        except Exception:
            orient = "?"
        check("预览/答案编辑是横向分栏", orient == "horizontal", orient)
        panes = list(app.right_paned.panes())
        check("右侧两栏（预览 + 编辑）", len(panes) == 2, len(panes))
        try:
            n_tabs = len(app.editor_tabs.tabs())
            tab_texts = [app.editor_tabs.tab(t, "text").strip()
                         for t in app.editor_tabs.tabs()]
        except Exception:
            n_tabs, tab_texts = 0, []
        check("编辑区两个页签（作答/设置）", n_tabs == 2
              and tab_texts == ["作答", "设置"], tab_texts)
        check("答题界面有上传字体入口",
              callable(getattr(app, "_upload_font", None)))
        from tkinter import ttk as _ttk

        def _find_btn(widget, needle):
            try:
                for ch in widget.winfo_children():
                    if isinstance(ch, _ttk.Button) and needle in str(
                            ch.cget("text")):
                        return True
                    if _find_btn(ch, needle):
                        return True
            except Exception:
                pass
            return False

        check("顶栏有字库入口", _find_btn(app.toolbar, "字库"))
        check("顶栏有做题历史入口", _find_btn(app.toolbar, "历史"))

        class _ToolbarWidth(object):
            width = 1200
        app._on_toolbar_configure(_ToolbarWidth())
        check("窄窗口顶栏收成图标/短标签",
              app.btn_ai.cget("text").strip() == "AI"
              and app.btn_history.cget("text") == ""
              and app.btn_generate.cget("text").strip() == "生成",
              (app.btn_ai.cget("text"), app.btn_history.cget("text")))
        _ToolbarWidth.width = 1600
        app._on_toolbar_configure(_ToolbarWidth())
        check("宽窗口恢复完整标签",
              app.btn_history.cget("text").strip() == "历史"
              and app.btn_generate.cget("text").strip() == "生成手写作答",
              (app.btn_history.cget("text"),
               app.btn_generate.cget("text")))
        check("设置里有字库工作台按钮",
              getattr(app, "btn_fontlab", None) is not None)
        check("图标按钮有悬停提示",
              callable(getattr(app, "_tooltip", None)))
        try:
            import fontlab_gui
            has_dialog = callable(getattr(fontlab_gui, "import_dialog", None))
        except Exception:
            has_dialog = False
        check("字体上传对话框可用", has_dialog)
        check("设置里有纸张/材质控件",
              app.paper_size_box.winfo_exists()
              and bool(app._paper_chips) and bool(app._ink_chips))
        check("设置有目录/文件名",
              app.var_outdir.get() != "" and app.var_outname.get() != "")
        check("输出页签有格式选择（PDF/图片）",
              hasattr(app, "var_outfmt") and app._out_fmt() == "pdf")
        app.var_outfmt.set("图片 PNG")
        app._on_out_format_change()
        check("切到图片后文件名/路径都变 .png",
              app._out_fmt() == "png"
              and app._stamped_name().endswith(".png")
              and app._compose_out_path().endswith(".png"),
              (app._stamped_name(), app._compose_out_path()))
        app.var_outfmt.set("PDF")
        app._on_out_format_change()
        check("切回 PDF 后文件名变回 .pdf",
              app._stamped_name().endswith(".pdf"), app._stamped_name())

        # ---- 输出目录不存在时的兜底（绿色包默认没有 out/）----
        with tempfile.TemporaryDirectory(prefix="zw_out_") as td:
            missing = os.path.join(td, "nested", "out")
            got = app._dialog_dir(missing)
            check("另存为初始目录会自动创建或退回已存在目录",
                  bool(got) and os.path.isdir(got), got)
            target, err = app._ensure_outdir(missing)
            check("输出目录不存在时自动创建", not err and os.path.isdir(target),
                  (target, err))
            bad = os.path.join(td, "not_a_dir")
            with open(bad, "w", encoding="utf-8") as fp:
                fp.write("x")
            _target, bad_err = app._ensure_outdir(bad)
            check("输出路径是文件时给出明确错误", bool(bad_err), bad_err)

            # os.startfile 被系统拒绝时，应回退到 explorer.exe
            orig_start = os.startfile
            orig_popen = subprocess.Popen
            calls = []

            class _Dummy:
                pass

            def _fake_start(_path):
                raise PermissionError(13, "拒绝访问。")

            def _fake_popen(args, **_kw):
                calls.append(list(args))
                return _Dummy()

            os.startfile = _fake_start
            subprocess.Popen = _fake_popen
            app.var_outdir.set(missing)
            try:
                app._open_outdir()
            finally:
                os.startfile = orig_start
                subprocess.Popen = orig_popen
            check("startfile 被拒时回退 explorer.exe",
                  bool(calls) and calls[0][0].lower().startswith("explorer"),
                  calls[:1])

        # ---- 图标 / 沙滩条 ----
        import icons
        check("图标模块可用", icons.image("scan", 18) is not None)
        # 2026-12-06 起按设计规范移除了左栏底部的沙滩插画（纯装饰），
        # 所以断言「不再挂载」，而不是「挂上了」。
        check("沙滩插画已按规范移除",
              app._beach is None or not managed(app._beach))
        check("顶栏下有一道浪",
              getattr(app, "_wave", None) is not None
              and managed(app._wave))

        # ---- 菜单 / 日志 ----
        app._popup_menu = lambda menu, widget: None
        try:
            app._show_more_menu()
            check("「更多」菜单可构建", True)
        except Exception:
            check("「更多」菜单可构建", False,
                  traceback.format_exc().splitlines()[-1])
        check("日志默认收起", app._log_open is False
              and not managed(app.log_body))
        app.toggle_log()
        root.update_idletasks()
        check("日志可展开", app._log_open is True and managed(app.log_body))
        app.toggle_log()
        root.update_idletasks()
        check("日志可收起", app._log_open is False and not managed(app.log_body))

        # ---- 做题历史 ----
        import worksheet
        import worksheet_history
        app._dlg_history()
        root.update_idletasks()
        check("做题历史窗口可打开",
              app._history_win is not None
              and app._history_win.winfo_exists())
        empty_text = app._hist_detail.get("1.0", "end")
        check("空历史给出引导", "还没有做题记录" in empty_text)
        rec = worksheet_history.make_record(
            source=os.path.join(REPO, "tests", "fixtures", "worksheet",
                                "作业A.pdf"),
            output=os.path.join(zw.OUT_DIR, "历史测试.pdf"),
            kind="pdf", questions=1, answered=1, coverage=1.0,
            answer_mode="inline", ink=(170, 42, 46),
            paper={"size": "auto", "landscape": False,
                   "material": "clean"},
            answers={"4.2.1": "220/10 = 22"},
            sizes={"4.2.1": 14.0}, aligns={"4.2.1": "center"},
            numbers="4.2.1", pages=2, ai=True, app_version="1.7")
        worksheet_history.add(rec)
        app._hist_records = app._history_load()
        app._history_refresh_list()
        check("历史列表显示 1 条", app._hist_list.size() == 1,
              app._hist_list.size())
        detail = app._hist_detail.get("1.0", "end")
        check("历史详情含题数/答案",
              "1 题有答案" in detail and "220/10" in detail)
        app._hist_filter.set("不存在的关键词")
        app._history_refresh_list()
        check("历史筛选无结果", app._hist_list.size() == 0)
        app._hist_filter.set("")
        app._history_refresh_list()
        # 合成一页版面，验证答案/字号/对齐能按题号还原
        app.live_preview_on = False
        app.spec = {"pages": [{
            "page": 0, "width_pt": 595.0, "height_pt": 842.0,
            "questions": [{
                "id": "Q4.2.1", "number": "4.2.1", "text": "题干",
                "rect": [50, 50, 550, 150],
                "answer_rect": [50, 150, 550, 250],
                "answer_lines": 4, "confidence": 0.9}]}]}
        app.questions = worksheet.questions_brief(app.spec)
        app._full_by_id = {
            "Q4.2.1": app.spec["pages"][0]["questions"][0]}
        check("历史答案按题号还原",
              app._history_apply_answers(rec) == 1
              and app.answers.get("Q4.2.1", "").startswith("220/10"))
        check("历史字号/对齐还原",
              app.sizes.get("Q4.2.1") == 14.0
              and app.aligns.get("Q4.2.1") == "center")
        rec_png = worksheet_history.make_record(
            source=os.path.join(REPO, "tests", "fixtures", "worksheet",
                                "作业A.pdf"),
            output=os.path.join(zw.OUT_DIR, "历史测试.png"),
            kind="png", questions=1, answered=1, coverage=1.0,
            answer_mode="inline", ink=(24, 64, 160),
            answers={"4.2.1": "图"}, app_version="1.7")
        app._history_apply_style(rec_png)
        check("历史续做恢复图片格式",
              app._out_fmt() == "png"
              and app.var_outname.get().endswith("_续做.png"),
              (app._out_fmt(), app.var_outname.get()))
        app.var_outfmt.set("PDF")
        app._on_out_format_change()
        app._history_close()

        # ---- 高级折叠 ----
        check("答案编辑控件齐全（输出目录/文件名）",
              app.var_outdir is not None and app.var_outname is not None
              and len(app.var_rect) == 4)

        # ---- 笔色 / 纸张控件 ----
        check("笔色色块 6 个", len(app._ink_chips) == 6, len(app._ink_chips))
        check("纸张材质色块 6 个", len(app._paper_chips) == 6,
              len(app._paper_chips))
        check("纸张默认跟随作业页", app.paper_size == "auto", app.paper_size)
        check("inline 模式纸张控件置灰",
              str(app.paper_size_box.cget("state")) == "disabled",
              app.paper_size_box.cget("state"))
        app._on_ink_change((170, 42, 46))
        check("笔色可选红色", app.ink_rgb == (170, 42, 46), app.ink_rgb)
        app.var_blank.set(True)
        app._on_answer_mode_change()
        check("空白页模式纸张可选",
              str(app.paper_size_box.cget("state")) == "readonly",
              app.paper_size_box.cget("state"))
        app.var_paper_size.set("B5  176×250")
        app.var_paper_land.set(True)
        app._on_paper_style_change()
        check("纸张尺寸= B5 横向",
              app.paper_size == "B5" and app.paper_landscape is True,
              (app.paper_size, app.paper_landscape))
        app._on_paper_material("kraft")
        check("纸张材质=牛皮", app.paper_kind == "kraft", app.paper_kind)
        # 笔色改成画布小圆点（选中画强调色环，没有文字），纸张仍是带 ✓ 的按钮
        ink_sel = {rgb: dot._sel for rgb, dot in app._ink_chips.items()}
        check("选中色块打勾",
              ink_sel.get((170, 42, 46)) is True
              and sum(1 for v in ink_sel.values() if v) == 1
              and "✓" in app._paper_chips["kraft"].cget("text"),
              (ink_sel, app._paper_chips["kraft"].cget("text")))
        sig = app._answer_signature({"1": "测试"})
        check("预览签名含笔色/纸张",
              "170" in sig and "kraft" in sig and "B5" in sig)

        # ---- 状态 ----
        app.live_preview_on = False
        ok = app.load_source(
            os.path.join(REPO, "tests", "fixtures", "worksheet", "作业A.pdf"),
            numbers="4.2.1,4.2.2")
        check("显式题号同步到输入框",
              ok and app.var_numbers.get() == "4.2.1,4.2.2",
              app.var_numbers.get())
        app._update_status()
        check("状态栏有文案", bool(app.status_label.cget("text")))
    except Exception:
        traceback.print_exc()
        check("主流程未抛异常", False, traceback.format_exc().splitlines()[-1])
    finally:
        try:
            if app is not None:
                app._beach.stop() if app._beach is not None else None
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
        try:
            if os.path.exists(_HIST_PATH):
                os.remove(_HIST_PATH)
            os.environ.pop("ZTI_HISTORY_FILE", None)
        except Exception:
            pass

    total = len(RESULTS)
    bad = [r for r in RESULTS if not r[1]]
    print("\n%d 项：PASS %d，FAIL %d" % (total, total - len(bad), len(bad)))
    for name, _ok, detail in bad:
        print("  FAIL", name, detail)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
