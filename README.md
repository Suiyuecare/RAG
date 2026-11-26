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

## 新增或修改知識（推上 GitHub 就自動更新 ERP 圖書館）

知識檔在 `knowledge/`：第一行 `# 標題`，之後每一節 `## 問題？` 接答案。不能有手機號碼、身分證字號、個案資料。

要讓同仁下載正式文件（例如核備的工作規則 PDF），把檔案放進 `knowledge/原檔/`，在知識檔標題下加一行 `原檔：原檔/<檔名>.pdf`（也收 docx、xlsx、pptx）。圖書館的段落仍來自知識檔的文字，「下載原檔」給的是那份正式文件。

**在 GitHub 網頁改（協作同仁用這個）**：打開 `knowledge/` 裡的檔案按鉛筆改，或 **Add file → Create new file** 新增，按 **Commit changes** 存到 `main`。GitHub Action「發布知識到 ERP 圖書館」會自動把全部知識檔送到 ERP 島嶼的圖書館，原檔也存到 Supabase（圖書館可「下載原檔」），約 1 分鐘生效；在 repo 的 **Actions** 分頁看得到結果。資料夾裡刪掉的檔案，圖書館會自動下架。

**在這台 Mac 改**：改完執行 `./publish.sh`，會更新圖書館與 Supabase 原檔、推到 GitHub，並重建本機索引（只重建有變更的檔）。

發布用的金鑰 `LIBRARY_PUBLISH_SECRET`（Mac 在 `.env`、GitHub 在 repo secret）只能發布圖書館的知識檔，不能讀寫 ERP 其他資料。GitHub Action 不會更新本機的 RAG 索引；同仁在網頁改過之後，回到 Mac 執行 `git pull && ./publish.sh` 即可。ERP 各模組的技術文件不放進圖書館，只在本機索引。

## 索引與原始文件備份（Supabase）

```bash
./backup.sh
```

把本機索引（`rag_storage/`，壓縮後約 400 MB，切成 45 MB 一份）和建索引用的原始文件（`sources.zip`）備份到 Supabase Storage 的 `island-rag-archive/latest/`。這個儲存桶是私有的、沒有開給員工，管理者在 Supabase 後台的 Storage → `island-rag-archive` 下載。大量重建索引後再跑一次即可。

### 從 Supabase 還原索引

```bash
mkdir -p /tmp/rag-restore && cd /tmp/rag-restore
for f in PARTS SHA256SUMS; do supabase --experimental storage cp ss:///island-rag-archive/latest/$f . --linked; done
for p in $(cat PARTS); do supabase --experimental storage cp ss:///island-rag-archive/latest/$p . --linked; done
cat $(cat PARTS) > rag_storage.tgz && shasum -a 256 -c SHA256SUMS --ignore-missing
tar -xzf rag_storage.tgz -C "<RAG 資料夾>"
```

## 更新

文件改了再跑一次 `ingest.py`：有變更的檔案會先從圖譜刪除舊版再重建。換 embedding 模型要刪掉 `rag_storage/` 重建。

## 檔案

| 檔案 | 用途 |
| --- | --- |
| `claude_rag.py` | Claude 與 bge-m3 的接線、用量統計，`build_rag()` |
| `ingest.py` | 收集文件並建立索引 |
| `query.py` | 問答 |
| `publish.sh` | 在 Mac 改知識後執行：圖書館、Supabase 原檔、GitHub、本機索引一次更新 |
| `.github/workflows/publish-library.yml` | 推到 `main` 時自動發布知識檔到 ERP 圖書館 |
| `backup.sh` | 把索引與原始文件備份到 Supabase `island-rag-archive` |
| `load_library.py` | 把 `knowledge/` 簽章送到 ERP 的 `library-publish`（`publish.sh` 與 GitHub Action 都用它） |
| `knowledge/` | 公司知識問答（訪談確認、雲端硬碟與系統資料整理），一節一問 |
| `計畫書/` | 政府標案計畫書（服務建議書）的撰寫說明與範本，見 [`計畫書/README.md`](計畫書/README.md) |
| `requirements.txt` | Python 套件 |
| `rag_storage/` | 索引（圖譜、向量、`ingested.json` 已索引清單）；不進 git，本機重建 |
| `output/` | 解析器的中間輸出與匯入 SQL；不進 git |

`.env`（金鑰）、`.venv/`、`rag_storage/`、`output/`、記錄檔都在 `.gitignore`，不會推上 GitHub。
