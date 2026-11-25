#!/bin/bash
# 把本機 RAG 索引（rag_storage/）與建索引用的原始文件備份到 Supabase Storage 的 island-rag-archive/latest/。
# 那個儲存桶是私有的、沒有開給登入的員工，只有管理者在 Supabase 後台（Storage → island-rag-archive）下載。
# 索引壓縮後約 400 MB，切成 45 MB 一份上傳；還原方式見 README「從 Supabase 還原索引」。
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

tar -czf "$tmp/rag_storage.tgz" rag_storage
(cd "$tmp" && split -b 45m rag_storage.tgz rag_storage.tgz.part-)

# 建索引用的原始文件（ingest.py 收錄的每一個檔），路徑相對於 ERP 資料夾
.venv/bin/python - "$tmp/sources.zip" <<'EOF'
import sys, zipfile
from pathlib import Path
import ingest
root = Path.cwd().parent  # 腳本在 RAG/ 執行，ERP 資料夾是上一層
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    for p, _ in ingest.collect(None):
        z.write(p, p.relative_to(root))
EOF

(cd "$tmp" && shasum -a 256 rag_storage.tgz sources.zip > SHA256SUMS && ls rag_storage.tgz.part-* > PARTS && date '+%F %T' > DATE)

for f in $(cd "$tmp" && ls rag_storage.tgz.part-* sources.zip SHA256SUMS PARTS DATE); do
  supabase --yes --experimental storage rm "ss:///island-rag-archive/latest/$f" --linked </dev/null >/dev/null 2>&1 || true
  supabase --experimental storage cp "$tmp/$f" "ss:///island-rag-archive/latest/$f" --linked \
    --content-type application/octet-stream </dev/null >/dev/null 2>&1 || { echo "上傳失敗：$f"; exit 1; }
done
echo "已備份到 Supabase island-rag-archive/latest/（$(wc -l < "$tmp/PARTS" | tr -d ' ') 份索引、原始文件 $(du -h "$tmp/sources.zip" | cut -f1)）"
