#!/usr/bin/env python3
"""
run_job.py — 單一入口：一張圖檔從進件到產出採購文件的完整流程

n8n 只要：Local File Trigger → Execute Command（本腳本）→ IF（status）→ 通知。
把分流、前處理、呼叫 Claude、驗證、產檔、歸檔全部收在這支可測試的腳本裡，
避免在 n8n 拉 11 個節點、每個節點各自出錯卻沒人知道。

  python C:\\AutoProcurement\\run_job.py "C:\\AutoProcurement\\01_Input\\A-102.pdf" --required-date 2027-01-15

流程：
  1. 排隊鎖（同時只跑一件，其他等候，不會互相覆蓋 02_Temp）
  2. 等檔案大小穩定（取代固定 Wait 3 秒；網路磁碟複製大檔 3 秒不夠）
  3. 重複檔檢查（同一個檔案內容 SHA-256 已成功處理過就跳過，省 API 費用）
  4. 依副檔名前處理：.pdf → preprocess_pdf；.dwg/.dxf → preprocess_dwg
  5. 呼叫 Claude Code（headless），輸出到本工作專屬資料夾；先刪除舊檔，避免讀到上一件的結果
  6. export_docs.py 驗證與產檔；JSON 壞掉時把錯誤回饋給 Claude 重試一次
  7. 原始檔歸檔（成功 → 04_Archive\\YYYYMM，失敗 → 04_Archive\\_failed）、清空 02_Temp
  8. stdout 印一行 JSON（含 notify_text，可直接當通知內文）

退出碼：0 = PASS / NEED_REVIEW / DUPLICATE；1 = ERROR。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INPUT, TEMP, OUTPUT, ARCHIVE = (ROOT / d for d in ("01_Input", "02_Temp", "03_Output", "04_Archive"))
REGISTRY = ARCHIVE / "processed.jsonl"
LOCK = OUTPUT / ".run.lock"
SUPPORTED = {".pdf": "preprocess_pdf.py", ".dwg": "preprocess_dwg.py", ".dxf": "preprocess_dwg.py"}

CLAUDE_PROMPT = """請依照 CLAUDE.md 的規範解析本次工作的圖面。
- 輸入資料夾：{temp}（先讀 manifest.json，依其 reading_order 判讀影像與 CSV/文字檔）
- ERP 料號主檔：{master}
- 將最終純 JSON 寫入：{out}
寫完檔案即結束，不要執行任何其他動作。"""

RETRY_SUFFIX = """

