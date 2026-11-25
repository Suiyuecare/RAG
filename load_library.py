"""Turn RAG/knowledge/*.md into SQL that loads them into the island library (island.library_documents / library_chunks).

    python3 load_library.py            # writes output/library_load.sql, prints a summary
    python3 load_library.py --check    # only runs the self-check

Each file becomes one published, all-staff document; each "## " section becomes a chunk.
storage_path is "knowledge/<md5(file name)[:16]>.md": Supabase Storage rejects non-ASCII object keys, so the Chinese file name
is hashed (same as Postgres left(md5(name), 16)); publish.sh uploads the file to that key in the island-library bucket.
Re-running is safe: documents upsert by storage_path, their chunks are replaced, and files removed from the folder are archived.
The SQL is applied by someone with database access (e.g. the Supabase SQL editor); this script holds no keys.
"""

from __future__ import annotations  # macOS system python3 is 3.9

import argparse
import hashlib
import re
from pathlib import Path

RAG_DIR = Path(__file__).resolve().parent
KNOWLEDGE = RAG_DIR / "knowledge"
OUT = RAG_DIR / "output" / "library_load.sql"
OWNER_UNIT = "7b2207c5-808d-46c5-8ddb-c086b6088930"  # 歲悅長照集團 (core.org_units root)
MOBILE = re.compile(r"(?<!\d)09\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")  # personal mobiles must not go in; unit phones may


def sections(text: str) -> tuple[str, list[tuple[str | None, str]]]:
    lines = text.splitlines()
    title = next((l[2:].strip() for l in lines if l.startswith("# ")), "")
    out, heading, buf = [], None, []
    for line in lines:
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            if "".join(buf).strip():
                out.append((heading, "\n".join(buf).strip()))
            heading, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append((heading, "\n".join(buf).strip()))
    return title, out


def storage_key(name: str) -> str:
    return f"knowledge/{hashlib.md5(name.encode()).hexdigest()[:16]}.md"


def q(s: str | None) -> str:
    return "null" if s is None else "'" + s.replace("'", "''") + "'"


def file_sql(path: Path) -> tuple[str, int]:
    text = path.read_text(encoding="utf-8")
    if MOBILE.search(text):
        raise SystemExit(f"{path.name}: has a mobile number; remove it before loading")
    title, secs = sections(text)
    if not title or not secs:
        raise SystemExit(f"{path.name}: needs a '# ' title and at least one section")
    sp, sha = storage_key(path.name), hashlib.sha256(text.encode()).hexdigest()
    doc = f"(select id from island.library_documents where storage_path = {q(sp)})"
    rows = ",\n  ".join(f"({i}, {q(h)}, {q(c)})" for i, (h, c) in enumerate(secs))
    return (
        f"-- {path.name}\n"
        "insert into island.library_documents (title, storage_path, sha256, status, visibility, owner_org_unit_id, category, published_at)\n"
        f"values ({q(title)}, {q(sp)}, {q(sha)}, 'published', 'all_staff', {q(OWNER_UNIT)}, 'guide', now())\n"
        "on conflict (storage_path) do update set title = excluded.title, sha256 = excluded.sha256, status = 'published',\n"
        "  published_at = case when island.library_documents.sha256 is distinct from excluded.sha256 then now()\n"
        "                      else island.library_documents.published_at end;\n"
        f"delete from island.library_chunks where document_id = {doc};\n"
        "insert into island.library_chunks (document_id, ordinal, heading, content)\n"
        f"select {doc}, v.o, v.h, v.c from (values\n  {rows}\n) v(o, h, c);\n",
        len(secs),
    )


def build(files: list[Path]) -> tuple[str, int]:
    parts, chunks = ["begin;"], 0
    for f in files:
        sql, n = file_sql(f)
        parts.append(sql)
        chunks += n
    keep = ", ".join(q(storage_key(f.name)) for f in files)
    parts.append(f"update island.library_documents set status = 'archived'\n"
                 f" where storage_path like 'knowledge/%' and storage_path not in ({keep}) and status <> 'archived';")
    parts.append("commit;")
    return "\n".join(parts) + "\n", chunks


def self_check() -> None:
    title, secs = sections("# 標題\n\n來源：測試。\n\n## 問題一？\n\n答案 O'Neil。\n\n## 問題二？\n\n- 一\n- 二\n")
    assert title == "標題" and [h for h, _ in secs] == [None, "問題一？", "問題二？"], secs
    assert q("O'Neil") == "'O''Neil'" and q(None) == "null"
    assert MOBILE.search("手機 0912-345-678") and not MOBILE.search("02-6604-5432")
    assert storage_key("00-公司登記基本資料.md").isascii() and len(storage_key("a.md")) == len("knowledge/") + 16 + 3


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    self_check()
    if not args.check:
        files = sorted(KNOWLEDGE.glob("*.md"))
        sql, chunks = build(files)
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(sql, encoding="utf-8")
        print(f"{len(files)} documents, {chunks} sections -> {OUT} ({len(sql.encode()) // 1024} KB)")
