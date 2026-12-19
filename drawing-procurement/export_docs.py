#!/usr/bin/env python3
"""
export_docs.py — 圖面解析結果 → Excel 採購總表 / ERP 匯入 CSV / 依供應商分類 RFQ PDF

設計原則：不信任 LLM 輸出。先做 Schema 驗證 + 業務規則檢核（數量×單重、旗標一致性、
跨欄位矛盾），再決定能產出哪些檔案。

用法（n8n Execute Command 節點）：
    python export_docs.py                                   # 預設讀 ./Output/parsed_data.json
    python export_docs.py -i ./Output/parsed_data.json -o ./Output
    python export_docs.py --validate-only                   # 只檢核，不產檔
    python export_docs.py --force                           # 有待確認項仍強制產出（RFQ/ERP 標示草稿）
    python export_docs.py --strict-exit                     # 需人工確認時 exit 2（預設 exit 0）

stdout 永遠輸出一行 JSON 摘要，供 n8n 的 IF 節點判斷：
    {"status": "PASS" | "NEED_REVIEW" | "ERROR", "files": {...}, "issues": [...]}

退出碼：0 = PASS 或 NEED_REVIEW（加 --strict-exit 時 NEED_REVIEW = 2）；1 = 輸入/格式錯誤。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

PENDING = "待確認"
UNMAPPED = "待對應"
SUPPLIER_CATEGORIES = ["鋼構廠", "水電材料商", "五金標準品", "CNC機械加工廠", "表面處理廠", "其他"]
SUPPLIER_CODE = {
    "鋼構廠": "STL", "水電材料商": "MEP", "五金標準品": "HDW",
    "CNC機械加工廠": "CNC", "表面處理廠": "SRF", "其他": "OTH",
}
# 決定一個品項能否送詢價的關鍵欄位：任何一個是「待確認」就不能報價
RFQ_CRITICAL_FIELDS = ["specification", "material", "surface_treatment", "quantity", "unit"]
WEIGHT_TOLERANCE = 0.005  # 數量×單重 與 總重 允許 0.5% 誤差（四捨五入）

HERE = Path(__file__).resolve().parent
DEFAULT_SCHEMA = HERE / "schema" / "parsed_data.schema.json"
DEFAULT_CONFIG = HERE / "templates" / "company.json"
DEFAULT_ERP_COLUMNS = HERE / "templates" / "erp_columns.json"
DEFAULT_MASTER = HERE / "erp_master_items.csv"
MASTER_CODE_COLUMNS = ["料號", "品號", "item_code", "erp_item_code", "ItemCode", "PartNo"]
MASTER_NAME_COLUMNS = ["品名", "item_name", "ItemName", "名稱"]

# 中文字型：依序嘗試，Windows / macOS / Linux / NAS 常見路徑。可用 --font 覆寫。
FONT_CANDIDATES = [
    ("C:/Windows/Fonts/msjh.ttc", 0),
    ("C:/Windows/Fonts/mingliu.ttc", 0),
    ("C:/Windows/Fonts/kaiu.ttf", None),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/Library/Fonts/Arial Unicode.ttf", None),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
]


# ───────────────────────────── 檢核 ─────────────────────────────

@dataclass
class Issue:
    level: str          # "BLOCK" 阻擋ERP/RFQ | "REVIEW" 需人工確認 | "WARN" 提醒
    item_seq: str       # "-" 表示整份文件層級
    code: str
    message: str

    def as_dict(self):
        return {"level": self.level, "item_seq": self.item_seq, "code": self.code, "message": self.message}


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)

    def add(self, level, seq, code, msg):
        self.issues.append(Issue(level, seq, code, msg))

    def items_with(self, *levels):
        return {i.item_seq for i in self.issues if i.level in levels and i.item_seq != "-"}

    @property
    def needs_review(self):
        return any(i.level in ("BLOCK", "REVIEW") for i in self.issues)


def load_json_lenient(path: Path):
    """容忍 LLM 偶爾違規加上 ```json 圍欄或前後寒暄文字。"""
    raw = path.read_text(encoding="utf-8-sig")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.S)
    if fenced:
        return json.loads(fenced.group(1))
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        return json.loads(raw[start:end + 1])
    raise ValueError("檔案內找不到可解析的 JSON 物件")


def schema_validate(data, schema_path: Path, rep: Report):
    try:
        import jsonschema
    except ImportError:
        rep.add("WARN", "-", "NO_JSONSCHEMA", "未安裝 jsonschema，跳過 Schema 驗證（pip install jsonschema）")
        return
    if not schema_path.exists():
        rep.add("WARN", "-", "NO_SCHEMA", f"找不到 Schema 檔：{schema_path}")
        return
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        path = list(err.path)
        seq = "-"
        if len(path) >= 2 and path[0] == "bom_items" and isinstance(path[1], int):
            try:
                seq = str(data["bom_items"][path[1]].get("item_seq", f"#{path[1]}"))
            except Exception:
                seq = f"#{path[1]}"
        loc = "/".join(str(p) for p in path) or "(root)"
        rep.add("BLOCK", seq, "SCHEMA", f"{loc}: {err.message}")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# 領域規則：已知的「圖面寫了但工程上有問題」組合。只提醒，不改資料。
def domain_rules(item, rep: Report):
    seq = item.get("item_seq", "?")
    mat = str(item.get("material", "")).upper()
    surf = str(item.get("surface_treatment", ""))
    if re.search(r"F1[01]T|S10T|10\.9", mat) and re.search(r"鍍鋅|galvaniz|HDG", surf, re.I):
        rep.add("REVIEW", seq, "HTB_GALV",
                f"材質 {item.get('material')} + {surf}：10.9 級以上高張力螺栓熱浸鍍鋅有氫脆／延遲破壞風險，"
                "JIS 體系鍍鋅高張力螺栓一般採 F8T。請與設計單位確認等級或改表面處理。")
    notes = str(item.get("rfq_notes", "")) + str(item.get("specification", ""))
    if "同心度" in notes:
        rep.add("WARN", seq, "GDT_CONCENTRICITY",
                "使用「同心度」：ASME Y14.5-2018 已刪除同心度符號，加工廠可能改以位置度或圓周偏轉檢驗，"
                "建議確認檢驗方式（ISO 1101 仍保留）。")


def load_master(path: Path):
    """讀 ERP 料號主檔，回傳 {料號: 品名}。自動辨識 UTF-8 / Big5 與料號欄名。"""
    if not path or not Path(path).exists():
        return None
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "cp950"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"無法判斷主檔編碼：{path}")
    rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        return {}
    cols = rows[0].keys()
    code_col = next((c for c in MASTER_CODE_COLUMNS if c in cols), None)
    if code_col is None:
        raise ValueError(f"主檔找不到料號欄（可用欄名：{', '.join(MASTER_CODE_COLUMNS)}）")
    name_col = next((c for c in MASTER_NAME_COLUMNS if c in cols), None)
    return {r[code_col].strip(): (r.get(name_col) or "").strip() for r in rows if r.get(code_col)}


def master_validate(data, master: dict, rep: Report):
    """LLM 可能編出看起來合理但不存在的料號：主檔查無此號一律阻擋。"""
    for it in data.get("bom_items", []):
        code = str(it.get("erp_item_code", "")).strip()
        if code in ("", UNMAPPED, PENDING):
            continue
        if code not in master:
            rep.add("BLOCK", str(it.get("item_seq")), "ERP_CODE_NOT_IN_MASTER",
                    f"料號 {code} 不存在於 ERP 主檔（疑似 AI 自行編造），請改為待對應或人工指定")


def business_validate(data, rep: Report):
    info = data.get("project_info", {}) or {}
    items = data.get("bom_items", []) or []
    seqs = [str(i.get("item_seq", "")) for i in items]

    # 1. 項次重複
    dup = {s for s in seqs if seqs.count(s) > 1}
    for s in sorted(dup):
        rep.add("BLOCK", s, "DUP_SEQ", f"項次 {s} 重複出現")

    # 2. 疑問清單引用了不存在的項次（LLM 常見的自相矛盾）
    for q in info.get("clarification_needed", []) or []:
        for ref in re.findall(r"項次\s*([0-9]{3,})", q):
            if ref not in seqs:
                rep.add("REVIEW", "-", "ORPHAN_CLARIFICATION",
                        f"疑問清單提到項次 {ref}，但 bom_items 中沒有此項次（漏列品項？）：「{q}」")
    if info.get("clarification_needed"):
        rep.add("REVIEW", "-", "CLARIFICATION", f"文件層級有 {len(info['clarification_needed'])} 項待釐清疑問")

    any_item_review = False
    for it in items:
        seq = str(it.get("item_seq", "?"))
        pending_fields = [k for k, v in it.items() if v == PENDING]
        critical_pending = [k for k in pending_fields if k in RFQ_CRITICAL_FIELDS]
        if critical_pending:
            rep.add("BLOCK", seq, "PENDING_CRITICAL", f"關鍵欄位待確認：{', '.join(critical_pending)}（不可詢價/入ERP）")
        other_pending = [k for k in pending_fields if k not in RFQ_CRITICAL_FIELDS]
        # 重量只對「以重量計價」的鋼構件是採購關鍵；螺栓、零件等以件/組計價，缺重量只提醒
        weight_keys = {"unit_weight_kg", "total_weight_kg", "weight_basis"}
        weight_matters = it.get("supplier_category") == "鋼構廠"
        soft = [k for k in other_pending if k in weight_keys and not weight_matters]
        hard = [k for k in other_pending if k not in soft]
        if hard:
            rep.add("REVIEW", seq, "PENDING_FIELD", f"欄位待確認：{', '.join(hard)}")
        if soft:
            rep.add("WARN", seq, "PENDING_WEIGHT", "重量未標註（非以重量計價品項，不影響詢價）")

        flag = it.get("confidence_flag")
        if flag == "NEED_REVIEW":
            any_item_review = True
            already = any(i.item_seq == seq and i.level in ("BLOCK", "REVIEW") for i in rep.issues)
            if not already:  # 解析端的疑慮一定保留，不因其他規則降級而被吃掉
                rep.add("REVIEW", seq, "FLAGGED", "品項被解析端標記 NEED_REVIEW（原因見疑問清單）")
        elif flag == "OK" and [k for k in pending_fields if k != "erp_required_date"]:
            rep.add("REVIEW", seq, "FLAG_MISMATCH", "confidence_flag=OK 但仍有待確認欄位，旗標不一致")
        if pending_fields:
            any_item_review = True

        q, uw, tw = it.get("quantity"), it.get("unit_weight_kg"), it.get("total_weight_kg")
        if _num(q) and it.get("unit") in ("支", "件", "組", "個", "台", "只", "套", "顆", "片") and q != int(q):
            rep.add("REVIEW", seq, "FRACTIONAL_QTY", f"計件單位「{it.get('unit')}」但數量為小數 {q}")
        if _num(q) and _num(uw) and _num(tw):
            expect = q * uw
            if expect == 0 and tw != 0 or expect and abs(tw - expect) / expect > WEIGHT_TOLERANCE:
                rep.add("BLOCK", seq, "WEIGHT_MISMATCH",
                        f"總重 {tw} kg ≠ 數量 {q} × 單重 {uw} = {round(expect, 3)} kg")
        if it.get("weight_basis") == "理論計算":
            rep.add("WARN", seq, "WEIGHT_THEORETICAL", "重量為理論計算值，非圖面標註，報價/計重以實際為準")

        code = it.get("erp_item_code", "")
        if code in ("", UNMAPPED, PENDING):
            rep.add("WARN", seq, "ERP_UNMAPPED", "ERP 料號未對應：ERP 匯入檔的料號欄將留空，匯入前須補料號")

        d = it.get("erp_required_date")
        if isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            try:
                if datetime.strptime(d, "%Y-%m-%d").date() < date.today():
                    rep.add("REVIEW", seq, "DATE_PAST", f"需求日期 {d} 已早於今天")
            except ValueError:
                rep.add("BLOCK", seq, "DATE_INVALID", f"需求日期 {d} 不是有效日期")

        domain_rules(it, rep)

    # 3. parse_status 與明細一致性
    status = info.get("parse_status")
    if status == "OK" and (any_item_review or info.get("clarification_needed")):
        rep.add("REVIEW", "-", "STATUS_MISMATCH", "parse_status=OK 但明細或疑問清單顯示需人工確認，已強制視為 NEED_REVIEW")
    if status == "NEED_REVIEW" and not rep.needs_review:
        rep.add("REVIEW", "-", "STATUS_FLAGGED", "parse_status=NEED_REVIEW（解析端標記）")


# ───────────────────────────── 產出：Excel ─────────────────────────────

ITEM_COLUMNS = OrderedDict([
    ("item_seq", "項次"), ("erp_item_code", "ERP料號"), ("item_name", "品名"),
    ("specification", "規格"), ("material", "材質"), ("surface_treatment", "表面處理"),
    ("unit", "單位"), ("quantity", "數量"), ("unit_weight_kg", "單重(kg)"),
    ("total_weight_kg", "總重(kg)"), ("weight_basis", "重量依據"),
    ("supplier_category", "供應商分類"), ("rfq_notes", "詢價備註"),
    ("erp_required_date", "需求日期"), ("source_ref", "圖面出處"), ("erp_match_note", "料號比對說明"),
    ("confidence_flag", "信心旗標"),
])


def write_excel(data, rep: Report, path: Path):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    info, items = data["project_info"], data["bom_items"]
    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1F3864")
    head_font = Font(bold=True, color="FFFFFF")
    pend_fill = PatternFill("solid", fgColor="FFC7CE")
    warn_fill = PatternFill("solid", fgColor="FFEB9C")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    wrap = Alignment(wrap_text=True, vertical="top")

    def header(ws, row, titles):
        for c, t in enumerate(titles, 1):
            cell = ws.cell(row=row, column=c, value=t)
            cell.fill, cell.font, cell.border = head_fill, head_font, border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    def widths(ws, ws_widths):
        for i, w in enumerate(ws_widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    # Sheet 1：採購總表
    ws = wb.active
    ws.title = "採購總表"
    ws["A1"] = f"圖號：{info.get('drawing_no')}　圖名：{info.get('drawing_title')}"
    ws["A2"] = (f"領域：{info.get('engineering_domain')}　解析狀態：{'NEED_REVIEW' if rep.needs_review else 'PASS'}"
                f"　產出時間：{datetime.now():%Y-%m-%d %H:%M}")
    ws["A1"].font = Font(bold=True, size=13)
    blocked = rep.items_with("BLOCK")
    review = rep.items_with("REVIEW")
    hdr_row = 4
    header(ws, hdr_row, list(ITEM_COLUMNS.values()) + ["檢核"])
    for r, it in enumerate(items, hdr_row + 1):
        seq = str(it.get("item_seq"))
        for c, key in enumerate(ITEM_COLUMNS, 1):
            v = it.get(key, "")
            cell = ws.cell(row=r, column=c, value=v)
            cell.border, cell.alignment = border, wrap
            if v in (PENDING, "NEED_REVIEW"):
                cell.fill = pend_fill
            elif v == UNMAPPED:
                cell.fill = warn_fill
            if key in ("quantity", "unit_weight_kg", "total_weight_kg") and _num(v):
                cell.number_format = "#,##0.###"
        verdict = "阻擋" if seq in blocked else ("需確認" if seq in review else "OK")
        vc = ws.cell(row=r, column=len(ITEM_COLUMNS) + 1, value=verdict)
        vc.border = border
        vc.fill = pend_fill if verdict == "阻擋" else (warn_fill if verdict == "需確認" else PatternFill())
    last = hdr_row + len(items)
    tw_col = list(ITEM_COLUMNS).index("total_weight_kg") + 1
    ws.cell(row=last + 1, column=tw_col - 1, value="合計(kg)").font = Font(bold=True)
    tot = ws.cell(row=last + 1, column=tw_col,
                  value=f"=SUM({get_column_letter(tw_col)}{hdr_row + 1}:{get_column_letter(tw_col)}{last})")
    tot.font, tot.number_format = Font(bold=True), "#,##0.###"
    ws.freeze_panes = ws.cell(row=hdr_row + 1, column=3)
    ws.auto_filter.ref = f"A{hdr_row}:{get_column_letter(len(ITEM_COLUMNS) + 1)}{last}"
    widths(ws, [6, 12, 18, 28, 12, 16, 6, 9, 10, 11, 10, 14, 30, 12, 14, 24, 11, 8])

    # Sheet 2：依供應商彙總
    ws2 = wb.create_sheet("供應商彙總")
    header(ws2, 1, ["供應商分類", "品項數", "總重(kg)", "可詢價品項", "阻擋品項"])
    groups = defaultdict(list)
    for it in items:
        groups[it.get("supplier_category", "其他")].append(it)
    for r, cat in enumerate([c for c in SUPPLIER_CATEGORIES if c in groups], 2):
        g = groups[cat]
        wsum = sum(i["total_weight_kg"] for i in g if _num(i.get("total_weight_kg")))
        ok = [str(i["item_seq"]) for i in g if str(i["item_seq"]) not in blocked]
        bad = [str(i["item_seq"]) for i in g if str(i["item_seq"]) in blocked]
        for c, v in enumerate([cat, len(g), round(wsum, 3), ", ".join(ok), ", ".join(bad)], 1):
            ws2.cell(row=r, column=c, value=v).border = border
    widths(ws2, [16, 8, 12, 30, 30])

    # Sheet 3：待確認清單（給採購直接拿去問設計單位）
    ws3 = wb.create_sheet("待確認清單")
    header(ws3, 1, ["#", "層級", "項次", "代碼", "說明", "回覆（設計單位填）", "回覆日期"])
    order = {"BLOCK": 0, "REVIEW": 1, "WARN": 2}
    lv_name = {"BLOCK": "阻擋", "REVIEW": "需確認", "WARN": "提醒"}
    n = 0
    for q in info.get("clarification_needed", []) or []:
        n += 1
        for c, v in enumerate([n, "需確認", "-", "LLM_CLARIFICATION", q, "", ""], 1):
            ws3.cell(row=n + 1, column=c, value=v).alignment = wrap
    for iss in sorted(rep.issues, key=lambda i: (order[i.level], i.item_seq)):
        if iss.code == "CLARIFICATION":
            continue
        n += 1
        row = [n, lv_name[iss.level], iss.item_seq, iss.code, iss.message, "", ""]
        for c, v in enumerate(row, 1):
            cell = ws3.cell(row=n + 1, column=c, value=v)
            cell.alignment, cell.border = wrap, border
            if c == 2:
                cell.fill = pend_fill if iss.level == "BLOCK" else (warn_fill if iss.level == "REVIEW" else PatternFill())
    widths(ws3, [5, 8, 7, 22, 70, 30, 12])
    ws3.freeze_panes = "A2"

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ───────────────────────────── 產出：ERP CSV ─────────────────────────────

ERP_COLUMNS = [
    ("料號", lambda it: "" if it.get("erp_item_code") in (UNMAPPED, PENDING) else it.get("erp_item_code", "")),
    ("品名", lambda it: it.get("item_name", "")),
    ("規格", lambda it: " / ".join(x for x in [it.get("specification", ""), it.get("material", ""),
                                              it.get("surface_treatment", "")] if x)),
    ("單位", lambda it: it.get("unit", "")),
    ("數量", lambda it: it.get("quantity", "")),
    ("總重KG", lambda it: it.get("total_weight_kg", "") if _num(it.get("total_weight_kg")) else ""),
    ("需求日期", lambda it: str(it.get("erp_required_date", "")).replace("-", "/")),
    ("供應商類別代碼", lambda it: SUPPLIER_CODE.get(it.get("supplier_category"), "OTH")),
    ("來源圖號", None),
    ("來源項次", lambda it: it.get("item_seq", "")),
    ("備註", lambda it: it.get("rfq_notes", "")),
]


def _virtual(it, drawing_no):
    d = str(it.get("erp_required_date", ""))
    return {
        "drawing_no": drawing_no,
        "spec_full": " / ".join(x for x in [it.get("specification", ""), it.get("material", ""),
                                             it.get("surface_treatment", "")] if x),
        "supplier_code": SUPPLIER_CODE.get(it.get("supplier_category"), "OTH"),
        "date_slash": d.replace("-", "/"),
        "date_compact": d.replace("-", ""),
        "erp_code_or_blank": "" if it.get("erp_item_code") in (UNMAPPED, PENDING) else it.get("erp_item_code", ""),
    }


def load_erp_columns(path: Path):
    """templates/erp_columns.json：[{"header": "品號", "source": "erp_code_or_blank"}, {"header": "幣別", "const": "NTD"}]
    source 可用任何 bom_items 欄位，或虛擬欄位 drawing_no / spec_full / supplier_code / date_slash /
    date_compact / erp_code_or_blank。沒有設定檔時用內建欄位。"""
    if path and Path(path).exists():
        cols = json.loads(Path(path).read_text(encoding="utf-8"))
        for c in cols:
            if "header" not in c or ("source" not in c and "const" not in c):
                raise ValueError(f"erp_columns.json 欄位定義錯誤：{c}")
        return cols
    return None


def write_erp_csv(data, path: Path, encoding: str, exclude: set[str], columns=None):
    drawing_no = data["project_info"]["drawing_no"]
    rows = [it for it in data["bom_items"] if str(it.get("item_seq")) not in exclude]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding=encoding, errors="replace") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        if columns:
            w.writerow([c["header"] for c in columns])
            for it in rows:
                v = {**it, **_virtual(it, drawing_no)}
                w.writerow([c["const"] if "const" in c else v.get(c["source"], "") for c in columns])
        else:
            w.writerow([c for c, _ in ERP_COLUMNS])
            for it in rows:
                w.writerow([drawing_no if fn is None else fn(it) for _, fn in ERP_COLUMNS])
    return len(rows)


# ───────────────────────────── 產出：RFQ PDF ─────────────────────────────

def register_font(font_arg: str | None) -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    cands = []
    if font_arg:
        cands.append((font_arg, 0 if font_arg.lower().endswith(".ttc") else None))
    if os.environ.get("RFQ_FONT"):
        p = os.environ["RFQ_FONT"]
        cands.append((p, 0 if p.lower().endswith(".ttc") else None))
    cands += FONT_CANDIDATES
    for p, idx in cands:
        if not Path(p).exists():
            continue
        try:
            kw = {"subfontIndex": idx} if idx is not None else {}
            pdfmetrics.registerFont(TTFont("CJK", p, **kw))
            return "CJK"
        except Exception:
            continue
    raise RuntimeError("找不到可用的中文字型。請用 --font 指定 .ttf/.ttc（例：C:/Windows/Fonts/msjh.ttc）")


def write_rfq_pdfs(data, out_dir: Path, cfg: dict, font_arg, exclude: set[str], draft: bool,
                   open_items: set[str] = frozenset()):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = register_font(font_arg)
    st = ParagraphStyle("b", fontName=font, fontSize=9, leading=12, wordWrap="CJK")
    st_small = ParagraphStyle("s", parent=st, fontSize=8, leading=10)
    st_title = ParagraphStyle("t", parent=st, fontSize=16, leading=20, alignment=TA_CENTER)

    info = data["project_info"]
    today = date.today()
    groups = defaultdict(list)
    for it in data["bom_items"]:
        if str(it.get("item_seq")) in exclude:
            continue
        groups[it.get("supplier_category", "其他")].append(it)

    files = []
    safe_dwg = re.sub(r"[^\w\-]", "_", info["drawing_no"])
    for cat in [c for c in SUPPLIER_CATEGORIES if c in groups]:
        items = groups[cat]
        rfq_no = f"RFQ-{safe_dwg}-{SUPPLIER_CODE[cat]}-{today:%Y%m%d}"
        path = out_dir / f"{rfq_no}.pdf"
        doc = SimpleDocTemplate(str(path), pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                                topMargin=12 * mm, bottomMargin=14 * mm, title=rfq_no)
        P = lambda t, s=st: Paragraph(str(t).replace("&", "&amp;").replace("<", "&lt;"), s)
        story = [P(f"{cfg.get('company_name', '（公司名稱）')}　詢價單 Request for Quotation"
                   + ("（草稿 DRAFT・未完成確認）" if draft else ""), st_title), Spacer(1, 4 * mm)]
        due = cfg.get("quote_due_days", 7)
        meta = [
            [P("詢價單號"), P(rfq_no), P("詢價日期"), P(f"{today:%Y-%m-%d}")],
            [P("供應商類別"), P(cat), P("報價截止"), P(f"發單後 {due} 日內")],
            [P("圖號"), P(info["drawing_no"]), P("圖名"), P(info.get("drawing_title", ""))],
            [P("聯絡人"), P(cfg.get("contact", "")), P("電話 / Email"),
             P(f"{cfg.get('phone', '')}  {cfg.get('email', '')}")],
        ]
        t = Table(meta, colWidths=[28 * mm, 100 * mm, 28 * mm, 117 * mm])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                               ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#E8ECF4")),
                               ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#E8ECF4"))]))
        story += [t, Spacer(1, 5 * mm)]

        head = ["項次", "品名", "規格", "材質", "表面處理", "數量", "單位", "總重(kg)", "需求日期", "備註",
                "單價(未稅)", "交期(天)"]
        rows = [[P(h) for h in head]]
        for it in items:
            tw = it.get("total_weight_kg")
            rows.append([P(it.get("item_seq")), P(it.get("item_name")), P(it.get("specification")),
                         P(it.get("material")), P(it.get("surface_treatment")),
                         P(f"{it.get('quantity'):,}" if _num(it.get("quantity")) else it.get("quantity")),
                         P(it.get("unit")), P(f"{tw:,.2f}" if _num(tw) else "-"),
                         P(it.get("erp_required_date")),
                         P(("【規格待設計確認，報價僅供參考】" if str(it.get("item_seq")) in open_items else "")
                           + str(it.get("rfq_notes", "")), st_small), P(""), P("")])
        cw = [12, 30, 42, 20, 24, 16, 11, 18, 23, 41, 20, 16]
        t = Table(rows, colWidths=[w * mm for w in cw], repeatRows=1)
        style = [("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                 ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3864")),
                 ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                 ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("BACKGROUND", (10, 1), (11, -1), colors.HexColor("#FFF9E6"))]
        for r, it in enumerate(items, 1):
            for c, key in enumerate(["item_seq", "item_name", "specification", "material", "surface_treatment",
                                     "quantity", "unit"]):
                if it.get(key) == PENDING:
                    style.append(("BACKGROUND", (c, r), (c, r), colors.HexColor("#FFC7CE")))
        t.setStyle(TableStyle(style))
        story += [t, Spacer(1, 5 * mm)]

        terms = cfg.get("terms") or [
            "報價請註明：單價（未稅）、交期、付款條件、報價有效期限。",
            "依圖面及上列規格報價，如有疑義或替代方案請於報價時另行註明，不得逕行變更。",
            "交貨須附出貨單；鋼材及螺栓類須附材質證明書（Mill Sheet）。",
        ]
        if any(it.get("weight_basis") == "理論計算" for it in items):
            terms.append("表列重量為理論計算值，僅供參考，請依實際計重或貴司計價方式報價並註明。")
        story.append(P("報價須知：", st))
        for i, term in enumerate(terms, 1):
            story.append(P(f"{i}. {term}", st_small))
        story += [Spacer(1, 10 * mm),
                  P("供應商名稱：＿＿＿＿＿＿＿＿＿＿　報價人：＿＿＿＿＿＿　日期：＿＿＿＿＿＿　簽章：＿＿＿＿＿＿", st)]

        def footer(canvas, d):
            canvas.saveState()
            canvas.setFont(font, 8)
            canvas.drawRightString(landscape(A4)[0] - 12 * mm, 8 * mm, f"{rfq_no}　第 {d.page} 頁")
            canvas.restoreState()

        out_dir.mkdir(parents=True, exist_ok=True)
        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        files.append(str(path))
    return files


# ───────────────────────────── 主流程 ─────────────────────────────

def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 主控台預設 cp950，印中文 JSON 會炸
    ap = argparse.ArgumentParser(description="parsed_data.json → Excel / ERP CSV / RFQ PDF")
    ap.add_argument("-i", "--input", default=str(HERE / "03_Output" / "parsed_data.json"))
    ap.add_argument("-o", "--out-dir", default=str(HERE / "03_Output"))
    ap.add_argument("--erp-master", default=str(DEFAULT_MASTER), help="ERP 料號主檔 CSV（存在才檢核）")
    ap.add_argument("--erp-columns", default=str(DEFAULT_ERP_COLUMNS), help="ERP 匯入欄位對照 JSON")
    ap.add_argument("--schema", default=str(DEFAULT_SCHEMA))
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="公司抬頭/聯絡人/報價條款 JSON")
    ap.add_argument("--font", help="RFQ PDF 中文字型 .ttf/.ttc 路徑（亦可用環境變數 RFQ_FONT）")
    ap.add_argument("--erp-encoding", default="utf-8-sig",
                    help="ERP CSV 編碼：utf-8-sig（預設，Excel 可直接開）或 cp950（舊版鼎新/正航等）")
    ap.add_argument("--default-required-date", metavar="YYYY-MM-DD",
                    help="需求日期不在圖面上：由 n8n 依請購單傳入，只填補值為「待確認」的品項")
    ap.add_argument("--validate-only", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="有待確認項時仍產出檔案：RFQ 標示草稿並排除阻擋品項；ERP 只收完全無疑義品項")
    ap.add_argument("--strict-exit", action="store_true", help="NEED_REVIEW 時以 exit 2 結束")
    args = ap.parse_args(argv)

    summary = {"status": "ERROR", "input": args.input, "files": {}, "issues": [], "counts": {}}

    def finish(code):
        print(json.dumps(summary, ensure_ascii=False))
        return code

    rep = Report()
    try:
        data = load_json_lenient(Path(args.input))
    except FileNotFoundError:
        summary["issues"] = [{"level": "BLOCK", "code": "NO_INPUT", "message": f"找不到輸入檔 {args.input}"}]
        return finish(1)
    except (ValueError, json.JSONDecodeError) as e:
        summary["issues"] = [{"level": "BLOCK", "code": "BAD_JSON", "message": str(e)}]
        return finish(1)

    if args.default_required_date:
        try:
            datetime.strptime(args.default_required_date, "%Y-%m-%d")
        except ValueError:
            summary["issues"] = [{"level": "BLOCK", "code": "BAD_ARG",
                                  "message": f"--default-required-date 格式錯誤：{args.default_required_date}"}]
            return finish(1)
        for it in data.get("bom_items") or []:
            if isinstance(it, dict) and it.get("erp_required_date") == PENDING:
                it["erp_required_date"] = args.default_required_date
                rep.add("WARN", str(it.get("item_seq", "?")), "DATE_FROM_ARG",
                        f"需求日期由請購參數帶入 {args.default_required_date}（非圖面資訊）")

    schema_validate(data, Path(args.schema), rep)
    if any(i.code == "SCHEMA" and i.item_seq == "-" for i in rep.issues) or not isinstance(
            data.get("bom_items"), list):
        summary["issues"] = [i.as_dict() for i in rep.issues]
        return finish(1)  # 結構壞到無法安全產出
    business_validate(data, rep)
    try:
        master = load_master(Path(args.erp_master)) if args.erp_master else None
        erp_columns = load_erp_columns(Path(args.erp_columns)) if args.erp_columns else None
    except (ValueError, json.JSONDecodeError) as e:
        summary["issues"] = [i.as_dict() for i in rep.issues] + [
            {"level": "BLOCK", "code": "BAD_CONFIG", "message": str(e)}]
        return finish(1)
    if master is not None:
        master_validate(data, master, rep)

    blocked = rep.items_with("BLOCK")
    summary["status"] = "NEED_REVIEW" if rep.needs_review else "PASS"
    summary["issues"] = [i.as_dict() for i in rep.issues]
    summary["counts"] = {
        "items": len(data["bom_items"]),
        "blocked_items": sorted(blocked),
        "block": sum(i.level == "BLOCK" for i in rep.issues),
        "review": sum(i.level == "REVIEW" for i in rep.issues),
        "warn": sum(i.level == "WARN" for i in rep.issues),
    }
    review_code = 2 if args.strict_exit else 0
    if args.validate_only:
        return finish(0 if not rep.needs_review else review_code)

    out = Path(args.out_dir)
    stem = re.sub(r"[^\w\-]", "_", data["project_info"]["drawing_no"])
    cfg = {}
    if Path(args.config).exists():
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))

    try:
        # Excel 永遠產出：它同時是給採購人員看的「待確認清單」
        xlsx = out / f"{stem}_採購總表.xlsx"
        write_excel(data, rep, xlsx)
        summary["files"]["excel"] = str(xlsx)

        if rep.needs_review and not args.force:
            summary["files"]["note"] = "需人工確認：只產出 Excel（含待確認清單）。確認後重跑，或加 --force 產出草稿。"
            return finish(review_code)

        csv_path = out / f"{stem}_ERP匯入.csv"
        # ERP 是最難回滾的一端：BLOCK 與 REVIEW 品項一律不進 ERP；RFQ 只排除 BLOCK（草稿詢價可先問價）
        erp_exclude = rep.items_with("BLOCK", "REVIEW")
        n = write_erp_csv(data, csv_path, args.erp_encoding, exclude=erp_exclude, columns=erp_columns)
        summary["files"]["erp_csv"] = str(csv_path)
        summary["counts"]["erp_rows"] = n
        summary["counts"]["erp_excluded"] = sorted(erp_exclude)

        summary["files"]["rfq_pdf"] = write_rfq_pdfs(
            data, out, cfg, args.font, exclude=blocked, draft=rep.needs_review,
            open_items=rep.items_with("REVIEW"))
    except Exception as e:  # 產檔失敗也要回 JSON 給 n8n
        summary["status"] = "ERROR"
        summary["issues"].append({"level": "BLOCK", "code": "EXPORT_FAILED", "message": f"{type(e).__name__}: {e}"})
        return finish(1)

    return finish(0 if not rep.needs_review else review_code)


if __name__ == "__main__":
    sys.exit(main())
