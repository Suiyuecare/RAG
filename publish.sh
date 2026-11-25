#!/bin/bash
# 新增或修改 knowledge/*.md 之後跑一次（約 2–5 分鐘）：
#   1. ERP 圖書館：產生並執行匯入 SQL（同檔名會更新，資料夾裡刪掉的檔案會下架）
#   2. Supabase Storage：原檔上傳到 island-library（圖書館的「下載原檔」）
#   3. GitHub：有變更就 commit 並推到 Suiyuecare/RAG
#   4. 本機索引：只重建有變更的檔案（Haiku 抽取）
# 第一次在一台新電腦用：supabase login，然後在這個資料夾執行 supabase link --project-ref udtlppnrugmtzhigdsxo。
set -euo pipefail
cd "$(dirname "$0")"

python3 load_library.py
supabase db query --linked -f output/library_load.sql >/dev/null
echo "1/4 圖書館已更新"

# Storage 的 cp 不會覆蓋同名檔，先刪再傳
python3 -c 'import pathlib, load_library as L; [print(f"{p}\t{L.storage_key(p.name)}") for p in sorted(pathlib.Path("knowledge").glob("*.md"))]' |
while IFS=$'\t' read -r file key; do
  supabase --yes --experimental storage rm "ss:///island-library/$key" --linked </dev/null >/dev/null 2>&1 || true
  supabase --experimental storage cp "$file" "ss:///island-library/$key" --linked --content-type text/markdown </dev/null >/dev/null 2>&1 \
    || { echo "上傳失敗：$file"; exit 1; }
done
echo "2/4 原檔已上傳到 Supabase"

git add knowledge
if git diff --cached --quiet; then
  echo "3/4 GitHub：知識檔沒有變更"
else
  git commit -q -m "知識庫：$(date +%F) 更新" && git push -q && echo "3/4 已推到 GitHub"
fi

EXTRACT_MODEL=${EXTRACT_MODEL:-claude-haiku-5-5} .venv/bin/python ingest.py --file knowledge/*.md 2>&1 | grep -E "Indexed|cost|FAILED" || true
echo "4/4 本機索引已更新（索引備份另外跑 ./backup.sh）"
