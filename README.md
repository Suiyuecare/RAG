# 歲悅 ERP 文件 RAG

用 [RAG-Anything](https://github.com/HKUDS/RAG-Anything)（LightRAG 知識圖譜 + 向量檢索）把 ERP 各模組的文件建成可問答的索引。

- **LLM / 看圖**：Claude（預設 `claude-opus-5-5`），用於建圖時抽取實體關係、描述 PDF/Office 裡的圖片、回答問題
- **Embedding**：本機 `BAAI/bge-m3`（多語、繁中可用，不送外部）
- **文件解析**：Docling（PDF、Word、PowerPoint、Excel，不需 LibreOffice）；Markdown 直接讀

## 索引範圍

`ingest.py` 會收錄：根目錄的 `*.md`、`RAG/knowledge/` 的公司訪談問答、每個模組根目錄的 `*.md`（README、PRODUCT、DESIGN…）、每個模組 `docs/` 底下的 Markdown/PDF/Office 檔。內容完全相同的檔案只收一份。

## 第一次使用

0. 建環境（Python 3.12）：`python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt`
1. 在 `RAG/.env` 填入 `ANTHROPIC_API_KEY`（其他設定見 `.env.example` 的註解）
2. 先看會收錄哪些檔案（不呼叫 Claude）：

   ```bash
   .venv/bin/python ingest.py --dry-run
   ```

3. 小量試跑，確認品質與花費：

   ```bash
   .venv/bin/python ingest.py --module Homecare --limit 5
   ```

4. 全部建立索引（已索引且未變更的檔案會跳過，可隨時中斷再續跑）：

   ```bash
   .venv/bin/python ingest.py
   ```

每次跑完會印出 Claude 用量與預估費用。建圖成本主要在抽取：每約 1,200 token 的文字段落要呼叫一次（含一次補抽）。若想降低成本，可在 `.env` 設 `EXTRACT_MODEL=claude-haiku-5-5`，問答仍用 `LLM_MODEL`。

## 問答

```bash
.venv/bin/python query.py "居家服務的排班規則是什麼？"
.venv/bin/python query.py            # 互動模式，空白行離開
```

`--mode`：`mix`（預設，圖譜 + 向量）、`hybrid`、`local`、`global`、`naive`（只用向量）。

## 放進 ERP 島嶼的圖書館（給員工問）

`knowledge/*.md` 也是島嶼圖書館的書（全員可看，館員用 Claude Sonnet 回答並附出處）。改了或新增知識檔後：

```bash
python3 load_library.py        # 產生 output/library_load.sql
```

再由有資料庫權限的人執行那份 SQL（Supabase SQL 編輯器，或 `supabase db query --linked -f output/library_load.sql`）。同一個檔名會更新原本那份，資料夾裡刪掉的檔案會下架。檔案裡不能有手機號碼（腳本會擋）。ERP 各模組的技術文件不放進圖書館，只在這裡的本機索引。

## 更新

文件改了再跑一次 `ingest.py`：有變更的檔案會先從圖譜刪除舊版再重建。換 embedding 模型要刪掉 `rag_storage/` 重建。

## 檔案

| 檔案 | 用途 |
| --- | --- |
| `claude_rag.py` | Claude 與 bge-m3 的接線、用量統計，`build_rag()` |
| `ingest.py` | 收集文件並建立索引 |
| `query.py` | 問答 |
| `load_library.py` | 把 `knowledge/` 轉成島嶼圖書館的匯入 SQL |
| `knowledge/` | 公司知識問答（訪談確認、雲端硬碟與系統資料整理），一節一問 |
| `計畫書/` | 政府標案計畫書（服務建議書）的撰寫說明與範本，見 [`計畫書/README.md`](計畫書/README.md) |
| `requirements.txt` | Python 套件 |
| `rag_storage/` | 索引（圖譜、向量、`ingested.json` 已索引清單）；不進 git，本機重建 |
| `output/` | 解析器的中間輸出與匯入 SQL；不進 git |

`.env`（金鑰）、`.venv/`、`rag_storage/`、`output/`、記錄檔都在 `.gitignore`，不會推上 GitHub。
