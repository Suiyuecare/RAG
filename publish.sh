#!/bin/bash
# 新增或修改 knowledge/*.md 之後在這台電腦跑一次（約 1–3 分鐘）：
#   1. ERP 圖書館與 Supabase 原檔：load_library.py --send（簽章送到 Edge Function library-publish）
#   2. GitHub：有變更就 commit 並推到 Suiyuecare/RAG（推上去後 GitHub Action 會再發布一次，結果一樣）
#   3. 本機索引：只重建有變更的檔案（Haiku 抽取）
# 金鑰 LIBRARY_PUBLISH_SECRET 在 .env（不進 git）。只在 GitHub 網頁改檔的人不用跑這支，推上去就會自動發布。
set -euo pipefail
cd "$(dirname "$0")"

python3 load_library.py --send
echo "1/3 ERP 圖書館與 Supabase 原檔已更新"

git add knowledge
if git diff --cached --quiet; then
  echo "2/3 GitHub：知識檔沒有變更"
else
  git commit -q -m "知識庫：$(date +%F) 更新" && git push -q && echo "2/3 已推到 GitHub"
fi

EXTRACT_MODEL=${EXTRACT_MODEL:-claude-haiku-5-5} .venv/bin/python ingest.py --file knowledge/*.md 2>&1 | grep -E "Indexed|cost|FAILED" || true
echo "3/3 本機索引已更新（索引備份另外跑 ./backup.sh）"
