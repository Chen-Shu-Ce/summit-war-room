#!/usr/bin/env python3
"""
selftest.py — 部署前自我檢查（Windows / Mac / Linux 通用）

在要跑 n8n 的那台電腦上執行：
    python C:\\AutoProcurement\\selftest.py                 # 環境 + 端到端（不呼叫 Claude，不花錢）
    python C:\\AutoProcurement\\selftest.py --with-claude   # 再加一次真實 Claude 解析（約 US$0.5）

做什麼：
  A. 環境：Python 版本、套件、中文字型、claude 指令、ODA File Converter、主控台編碼
  B. 端到端：把整個專案複製到「含空格與中文」的暫存路徑，用含空格的中文檔名跑
     PDF / DXF / 重複檔 / 兩件同時進件 / 不支援副檔名，逐一驗證產出檔、歸檔、鎖釋放
  C.（選用）真實 Claude：用程式產生的測試圖跑一次完整解析

不會動到正式的 01_Input / 03_Output / 04_Archive。結果印成表格，並寫入 selftest_report.json。
退出碼：0 = 全部通過（WARN 不算失敗）；1 = 有 FAIL。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESULTS: list[dict] = []


def record(group, name, status, detail=""):
    RESULTS.append({"group": group, "check": name, "status": status, "detail": str(detail)[:400]})
    mark = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]", "SKIP": "[SKIP]"}[status]
    print(f"{mark} {group} | {name}: {detail}", flush=True)


# ───────────────────────── A. 環境 ─────────────────────────

def check_env():
    g = "環境"
    v = sys.version_info
    record(g, "Python 版本", "PASS" if v >= (3, 10) else "FAIL", platform.python_version())
    record(g, "作業系統", "PASS", f"{platform.system()} {platform.release()} ({platform.machine()})")
    from importlib import metadata
    for mod, pipname in [("pymupdf", "pymupdf"), ("ezdxf", "ezdxf"), ("openpyxl", "openpyxl"),
                         ("reportlab", "reportlab"), ("jsonschema", "jsonschema")]:
        try:
            importlib.import_module(mod)
            record(g, f"套件 {pipname}", "PASS", metadata.version(pipname))
        except Exception as e:
            record(g, f"套件 {pipname}", "FAIL", f"pip install {pipname}（{e}）")

    enc = getattr(sys.stdout, "encoding", "?")
    record(g, "主控台編碼", "PASS" if enc and enc.lower().replace("-", "") == "utf8" else "WARN",
           f"{enc}（腳本已自行改用 UTF-8 輸出；此項僅供參考）")

    try:
        sys.path.insert(0, str(ROOT))
        import export_docs
        from reportlab.pdfbase import pdfmetrics
        export_docs.register_font(None)
        face = pdfmetrics.getFont("CJK").face
        record(g, "RFQ 中文字型", "PASS", getattr(face, "filename", "已註冊"))
    except Exception as e:
        record(g, "RFQ 中文字型", "FAIL", f"{e}；請用環境變數 RFQ_FONT 指定 .ttf/.ttc")

    claude = shutil.which("claude")
    if not claude:
        record(g, "claude 指令", "FAIL", "PATH 找不到 claude；n8n 的執行帳號也必須找得到")
    else:
        try:
            out = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=60,
                                 encoding="utf-8", errors="replace")
            kind = Path(claude).suffix.lower() or "(無副檔名)"
            note = "；npm 版為 .cmd 批次檔，prompt 已改走 stdin 避開 cmd.exe 參數問題" if kind == ".cmd" else ""
            record(g, "claude 指令", "PASS", f"{claude} {out.stdout.strip()}{note}")
        except Exception as e:
            record(g, "claude 指令", "FAIL", e)
    if os.environ.get("ANTHROPIC_API_KEY"):
        record(g, "Claude 認證", "PASS", "已設定 ANTHROPIC_API_KEY（無人值守建議做法）")
    else:
        record(g, "Claude 認證", "WARN",
               "未設 ANTHROPIC_API_KEY：須確認 n8n 的執行帳號就是登入 claude 的帳號（--with-claude 可實測）")

    try:
        from ezdxf.addons import odafc
        record(g, "ODA File Converter（讀 .dwg）", "PASS" if odafc.is_installed() else "WARN",
               "已安裝" if odafc.is_installed() else "未安裝：只能處理 .pdf / .dxf")
    except Exception as e:
        record(g, "ODA File Converter（讀 .dwg）", "WARN", e)

    for d in ("01_Input", "02_Temp", "03_Output", "04_Archive"):
        p = ROOT / d
        try:
            p.mkdir(exist_ok=True)
            t = p / ".write_test"
            t.write_text("x")
            t.unlink()
            record(g, f"資料夾可寫入 {d}", "PASS", str(p))
        except Exception as e:
            record(g, f"資料夾可寫入 {d}", "FAIL", e)
    if (ROOT / "erp_master_items.csv").exists():
        try:
            import export_docs
            n = len(export_docs.load_master(ROOT / "erp_master_items.csv"))
            record(g, "ERP 料號主檔", "PASS", f"{n} 筆")
        except Exception as e:
            record(g, "ERP 料號主檔", "FAIL", e)
    else:
        record(g, "ERP 料號主檔", "WARN", "未放 erp_master_items.csv：料號一律待對應")


# ───────────────────────── B. 端到端 ─────────────────────────

def make_test_pdf(path: Path):
    """用 PyMuPDF 內建繁中字型產生 A3 測試圖（不依賴系統字型）。"""
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=1190.5, height=841.9)  # A3 橫式（pt）
    page.draw_rect(pymupdf.Rect(28, 28, 1162, 813))
    lines = ["二樓平台平面圖 S=1/50", "B1 ━━━━━━━━━━━━━━━━", "B2 ━━━━━━━━━━━━━━━━",
             "B3 ━━━━━━━━━━━━━━━━", "B4 ━━━━━━━━━━━━━━━━",
             "註：1. 鋼構件除註明外，表面處理為紅丹防鏽底漆二度。 2. 高張力螺栓採 F8T 熱浸鍍鋅。",
             "材料表：項次1 H型鋼大梁 B1~B4  H300x150x6.5x9 L=6000  材質(空白)  數量 6 支",
             "        項次2 高張力螺栓組 M20x65L F8T 96 組",
             "        項次3 連接板 PL-12x150x250 SS400 16 片",
             "圖號 S-301 REV1   圖名 二樓平台鋼構配置及材料表   單位 mm"]
    for i, t in enumerate(lines):
        page.insert_text((80, 90 + i * 40), t, fontname="china-t", fontsize=11)
    doc.save(path)


def make_test_dxf(path: Path):
    import ezdxf
    doc = ezdxf.new(setup=True)
    lamp = doc.blocks.new("LAMP_T5")
    lamp.add_circle((0, 0), 100)
    room = doc.blocks.new("ROOM_4LAMP")
    for x in (0, 1000, 2000, 3000):
        room.add_blockref("LAMP_T5", (x, 0))
    msp = doc.modelspace()
    for i in range(3):
        msp.add_blockref("ROOM_4LAMP", (0, i * 2000), dxfattribs={"layer": "E-LIGHT"})
    m = msp.add_blockref("LAMP_T5", (12000, 0), dxfattribs={"layer": "E-LIGHT"})
    m.dxf.row_count, m.dxf.column_count, m.dxf.row_spacing, m.dxf.column_spacing = 2, 3, 500, 500
    msp.add_text("燈具 T5 28W x2", dxfattribs={"height": 150, "layer": "E-NOTE"})
    doc.saveas(path)


def run_job(root: Path, file: Path, *extra, timeout=900):
    p = subprocess.run([sys.executable, str(root / "run_job.py"), str(file), "--exit-zero", *extra],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    try:
        return p.returncode, json.loads(p.stdout.strip().splitlines()[-1]), p.stderr
    except Exception:
        return p.returncode, {"status": "UNPARSEABLE", "stdout": p.stdout[-300:], "stderr": p.stderr[-300:]}, p.stderr


def expect(g, name, cond, detail):
    record(g, name, "PASS" if cond else "FAIL", detail)
    return cond


def check_e2e(with_claude: bool):
    g = "端到端"
    base = Path(tempfile.mkdtemp(prefix="selftest_"))
    root = base / "測試 資料夾" / "AutoProcurement"   # 空格 + 中文路徑：Windows 最常出事的情境
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(
        "01_Input", "02_Temp", "03_Output", "04_Archive", "__pycache__", "selftest_report.json",
        "erp_master_items.csv"))
    for d in ("01_Input", "02_Temp", "03_Output", "04_Archive"):
        (root / d).mkdir()
    shutil.copy(root / "erp_master_items.sample.csv", root / "erp_master_items.csv")
    inp = root / "01_Input"
    req = (date.today() + timedelta(days=30)).isoformat()
    sample = root / "examples" / "parsed_data.sample.json"
    clean = root / "examples" / "parsed_data.clean.json"
    record(g, "測試路徑", "PASS", str(root))

    try:
        # 1. PDF + 有問題的範例 → NEED_REVIEW，只出 Excel
        pdf = inp / "二樓 平台 S-301.pdf"
        make_test_pdf(pdf)
        rc, s, err = run_job(root, pdf, "--fixture", str(sample), "--required-date", req)
        out = Path(s.get("output_dir", "."))
        expect(g, "PDF＋待確認範例 → NEED_REVIEW", s.get("status") == "NEED_REVIEW",
               s.get("status") + " " + str(s.get("message") or ""))
        expect(g, "前處理產生切塊與 manifest", (s.get("preprocess") or {}).get("images", 0) >= 2,
               s.get("preprocess"))
        expect(g, "NEED_REVIEW 只產出 Excel", any(out.glob("*.xlsx")) and not any(out.glob("*.csv")),
               [p.name for p in out.iterdir()] if out.exists() else "無輸出資料夾")
        expect(g, "原始檔已歸檔", not pdf.exists() and Path(s.get("archived_to", "")).exists(),
               s.get("archived_to"))
        expect(g, "通知內文含中文", "需採購人工覆核" in s.get("notify_text", ""), s.get("notify_text", "")[:60])

        # 2. 同內容換檔名再丟一次 → DUPLICATE
        src = next((root / "04_Archive").rglob("*二樓 平台 S-301.pdf"))
        shutil.copy(src, inp / "重複 檔案.pdf")
        rc, s, _ = run_job(root, inp / "重複 檔案.pdf", "--fixture", str(sample))
        expect(g, "同內容重複檔 → DUPLICATE（不再呼叫 Claude）", s.get("status") == "DUPLICATE", s.get("message"))

        # 3. DXF + 乾淨範例 → PASS，產出 ERP CSV 與 RFQ PDF
        dxf = inp / "機電 E-201.dxf"
        make_test_dxf(dxf)
        rc, s, err = run_job(root, dxf, "--fixture", str(clean), "--required-date", req)
        out = Path(s.get("output_dir", "."))
        expect(g, "DXF＋乾淨範例 → PASS", s.get("status") == "PASS",
               f"{s.get('status')} {s.get('message') or ''} {s.get('top_issues') or ''}")
        expect(g, "ERP CSV 已產出", any(out.glob("*.csv")), [p.name for p in out.glob("*")] if out.exists() else "")
        rfqs = list(out.glob("RFQ-*.pdf"))
        expect(g, "RFQ PDF 依供應商分 3 份", len(rfqs) == 3, [p.name for p in rfqs])
        tmp_job = root / "02_Temp"
        expect(g, "成功後 02_Temp 已清空", not any(tmp_job.iterdir()), list(tmp_job.iterdir()))
        blocks = list((root / "03_Output").rglob("cad_blocks.csv"))  # temp 已清；從前處理摘要驗證
        pre = s.get("preprocess") or {}
        expect(g, "DXF 圖塊計數（巢狀＋陣列）", pre.get("blocks_rows", 0) >= 2, pre)

        # 4. 兩件同時進件 → 排隊，皆完成
        a, b = inp / "同時 A.dxf", inp / "同時 B.dxf"
        make_test_dxf(a)
        make_test_dxf(b)
        with open(b, "a", encoding="utf-8") as f:
            f.write("\n")  # 內容不同，避免被判重複
        with open(a, "a", encoding="utf-8") as f:
            f.write("\n\n")
        res = {}
        ts = [threading.Thread(target=lambda k, f: res.__setitem__(k, run_job(root, f, "--fixture", str(clean),
                                                                                "--required-date", req)[1]),
                               args=(k, f)) for k, f in (("A", a), ("B", b))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        expect(g, "兩件同時進件皆完成（排隊鎖）",
               res.get("A", {}).get("status") == "PASS" and res.get("B", {}).get("status") == "PASS",
               {k: v.get("status") for k, v in res.items()})
        expect(g, "鎖已釋放", not (root / "03_Output" / ".run.lock").exists(), "")

        # 5. 不支援的副檔名 → ERROR 並移到 _failed
        txt = inp / "說明.txt"
        txt.write_text("x", encoding="utf-8")
        rc, s, _ = run_job(root, txt)
        expect(g, "不支援副檔名 → ERROR＋移至 _failed",
               s.get("status") == "ERROR" and "_failed" in s.get("archived_to", ""), s.get("message"))

        # 6. 真實 Claude（選用）
        if with_claude:
            pdf3 = inp / "真實解析 S-301.pdf"
            make_test_pdf(pdf3)
            t0 = time.time()
            rc, s, err = run_job(root, pdf3, "--required-date", req, "--reprocess", timeout=2400)
            c = s.get("claude") or {}
            msg = f"{s.get('status')} {round(time.time() - t0)}s 費用 US${c.get('total_cost_usd')} " \
                  f"回合 {c.get('num_turns')} {s.get('message') or ''}"
            if s.get("status") in ("PASS", "NEED_REVIEW"):
                found = " ".join(s.get("top_issues", []))
                record("Claude", "真實解析", "PASS", msg)
                record("Claude", "抓到材質空白", "PASS" if "material" in found or "材質" in found else "WARN", found[:200])
            else:
                low = (s.get("message") or "").lower()
                hint = "（未登入或無 API Key）" if any(k in low for k in ("login", "api key", "auth", "credit")) else ""
                record("Claude", "真實解析", "FAIL", msg + hint)
        else:
            record("Claude", "真實解析", "SKIP", "加 --with-claude 才會執行（約 US$0.5）")
    except Exception as e:
        record(g, "端到端執行", "FAIL", f"{type(e).__name__}: {e}")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def check_claude_invocation():
    """CI 用：不需登入。驗證 Windows 上 claude（npm 版為 .cmd）能收到多行中文 prompt 與
    逗號參數，且 run_job 能解析回傳的 JSON。未登入時預期回傳 is_error=True 的 JSON。"""
    g = "Claude 呼叫"
    claude = shutil.which("claude")
    if not claude:
        record(g, "呼叫測試", "SKIP", "找不到 claude")
        return
    sys.path.insert(0, str(ROOT))
    import run_job as rj
    res = rj.run_claude("測試第一行\n第二行：請回覆 OK\n含\"引號\"與 & | < > 特殊字元", claude, 1, 180)
    sub = res.get("subtype")
    ok = sub not in ("not_found", "bad_output", "timeout")
    if sub == "not_authenticated":
        record(g, "未登入時的錯誤訊息", "PASS", res.get("message"))
    record(g, "多行中文 prompt 經 stdin 傳入", "PASS" if ok else "FAIL",
           f"subtype={sub} is_error={res.get('is_error')} {res.get('message', '')[:200]}")


def gh_annotations():
    """在 GitHub Actions 上把結果輸出成 annotation，方便不開網頁也讀得到。"""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    esc = lambda t: t.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    lines = [f"{r['status']} {r['group']} | {r['check']}: {r['detail'][:160]}" for r in RESULTS]
    for i in range(0, len(lines), 40):
        print(f"::notice title=selftest {platform.system()} part {i // 40 + 1}::{esc(chr(10).join(lines[i:i + 40]))}")
    for r in RESULTS:
        if r["status"] == "FAIL":
            print(f"::error title={esc(r['group'] + ' ' + r['check'])}::{esc(r['detail'])}")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="部署前自我檢查")
    ap.add_argument("--with-claude", action="store_true", help="加跑一次真實 Claude 解析（約 US$0.5）")
    ap.add_argument("--ci", action="store_true", help="CI 用：加測 claude 呼叫（不需登入、不花費）")
    ap.add_argument("--report", default=str(ROOT / "selftest_report.json"))
    args = ap.parse_args()
    check_env()
    check_e2e(args.with_claude)
    if args.ci:
        check_claude_invocation()
    fails = [r for r in RESULTS if r["status"] == "FAIL"]
    warns = [r for r in RESULTS if r["status"] == "WARN"]
    summary = {"ok": not fails, "fail": len(fails), "warn": len(warns), "platform": platform.platform(),
               "python": platform.python_version(), "results": RESULTS}
    Path(args.report).write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    gh_annotations()
    print(f"\n結果：{'全部通過' if not fails else f'{len(fails)} 項失敗'}，{len(warns)} 項提醒。報告：{args.report}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