上一次輸出的 JSON 未通過程式檢核，錯誤如下，請修正後覆寫同一個檔案：
{errors}"""


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def acquire_lock(max_wait: int, stale_after: int = 3 * 3600):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    start = time.time()
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {datetime.now().isoformat()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > stale_after:
                    log("移除逾時的舊鎖")
                    LOCK.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.time() - start > max_wait:
                return False
            time.sleep(5)


def release_lock():
    LOCK.unlink(missing_ok=True)


def wait_stable(path: Path, interval=2.0, rounds=3, timeout=600) -> bool:
    """檔案大小連續 rounds 次不變且可被開啟，才視為複製完成。"""
    last, same, t0 = -1, 0, time.time()
    missing_since = None
    while time.time() - t0 < timeout:
        if not path.exists():  # 被刪除或改名：等一下下（防網路磁碟延遲），之後快速失敗
            missing_since = missing_since or time.time()
            if time.time() - missing_since > 10:
                return False
            time.sleep(interval)
            continue
        missing_since = None
        try:
            size = path.stat().st_size
            with open(path, "rb"):
                pass
        except (FileNotFoundError, PermissionError):
            size = -1
        same = same + 1 if size == last and size > 0 else 0
        if same >= rounds:
            return True
        last = size
        time.sleep(interval)
    return False


def registry_lookup(digest: str):
    if not REGISTRY.exists():
        return None
    hit = None
    for line in REGISTRY.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("sha256") == digest and rec.get("status") in ("PASS", "NEED_REVIEW"):
            hit = rec
    return hit


def registry_add(rec: dict):
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    with open(REGISTRY, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def run_py(script: str, args: list[str], timeout: int):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run([sys.executable, str(ROOT / script), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, env=env, cwd=ROOT)
    last = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        return p.returncode, json.loads(last), p.stderr
    except json.JSONDecodeError:
        return p.returncode, {"status": "ERROR", "message": p.stdout[-500:] or p.stderr[-500:]}, p.stderr


def run_claude(prompt: str, claude_bin: str, max_turns: int, timeout: int):
    # prompt 走 stdin 而不是命令列參數：Windows 上 npm 版 claude 是 claude.cmd，
    # 經過 cmd.exe 時多行/中文/引號參數可能被截斷或誤解析；stdin 在各平台都完整送達。
    cmd = [claude_bin, "-p",
           "--allowedTools", "Read,Write,Grep,Glob",   # 不給 Bash：解析不需要執行指令
           "--output-format", "json", "--max-turns", str(max_turns)]
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=ROOT)  # cwd=ROOT 才會載入 ROOT\CLAUDE.md
    except subprocess.TimeoutExpired:
        return {"is_error": True, "subtype": "timeout", "message": f"Claude 超過 {timeout} 秒未完成"}
    except FileNotFoundError:
        return {"is_error": True, "subtype": "not_found", "message": f"找不到 claude 指令：{claude_bin}"}
    try:
        env = json.loads(p.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"is_error": True, "subtype": "bad_output", "message": (p.stderr or p.stdout)[-500:]}
    result_text = str(env.get("result", ""))
    if env.get("is_error") and any(k in result_text.lower() for k in ("not logged in", "/login", "invalid api key")):
        return {"is_error": True, "subtype": "not_authenticated",
                "message": "Claude 未登入：請用 n8n 的執行帳號在終端機執行一次 claude 完成登入，"
                           "或設定環境變數 ANTHROPIC_API_KEY（無人值守建議）"}
    return {"is_error": bool(env.get("is_error")) or p.returncode != 0, "subtype": env.get("subtype"),
            "num_turns": env.get("num_turns"), "total_cost_usd": env.get("total_cost_usd"),
            "message": "" if not env.get("is_error") else str(env.get("result", ""))[-500:]}


def archive(src: Path, job_id: str, failed: bool) -> str:
    dest_dir = ARCHIVE / ("_failed" if failed else datetime.now().strftime("%Y%m"))
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{job_id}__{src.name}"
    try:
        shutil.move(str(src), dest)
        return str(dest)
    except Exception as e:
        return f"歸檔失敗：{e}"


def clear_temp():
    if TEMP.exists():
        for p in TEMP.iterdir():
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)


def notify_text(s: dict) -> str:
    head = {"PASS": "✅【圖面解析完成】ERP 匯入檔與詢價單已就緒",
            "NEED_REVIEW": "⚠️【圖面解析完成－需採購人工覆核】",
            "DUPLICATE": "ℹ️【重複檔案，已略過】",
            "ERROR": "❌【圖面處理失敗】"}[s["status"]]
    lines = [head, f"來源檔：{s.get('source_file')}", f"圖號：{s.get('drawing_no', '-')}　圖名：{s.get('drawing_title', '-')}"]
    if s["status"] == "NEED_REVIEW":
        lines.append("以下問題需確認後再匯入 ERP（完整清單見 Excel「待確認清單」分頁）：")
        for q in s.get("top_issues", []):
            lines.append(f"- {q}")
    if s["status"] == "ERROR":
        lines.append(f"原因：{s.get('message')}")
    if s.get("output_dir"):
        lines.append(f"檔案位置：{s['output_dir']}")
    if s.get("claude", {}).get("total_cost_usd") is not None:
        lines.append(f"本次 Claude 費用：約 US${s['claude']['total_cost_usd']:.2f}")
    return "\n".join(lines)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="圖面 → 採購文件 單一入口")
    ap.add_argument("file", help="01_Input 內的新圖檔（n8n：{{ $json.path }}）")
    ap.add_argument("--required-date", help="請購需求日期 YYYY-MM-DD（圖面上沒有，由請購單帶入）")
    ap.add_argument("--claude-bin", default=shutil.which("claude") or "claude")
    ap.add_argument("--max-turns", type=int, default=40, help="切塊圖多時每張圖都要一次 Read，10 回合不夠")
    ap.add_argument("--claude-timeout", type=int, default=1800)
    ap.add_argument("--lock-wait", type=int, default=3600, help="排隊最多等幾秒")
    ap.add_argument("--reprocess", action="store_true", help="忽略重複檔檢查")
    ap.add_argument("--keep-temp", action="store_true")
    ap.add_argument("--fixture", help="測試用：跳過 Claude，直接用這份 JSON 當解析結果")
    ap.add_argument("--exit-zero", action="store_true",
                    help="一律以 0 結束（n8n 用）：失敗也走 IF 節點的 ERROR 分支發通知，而不是節點直接報錯中斷")
    ap.add_argument("--export-args", default="", help="額外傳給 export_docs.py 的參數，例如 \"--force\"")
    args = ap.parse_args(argv)

    src = Path(args.file).resolve()
    job_id = f"{datetime.now():%Y%m%d-%H%M%S}_{re.sub(r'[^0-9A-Za-z_-]+', '_', src.stem)[:40]}"
    s = {"status": "ERROR", "job_id": job_id, "source_file": src.name}

    def emit(code):
        s["notify_text"] = notify_text(s)
        print(json.dumps(s, ensure_ascii=False))
        return code

    def finish(code):  # 真正輸出在 finally：歸檔、登錄完成後才印，archived_to 才會在摘要裡
        s["_code"] = code
        return code

    if not acquire_lock(args.lock_wait):
        s["message"] = "排隊逾時：前一件工作仍在執行（原始檔未移動，可重新觸發）"
        return emit(1)
    failed = True
    try:
        if not wait_stable(src):
            s["message"] = "檔案不存在或持續寫入中（複製未完成）"
            return finish(1)
        if src.suffix.lower() not in SUPPORTED:
            s["message"] = f"不支援的副檔名 {src.suffix}（只收 .pdf / .dwg / .dxf）"
            s["archived_to"] = archive(src, job_id, failed=True)
            return finish(1)

        digest = sha256(src)
        s["sha256"] = digest
        prev = None if args.reprocess else registry_lookup(digest)
        if prev:
            s.update(status="DUPLICATE", message=f"相同內容已於工作 {prev['job_id']} 處理過",
                     output_dir=prev.get("output_dir"))
            s["archived_to"] = archive(src, job_id, failed=False)
            failed = False
            return finish(0)

        # 4. 前處理
        clear_temp()
        temp_dir, out_dir = TEMP / job_id, OUTPUT / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        s["output_dir"] = str(out_dir)
        log(f"前處理 {src.name}")
        rc, pre, _ = run_py(SUPPORTED[src.suffix.lower()], [str(src), "--out", str(temp_dir)], timeout=900)
        s["preprocess"] = pre
        if rc != 0 or pre.get("status") != "OK":
            s["message"] = f"前處理失敗：{pre.get('message')}"
            return finish(1)

        # 5–6. Claude 解析 + 驗證（壞掉重試一次）
        parsed = out_dir / "parsed_data.json"
        master = ROOT / "erp_master_items.csv"
        prompt = CLAUDE_PROMPT.format(temp=temp_dir.relative_to(ROOT), out=parsed.relative_to(ROOT),
                                      master=master.name if master.exists() else "（無主檔，料號一律填 待對應）")
        export_args = [ "-i", str(parsed), "-o", str(out_dir)] + args.export_args.split()
        if args.required_date:
            export_args += ["--default-required-date", args.required_date]

        exp = {}
        for attempt in (1, 2):
            parsed.unlink(missing_ok=True)  # 先刪：絕不讀到上一件的結果
            if args.fixture:
                shutil.copy(args.fixture, parsed)
                s["claude"] = {"is_error": False, "subtype": "fixture"}
            else:
                log(f"呼叫 Claude（第 {attempt} 次）")
                s["claude"] = run_claude(prompt, args.claude_bin, args.max_turns, args.claude_timeout)
                if s["claude"]["is_error"] and not parsed.exists():
                    s["message"] = f"Claude 執行失敗（{s['claude'].get('subtype')}）：{s['claude'].get('message')}"
                    return finish(1)
            if not parsed.exists():
                s["message"] = "Claude 未產出 parsed_data.json"
                return finish(1)
            rc, exp, _ = run_py("export_docs.py", export_args, timeout=600)
            structural = [i for i in exp.get("issues", []) if i.get("code") in ("BAD_JSON", "SCHEMA")]
            if exp.get("status") != "ERROR" or attempt == 2 or args.fixture or not structural:
                break
            prompt += RETRY_SUFFIX.format(errors="\n".join(i["message"] for i in structural[:20]))

        s["export"] = exp
        try:
            info = json.loads(parsed.read_text(encoding="utf-8-sig")).get("project_info", {})
            s["drawing_no"], s["drawing_title"] = info.get("drawing_no"), info.get("drawing_title")
        except Exception:
            pass
        if exp.get("status") == "ERROR":
            s["message"] = "; ".join(i.get("message", "") for i in exp.get("issues", [])[:3])
            return finish(1)

        s["status"] = exp["status"]
        s["files"] = exp.get("files", {})
        s["top_issues"] = [f"{'項次 ' + i['item_seq'] + '：' if i['item_seq'] != '-' else ''}{i['message']}"
                           for i in exp.get("issues", []) if i["level"] in ("BLOCK", "REVIEW")][:10]
        failed = False
        return finish(0)
    except Exception as e:
        s["message"] = f"{type(e).__name__}: {e}"
        return finish(1)
    finally:
        if src.exists() and s.get("status") != "DUPLICATE" and "archived_to" not in s:
            s["archived_to"] = archive(src, job_id, failed=failed)
        registry_add({k: s.get(k) for k in ("job_id", "sha256", "source_file", "status", "output_dir")}
                     | {"at": datetime.now().isoformat(timespec="seconds")})
        if not args.keep_temp and not failed:
            clear_temp()
        release_lock()
        emit(s.pop("_code", 1))


if __name__ == "__main__":
    code = main()
    sys.exit(0 if "--exit-zero" in sys.argv else code)
