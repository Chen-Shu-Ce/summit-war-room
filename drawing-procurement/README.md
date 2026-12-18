# drawing-procurement：圖面 → 採購文件自動化

```
Temp/ (PNG + 文字層 + CAD CSV)
   │  claude -p（依 CLAUDE.md 解析）
   ▼
Output/parsed_data.json
   │  python export_docs.py（Schema 驗證 + 業務規則檢核 → 產檔）
   ▼
Excel 採購總表（永遠產出，含「待確認清單」）
ERP 匯入 CSV（只有 PASS 或 --force 才產出；需確認品項一律排除）
RFQ PDF ×N（依供應商分類；--force 時標示草稿）
```

## 檔案

| 檔案 | 用途 |
|---|---|
| `CLAUDE.md` | 給 Claude Code 的解析規範（headless 執行時自動載入） |
| `schema/parsed_data.schema.json` | JSON 結構契約（LLM 輸出與 Python 檢核共用） |
| `export_docs.py` | 檢核 + 產出 Excel / ERP CSV / RFQ PDF |
| `templates/company.json` | RFQ 抬頭、聯絡人、報價條款 |
| `examples/parsed_data.sample.json` | 範例（刻意含錯誤，用來示範檢核） |

## 安裝

```bash
pip install openpyxl reportlab jsonschema
```

RFQ PDF 需要中文字型。Windows 會自動找 `C:/Windows/Fonts/msjh.ttc`（微軟正黑體）；NAS / Docker 版 n8n 請安裝 Noto CJK，或用 `--font` 或環境變數 `RFQ_FONT` 指定字型路徑。

## n8n 節點設定（修正版流程）

**節點 4：呼叫 Claude Code**（工作目錄設為本資料夾）

```bash
claude -p "請讀取 ./Temp/ 內的圖面與資料，依照 CLAUDE.md 規範解析並輸出 JSON 至 ./Output/parsed_data.json" --allowedTools "Read,Write" --output-format json --max-turns 30
```

- 拿掉 `Bash`：解析不需要執行指令，給了只會擴大誤操作面。
- `--output-format json` 的 stdout 是 Claude Code 的執行摘要（含 `is_error`、費用），**不是**採購 JSON；採購資料以 `./Output/parsed_data.json` 為準。

**節點 5：執行檢核與產檔**（取代原本對 JSON 字串搜尋「待確認」的 IF 判斷）

```bash
python export_docs.py -i ./Output/parsed_data.json -o ./Output --default-required-date {{$json.required_date}}
```

stdout 只有一行 JSON：

```json
{"status": "PASS | NEED_REVIEW | ERROR", "files": {...}, "issues": [...], "counts": {...}}
```

**節點 6：IF**：判斷 `{{ JSON.parse($json.stdout).status }}`
- `PASS`：Excel、ERP CSV、RFQ 都已產出，進入下一步發送。
- `NEED_REVIEW`：只產出 Excel，把 `files.excel` 夾帶在通知裡寄給採購；「待確認清單」分頁可以直接轉給設計單位回覆。
- `ERROR`：通知管理者（JSON 壞掉、找不到檔案、字型缺失等）。

退出碼：PASS 與 NEED_REVIEW 都回傳 0（避免 n8n 把「需確認」當成節點錯誤）；輸入或產檔錯誤回傳 1。加上 `--strict-exit` 時，NEED_REVIEW 會回傳 2。

## 檢核層級

| 層級 | 意義 | 影響 |
|---|---|---|
| BLOCK | 關鍵欄位待確認、Schema 錯誤、重量算不對、項次重複 | 不進 RFQ、不進 ERP |
| REVIEW | 疑問清單、旗標不一致、領域規則（例：F10T 熱浸鍍鋅） | 狀態為 NEED_REVIEW；不進 ERP |
| WARN | ERP 料號未對應、理論重量、同心度標註、日期由參數帶入 | 只提醒 |

## 其他參數

```bash
python export_docs.py --validate-only
```

```bash
python export_docs.py --force
```

```bash
python export_docs.py --erp-encoding cp950
```

- `--validate-only`：只做檢核，不產檔。
- `--force`：人工確認後仍要先發草稿詢價時使用。
- `--erp-encoding cp950`：給只吃 Big5 的舊版 ERP 使用。
