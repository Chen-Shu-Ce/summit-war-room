#!/usr/bin/env python3
"""
preprocess_dwg.py — DWG/DXF → 可重現的數量表（CSV）＋ 給 Claude 看的圖面影像

核心觀念：DWG 的圖塊數量是「資料」，不是「影像」。用程式從圖檔資料庫直接數，
結果可重現、可稽核；Claude 只負責讀規格、備註、圖例對照，不負責數符號。

需求：
  pip install ezdxf pymupdf
  讀 .dwg 需另裝免費的 ODA File Converter（https://www.opendesign.com/guestfiles/oda_file_converter），
  ezdxf 會自動找預設安裝路徑；裝在別處請用 --oda 指定 ODAFileConverter.exe。
  .dxf 檔不需要 ODA。

輸出（--out 資料夾）：
  cad_blocks.csv       圖塊數量（已展開巢狀圖塊與 MINSERT 陣列；動態圖塊還原原始名稱）
  cad_attributes.csv   圖塊屬性（ATTRIB 標籤/值，常見於設備編號、規格欄）
  cad_texts.csv        所有 TEXT / MTEXT（含圖層、座標）
  cad_layers.csv       圖層清單與實體數
  render.pdf + p*_overview.png / p*_r*c*.png   圖面渲染（交給 preprocess_pdf 切塊）
  manifest.json
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import preprocess_pdf


def load_doc(src: Path, oda_path: str | None):
    import ezdxf
    from ezdxf.addons import odafc

    if src.suffix.lower() == ".dxf":
        return ezdxf.readfile(src)
    if oda_path:
        ezdxf.options.set("odafc-addon", "win_exec_path", oda_path)
        ezdxf.options.set("odafc-addon", "unix_exec_path", oda_path)
    if not odafc.is_installed():
        raise preprocess_pdf.PreprocessError(
            "讀取 DWG 需要 ODA File Converter，未偵測到安裝。請安裝或用 --oda 指定 ODAFileConverter.exe 路徑")
    return odafc.readfile(str(src))


def true_block_name(doc, name: str) -> str:
    """動態圖塊的實例會變成匿名圖塊 *U123；從 XDATA AcDbBlockRepBTag 找回原始名稱。"""
    if not name.startswith("*U"):
        return name
    try:
        br = doc.block_records.get(name)
        if br is not None and br.has_xdata("AcDbBlockRepBTag"):
            for code, value in br.get_xdata("AcDbBlockRepBTag"):
                if code == 1005:
                    orig = doc.entitydb.get(value)
                    if orig is not None:
                        return orig.dxf.name
    except Exception:
        pass
    return name  # 還原失敗就保留匿名名稱，CSV 會標註


def count_blocks(doc, layout, multiplier=1, counter=None, layer_of=None, depth=0):
    """遞迴計數：巢狀圖塊乘上外層數量；MINSERT 乘上列×欄。"""
    counter = counter if counter is not None else Counter()
    if depth > 16:
        return counter
    for e in layout.query("INSERT"):
        n = multiplier
        if e.dxf.get("row_count", 1) > 1 or e.dxf.get("column_count", 1) > 1:
            n *= e.dxf.get("row_count", 1) * e.dxf.get("column_count", 1)
        name = true_block_name(doc, e.dxf.name)
        layer = layer_of or e.dxf.layer  # 巢狀圖塊歸到最外層插入的圖層
        counter[(name, layer)] += n
        blk = doc.blocks.get(e.dxf.name)
        if blk is not None:
            count_blocks(doc, blk, n, counter, layer, depth + 1)
    return counter


def write_csv(path: Path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def extract(doc, out: Path) -> dict:
    msp = doc.modelspace()
    layouts = [msp] + [lay for lay in doc.layouts if lay.name != "Model"]

    # 1) 圖塊數量（模型空間 + 各配置空間，分開列）
    rows = []
    for lay in layouts:
        for (name, layer), n in sorted(count_blocks(doc, lay).items()):
            if name.startswith("*") and not name.startswith("*U"):
                continue  # *Model_Space / *Paper_Space 等系統圖塊
            blk = doc.blocks.get(name)
            container = "Y" if blk is not None and any(True for _ in blk.query("INSERT")) else ""
            rows.append([lay.name, name, layer, n, container,
                         "匿名圖塊未還原" if name.startswith("*U") else ""])
    # contains_blocks=Y 的是「容器圖塊」：其內含的圖塊已展開計入，容器本身通常不是採購品項，避免重複計算
    write_csv(out / "cad_blocks.csv", ["layout", "block_name", "layer", "count", "contains_blocks", "note"], rows)

    # 2) 屬性
    arows = []
    for lay in layouts:
        for e in lay.query("INSERT"):
            for a in e.attribs:
                arows.append([lay.name, true_block_name(doc, e.dxf.name), e.dxf.handle, a.dxf.tag,
                              a.dxf.text, e.dxf.layer])
    write_csv(out / "cad_attributes.csv", ["layout", "block_name", "insert_handle", "tag", "value", "layer"], arows)

    # 3) 文字
    trows = []
    for lay in layouts:
        for e in lay.query("TEXT MTEXT"):
            txt = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
            ins = e.dxf.get("insert", (0, 0, 0))
            trows.append([lay.name, e.dxftype(), e.dxf.layer, txt.replace("\n", " / "),
                          round(ins[0], 1), round(ins[1], 1)])
    write_csv(out / "cad_texts.csv", ["layout", "type", "layer", "text", "x", "y"], trows)

    # 4) 圖層
    per_layer = defaultdict(int)
    for e in msp:
        per_layer[e.dxf.layer] += 1
    lrows = [[l.dxf.name, per_layer.get(l.dxf.name, 0), "off" if not l.is_on() else "on",
              "frozen" if l.is_frozen() else ""] for l in doc.layers]
    write_csv(out / "cad_layers.csv", ["layer", "modelspace_entities", "state", "frozen"], lrows)

    return {"blocks_rows": len(rows), "attributes_rows": len(arows), "text_rows": len(trows),
            "layers": len(lrows), "insunits": doc.header.get("$INSUNITS", 0)}


def render(doc, out: Path, paper_mm=(841, 594)) -> Path | None:
    """每個有內容的配置（含模型空間）渲染成一頁 A1 PDF。"""
    try:
        import pymupdf
        from ezdxf.addons.drawing import Frontend, RenderContext, layout as dl
        from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    except ImportError:
        return None
    merged = pymupdf.open()
    for lay in [doc.modelspace()] + [l for l in doc.layouts if l.name != "Model"]:
        if len(lay) == 0:
            continue
        backend = PyMuPdfBackend()
        Frontend(RenderContext(doc), backend).draw_layout(lay, finalize=True)
        pdf_bytes = backend.get_pdf_bytes(dl.Page(*paper_mm, dl.Units.mm, margins=dl.Margins.all(10)))
        merged.insert_pdf(pymupdf.open("pdf", pdf_bytes))
    if merged.page_count == 0:
        return None
    path = out / "render.pdf"
    merged.save(path)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description="DWG/DXF → CAD 數量表 CSV + 渲染圖")
    ap.add_argument("cad")
    ap.add_argument("--out", required=True)
    ap.add_argument("--oda", help="ODAFileConverter 執行檔路徑")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--dpi", type=int, default=150)
    args = ap.parse_args(argv)

    src, out = Path(args.cad), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        doc = load_doc(src, args.oda)
        stats = extract(doc, out)
        manifest = {"images": [], "pages": []}
        pdf = None if args.no_render else render(doc, out)
        if pdf:
            manifest = preprocess_pdf.process(pdf, out, dpi=args.dpi, source_type="dwg-render")
        manifest.update({
            "source_file": src.name,
            "source_sha256": preprocess_pdf.sha256(src),
            "source_type": src.suffix.lower().lstrip("."),
            "cad_files": ["cad_blocks.csv", "cad_attributes.csv", "cad_texts.csv", "cad_layers.csv"],
            "cad_stats": stats,
            "reading_order": "數量以 cad_blocks.csv 為準（程式計數）；影像只用來理解配置、圖例與備註，"
                             "不要用影像重新數圖塊。source_ref 用 cad_blocks.csv:圖塊名 或影像檔名。",
        })
        (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    except preprocess_pdf.PreprocessError as e:
        print(json.dumps({"status": "ERROR", "message": str(e)}, ensure_ascii=False))
        return 1
    except Exception as e:
        print(json.dumps({"status": "ERROR", "message": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1
    print(json.dumps({"status": "OK", "out": str(out), **stats, "images": len(manifest.get("images", []))},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
