#!/bin/bash
# 把本機 RAG 索引（rag_storage/）與建索引用的原始文件備份到 Supabase Storage 的 island-rag-archive/latest/。
# 那個儲存桶是私有的、沒有開給登入的員工，只有管理者在 Supabase 後台（Storage → island-rag-archive）下載。
# 索引壓縮後約 400 MB，切成 45 MB 一份上傳；還原方式見 README「從 Supabase 還原索引」。
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# 僅備份 ERP 證實為當前版本的已核准文件與對應索引，不帶入歷史混合庫。
.venv/bin/python - "$tmp" "$@" <<'EOF'
import argparse, sys, tarfile, zipfile
from pathlib import Path
from knowledge_sync import configure, current_index, directory
parser = argparse.ArgumentParser()
parser.add_argument("tmp",type=Path)
parser.add_argument("--config",type=Path)
args=parser.parse_args()
if args.config:
    configure(args.config)
docs = current_index()
folder = directory(docs)
with tarfile.open(args.tmp / "rag_storage.tgz", "w:gz") as tar:
    for name in ("ready","store","sources"):
        tar.add(folder / name, arcname=f"rag_storage/governed/{folder.name}/{name}")
with zipfile.ZipFile(args.tmp / "sources.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for doc in docs:
        name=doc['id']+'.md'
        z.write(folder/'sources'/name,name)
if current_index()!=docs:
    sys.exit("核准清單已更新，請重新備份。")
EOF
(cd "$tmp" && split -b 45m rag_storage.tgz rag_storage.tgz.part-)
(cd "$tmp" && shasum -a 256 rag_storage.tgz sources.zip > SHA256SUMS && ls rag_storage.tgz.part-* > PARTS && date '+%F %T' > DATE)

for f in $(cd "$tmp" && ls rag_storage.tgz.part-* sources.zip SHA256SUMS PARTS DATE); do
  supabase --yes --experimental storage rm "ss:///island-rag-archive/latest/$f" --linked </dev/null >/dev/null 2>&1 || true
  supabase --experimental storage cp "$tmp/$f" "ss:///island-rag-archive/latest/$f" --linked \
    --content-type application/octet-stream </dev/null >/dev/null 2>&1 || { echo "上傳失敗：$f"; exit 1; }
done
echo "已備份到 Supabase island-rag-archive/latest/（$(wc -l < "$tmp/PARTS" | tr -d ' ') 份索引、原始文件 $(du -h "$tmp/sources.zip" | cut -f1)）"
