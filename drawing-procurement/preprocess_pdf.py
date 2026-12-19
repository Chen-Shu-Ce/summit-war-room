#!/usr/bin/env python3
"""
preprocess_pdf.py — 工程圖 PDF → 給 Claude 判讀的影像與文字

為什麼不直接「整頁 300 DPI 轉 PNG」：
  Claude 的影像輸入在長邊超過約 1568 px 時會先縮小再判讀（見 Anthropic Vision 文件）。
  A1 圖紙 300 DPI ≈ 9933×7016 px，送進去會被縮到約 1/6，2.5 mm 字高的標註會糊掉。
  所以這裡改成：1 張全頁總覽（看配置）＋ N 張重疊切塊（每塊都在解析度上限內，看細節）。

輸出（全部寫在 --out 資料夾）：
  p{頁}_overview.png        全頁總覽
  p{頁}_r{列}c{欄}.png      切塊（相鄰塊重疊 overlap 比例，避免文字被切斷）
  p{頁}_text.txt            PDF 文字層（掃描檔會是空的）
  manifest.json             每張圖對應的頁碼、切塊位置（mm），供 source_ref 引用

用法：
  python preprocess_pdf.py "C:\\AutoProcurement\\01_Input\\A-102.pdf" --out "C:\\AutoProcurement\\02_Temp\\job1"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

MAX_EDGE = 1568          # Claude 影像長邊建議上限（px）
PT_PER_INCH = 72.0
MM_PER_PT = 25.4 / 72.0


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plan_grid(w_pt, h_pt, dpi, overlap):
    """算出在 dpi 下，每塊不超過 MAX_EDGE px 所需的列數/欄數。"""
    w_px, h_px = w_pt / PT_PER_INCH * dpi, h_pt / PT_PER_INCH * dpi
    usable = MAX_EDGE * (1 - overlap)
    cols = max(1, math.ceil((w_px - MAX_EDGE * overlap) / usable))
    rows = max(1, math.ceil((h_px - MAX_EDGE * overlap) / usable))
    return rows, cols


def render_page(page, out: Path, pno: int, dpi: int, overlap: float, images: list):
    import pymupdf

    rect = page.rect
    # 1) 總覽：整頁縮到長邊 MAX_EDGE
    zoom = MAX_EDGE / max(rect.width, rect.height)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    name = f"p{pno}_overview.png"
    pix.save(out / name)
    images.append({"file": name, "page": pno, "kind": "overview",
                   "effective_dpi": round(zoom * PT_PER_INCH)})

    # 2) 切塊
    rows, cols = plan_grid(rect.width, rect.height, dpi, overlap)
    if rows * cols == 1:
        return 1
    tile_w, tile_h = rect.width / (cols - (cols - 1) * overlap), rect.height / (rows - (rows - 1) * overlap)
    step_x, step_y = tile_w * (1 - overlap), tile_h * (1 - overlap)
    z = dpi / PT_PER_INCH
    for r in range(rows):
        for c in range(cols):
            clip = pymupdf.Rect(rect.x0 + c * step_x, rect.y0 + r * step_y,
                                min(rect.x1, rect.x0 + c * step_x + tile_w),
                                min(rect.y1, rect.y0 + r * step_y + tile_h))
            # 保險：若浮點誤差讓尺寸略超上限，按比例縮
            zz = min(z, MAX_EDGE / max(clip.width, clip.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zz, zz), clip=clip)
            name = f"p{pno}_r{r + 1}c{c + 1}.png"
            pix.save(out / name)
            images.append({
                "file": name, "page": pno, "kind": "tile", "row": r + 1, "col": c + 1,
                "grid": f"{rows}x{cols}", "effective_dpi": round(zz * PT_PER_INCH),
                "bbox_mm": [round(v * MM_PER_PT, 1) for v in (clip.x0, clip.y0, clip.x1, clip.y1)],
            })
    return rows * cols


class PreprocessError(Exception):
    pass


def process(src: Path, out: Path, dpi=150, overlap=0.12, max_pages=30, source_type="pdf") -> dict:
    """渲染一份 PDF 到 out，寫出 manifest.json 並回傳 manifest。失敗丟 PreprocessError。"""
    try:
        import pymupdf  # PyMuPDF ≥ 1.24；舊版的 `import fitz` 已被標為 deprecated
    except ImportError:
        raise PreprocessError("未安裝 PyMuPDF：pip install pymupdf")
    out.mkdir(parents=True, exist_ok=True)
    try:
        doc = pymupdf.open(src)
    except Exception as e:
        raise PreprocessError(f"無法開啟 PDF：{e}")
    if doc.needs_pass:
        raise PreprocessError("PDF 有密碼保護")
    if doc.page_count > max_pages:
        raise PreprocessError(f"共 {doc.page_count} 頁，超過上限 {max_pages}；請拆檔或調高 --max-pages")

    images, pages = [], []
    for i, page in enumerate(doc, 1):
        text = page.get_text("text")
        (out / f"p{i}_text.txt").write_text(text, encoding="utf-8")
        n_tiles = render_page(page, out, i, dpi, overlap, images)
        pages.append({
            "page": i,
            "size_mm": [round(page.rect.width * MM_PER_PT), round(page.rect.height * MM_PER_PT)],
            "text_layer_chars": len(text.strip()),
            "text_file": f"p{i}_text.txt",
            "tiles": n_tiles,
        })

    manifest = {
        "source_file": src.name,
        "source_sha256": sha256(src),
        "source_type": source_type,
        "page_count": doc.page_count,
        "has_text_layer": any(p["text_layer_chars"] > 20 for p in pages),
        "pages": pages,
        "images": images,
        "reading_order": "先看每頁 overview 掌握配置與標題欄，再逐張看 tile 讀細節；source_ref 用 image 檔名（例 p1_r2c3）",
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description="PDF 工程圖 → 總覽圖 + 切塊圖 + 文字層")
    ap.add_argument("pdf")
    ap.add_argument("--out", required=True, help="輸出資料夾（每個工作一個資料夾）")
    ap.add_argument("--dpi", type=int, default=150,
                    help="切塊的有效解析度。150 DPI 時 2.5mm 字高約 15px，足夠判讀；調高會增加切塊數與費用")
    ap.add_argument("--overlap", type=float, default=0.12, help="相鄰切塊重疊比例")
    ap.add_argument("--max-pages", type=int, default=30, help="超過此頁數就中止，避免一份圖集燒掉大量費用")
    args = ap.parse_args(argv)
    try:
        m = process(Path(args.pdf), Path(args.out), args.dpi, args.overlap, args.max_pages)
    except PreprocessError as e:
        print(json.dumps({"status": "ERROR", "message": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps({"status": "OK", "out": args.out, "pages": m["page_count"], "images": len(m["images"]),
                      "has_text_layer": m["has_text_layer"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
