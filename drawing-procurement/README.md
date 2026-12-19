# drawing-procurement：圖面 → 採購文件自動化

把這個資料夾整個複製成 `C:\AutoProcurement\`（Mac/Linux：`~/AutoProcurement/`）即可使用。

```
C:\AutoProcurement\
├─ CLAUDE.md                    Claude 解析規範（cwd 在此資料夾時自動載入）
├─ erp_master_items.csv         ERP 料號主檔（自行放入；格式見 erp_master_items.sample.csv）
├─ run_job.py                   ★ 單一入口：n8n 只呼叫這支
├─ preprocess_pdf.py            PDF → 總覽圖 + 切塊圖 + 文字層
├─ preprocess_dwg.py            DWG/DXF → 圖塊數量 CSV（程式計數）+ 渲染圖
├─ export_docs.py               檢核 + 產出 Excel / ERP CSV / RFQ PDF
├─ schema\parsed_data.schema.json
├─ templates\company.json       RFQ 抬頭、聯絡人、報價條款
├─ templates\erp_columns.json   ERP 匯入欄位對照（複製 erp_columns.example.json 修改）
├─ 01_Input\    監控資料夾：採購人員把 DWG / PDF 丟這裡
├─ 02_Temp\     前處理暫存（每件一個子資料夾，成功後自動清空）
├─ 03_Output\   每件一個子資料夾：parsed_data.json、Excel、ERP CSV、RFQ PDF
└─ 04_Archive\  原始圖檔歸檔（YYYYMM\ 成功；_failed\ 失敗）＋ processed.jsonl 處理紀錄
```

## 安裝

```bash
pip install pymupdf ezdxf openpyxl reportlab jsonschema
```

- 讀 `.dwg` 需要另外安裝免費的 [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter)。`.dxf` 不需要。
- RFQ PDF 用的中文字型會自動尋找；Windows 會找到微軟正黑體。

## 部署前自我檢查（請在跑 n8n 的那台電腦上執行）

```bash
python C:\AutoProcurement\selftest.py
```

```bash
python C:\AutoProcurement\selftest.py --with-claude
```

- 第一個指令檢查環境（套件、中文字型、claude 指令、ODA、資料夾權限），並在「含空格與中文」的暫存路徑跑完整流程，不呼叫 Claude、不花錢。
- 第二個指令再加跑一次真實 Claude 解析（約 US$0.5），用來確認登入狀態。
- 請用 **n8n 的執行帳號**跑一次：n8n 以服務方式執行時，帳號和您平常登入的帳號不同，這是最常出事的地方。
- 結果會寫在 `selftest_report.json`。

> ⚠️ 此 repo 是公開的。真實圖面、`erp_master_items.csv`、填了真實資料的 `templates/company.json` 都不要 commit。前兩者已列在 `.gitignore`；company.json 請只在部署機上修改。

## n8n：只要 4 個節點

```
[1 Local File Trigger] → [2 Execute Command: run_job.py] → [3 IF status] → [4A/4B/4C 通知]
```

**1. Local File Trigger**
- Trigger On 設為 `Changes Involving a Specific Folder`，路徑 `C:\AutoProcurement\01_Input`，Watch for 設為 `File Added`。
- 如果 01_Input 在 NAS 或網路磁碟上，請打開 Options 裡的 `Use Polling`。網路磁碟的檔案事件不可靠，沒開 polling 會漏觸發。

**2. Execute Command**

```bash
python "C:\AutoProcurement\run_job.py" "{{ $json.path }}" --required-date 2027-01-15 --exit-zero
```

- 不需要 Wait 節點。run_job 會等檔案大小穩定才開始，網路磁碟複製大檔時 3 秒不一定夠。
- 不需要 Switch 節點。run_job 會依副檔名自動分流。
- 不需要在 n8n 設 Concurrency。run_job 有排隊鎖，同時丟 50 個檔也只會一件一件處理，不會互相覆蓋 02_Temp。
- `--exit-zero`：失敗時也照常結束，讓 IF 節點走 ERROR 分支發通知，而不是讓節點直接報錯中斷。

**3. IF / Switch**：判斷 `{{ JSON.parse($json.stdout).status }}`

| status | 意義 | 建議動作 |
|---|---|---|
| `PASS` | 全部通過，Excel、ERP CSV、RFQ 都已產出 | 通知採購：ERP 匯入檔與詢價單已就緒 |
| `NEED_REVIEW` | 有待確認項目，只產出 Excel（含「待確認清單」分頁） | 通知採購人工覆核，附上 Excel |
| `DUPLICATE` | 同內容的檔案已處理過，已略過（省 API 費用） | 可不通知 |
| `ERROR` | 前處理、Claude 或產檔失敗；原始檔移到 `04_Archive\_failed` | 通知管理者 |

**4. 通知內文**直接用 `{{ JSON.parse($json.stdout).notify_text }}`，已經排好格式，包含圖號、問題清單、檔案位置和本次 Claude 費用。

## 部署注意事項

1. **n8n 2.0 以後**，Execute Command 和 Local File Trigger 節點預設是停用的。要用環境變數 `NODES_EXCLUDE` 重新啟用，細節請以您所用版本的 n8n 文件為準。
2. **用 Windows 服務方式執行 n8n 時**，服務帳號通常和您登入的帳號不同，讀不到您用 `claude` 登入的憑證。無人值守的環境建議改設 `ANTHROPIC_API_KEY` 環境變數，費用另計。
3. **Docker 版 n8n** 的容器裡沒有 `claude` 和 `python`，需要自己做 image，或改用本機安裝的 n8n。
4. **費用參考**：實測一張 A3 鋼構圖（1 張總覽 + 切塊、3 個品項）約 70 秒、US$0.5。A1 圖紙會切成 12 塊，費用和時間大約按比例增加。`preprocess_pdf.py --max-pages` 預設 30 頁，超過會拒收。

## 單獨使用各腳本

```bash
python preprocess_pdf.py 01_Input\A-102.pdf --out 02_Temp\test
```

```bash
python preprocess_dwg.py 01_Input\E-201.dwg --out 02_Temp\test --oda "C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe"
```

```bash
python export_docs.py -i 03_Output\<工作編號>\parsed_data.json -o 03_Output\<工作編號> --validate-only
```

```bash
python run_job.py 01_Input\A-102.pdf --fixture examples\parsed_data.sample.json
```

最後一個指令用 `--fixture` 跳過 Claude、直接套用一份現成的 JSON，用來測試整條流程，不花 API 費用。

## export_docs.py 的檢核層級

| 層級 | 例子 | 影響 |
|---|---|---|
| BLOCK | 規格/材質/數量待確認、JSON 格式錯誤、總重 ≠ 數量×單重、料號不在 ERP 主檔、項次重複 | 不進 RFQ、不進 ERP |
| REVIEW | 疑問清單、解析端標記 NEED_REVIEW、F10T 熱浸鍍鋅、鋼構件重量未知 | 狀態為 NEED_REVIEW；不進 ERP |
| WARN | 料號未對應、理論重量、非鋼構件重量未知、同心度標註、需求日期由參數帶入 | 只提醒 |

## ERP 匯入欄位

把 `templates/erp_columns.example.json` 複製成 `templates/erp_columns.json`，依您 ERP 的實際欄位修改，不必改程式。每個欄位可以是：

- `"source": "<欄位>"`：任何 bom_items 欄位，或以下虛擬欄位：
  - `drawing_no`：圖號
  - `spec_full`：規格 / 材質 / 表面處理合併
  - `supplier_code`：供應商分類代碼
  - `date_slash`：日期 2027/01/15
  - `date_compact`：日期 20270115
  - `erp_code_or_blank`：料號，待對應時留空
- `"const": "NTD"`：固定值
