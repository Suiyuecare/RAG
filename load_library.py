"""Publish RAG/knowledge/*.md to the ERP island library.

    python3 load_library.py --send     # sign and send every knowledge file to the library-publish Edge Function
    python3 load_library.py            # dry run: check the files and show what would be sent
    python3 load_library.py --check    # self-check only

Each file becomes one published, all-staff library document; each "## " section becomes a chunk; the original Markdown
goes to Supabase Storage (island-library) for "下載原檔". Files removed from knowledge/ are archived.
Auth is the ERP's module HMAC (Platform supabase/functions/_shared/hmac.ts) with LIBRARY_PUBLISH_SECRET, read from the
environment or RAG/.env; the GitHub Action gets it from the repo secret. That key can only publish library knowledge.
storage_path is "knowledge/<md5(file name)[:16]>.md" because Supabase Storage rejects non-ASCII object keys.
"""

from __future__ import annotations  # macOS system python3 is 3.9

import argparse
import hashlib
import hmac
import json
import os
import re
import time
import urllib.request
import uuid
from pathlib import Path

RAG_DIR = Path(__file__).resolve().parent
KNOWLEDGE = RAG_DIR / "knowledge"
ENDPOINT = "https://udtlppnrugmtzhigdsxo.supabase.co/functions/v1/library-publish"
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


def doc(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if MOBILE.search(text):
        raise SystemExit(f"{path.name}: has a mobile number; remove it before publishing")
    title, secs = sections(text)
    if not title or not secs:
        raise SystemExit(f"{path.name}: needs a '# ' title and at least one section")
    return {"storage_path": storage_key(path.name), "title": title, "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "markdown": text, "sections": [{"heading": h, "content": c} for h, c in secs]}


def secret() -> str:
    if os.environ.get("LIBRARY_PUBLISH_SECRET"):
        return os.environ["LIBRARY_PUBLISH_SECRET"]
    env = RAG_DIR / ".env"
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() else []:
        if line.startswith("LIBRARY_PUBLISH_SECRET="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("LIBRARY_PUBLISH_SECRET is not set (RAG/.env or the GitHub repo secret)")


def signed_headers(key: str, body: bytes, now: float | None = None) -> dict:
    ts, nonce = str(int(now if now is not None else time.time())), str(uuid.uuid4())
    sig = hmac.new(key.encode(), f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Core-Module": "library", "X-Core-Timestamp": ts, "X-Core-Nonce": nonce, "X-Core-Signature": sig,
            "Content-Type": "application/json"}


def send(docs: list[dict]) -> dict:
    body = json.dumps({"docs": docs}, ensure_ascii=False).encode()
    req = urllib.request.Request(ENDPOINT, data=body, headers=signed_headers(secret(), body), method="POST")
    with urllib.request.urlopen(req, timeout=180) as res:
        return json.load(res)


def self_check() -> None:
    title, secs = sections("# 標題\n\n來源：測試。\n\n## 問題一？\n\n答案 O'Neil。\n\n## 問題二？\n\n- 一\n- 二\n")
    assert title == "標題" and [h for h, _ in secs] == [None, "問題一？", "問題二？"], secs
    assert MOBILE.search("手機 0912-345-678") and not MOBILE.search("02-6604-5432")
    assert storage_key("00-公司登記基本資料.md").isascii() and len(storage_key("a.md")) == len("knowledge/") + 16 + 3
    h = signed_headers("k", b'{"docs":[]}', now=1_800_000_000)
    expect = hmac.new(b"k", f"1800000000.{h['X-Core-Nonce']}.".encode() + b'{"docs":[]}', hashlib.sha256).hexdigest()
    assert h["X-Core-Signature"] == expect and re.fullmatch(r"[0-9a-f]{64}", expect)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true", help="publish to the ERP library")
    ap.add_argument("--check", action="store_true", help="self-check only")
    args = ap.parse_args()
    self_check()
    if not args.check:
        docs = [doc(p) for p in sorted(KNOWLEDGE.glob("*.md"))]
        n = sum(len(d["sections"]) for d in docs)
        if args.send:
            r = send(docs)
            print(f"圖書館已更新：{r['documents']} 份、{r['sections']} 節，下架 {r['archived']} 份（原檔也已存到 Supabase）")
        else:
            print(f"{len(docs)} documents, {n} sections ready (dry run; add --send to publish)")
