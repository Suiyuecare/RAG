"""Publish RAG/knowledge/*.md to the ERP island library.

    python3 load_library.py --send     # sign and send every knowledge file to the library-publish Edge Function
    python3 load_library.py            # dry run: check the files and show what would be sent
    python3 load_library.py --check    # self-check only

Each file becomes one published, all-staff library document; each "## " section becomes a chunk; the original Markdown
goes to Supabase Storage (island-library) for "下載原檔". Files removed from knowledge/ are archived.
Auth is the ERP's module HMAC (Platform supabase/functions/_shared/hmac.ts) with LIBRARY_PUBLISH_SECRET, read from the
environment or RAG/.env; the GitHub Action gets it from the repo secret. That key can only publish library knowledge.
storage_path is "knowledge/<md5(file name)[:16]>.md" because Supabase Storage rejects non-ASCII object keys.
A file can attach its official original with a line "原檔：原檔/<name>.pdf" (path relative to knowledge/; pdf, docx,
xlsx or pptx). The original is uploaded first and becomes the document's download, with the same key and its own extension.
"""

from __future__ import annotations  # macOS system python3 is 3.9

import argparse
import base64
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
ORIGINAL = re.compile(r"^原檔：\s*(.+?)\s*$", re.M)
ORIGINAL_TYPES = {".pdf", ".docx", ".xlsx", ".pptx"}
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


def storage_key(name: str, ext: str = ".md") -> str:
    return f"knowledge/{hashlib.md5(name.encode()).hexdigest()[:16]}{ext}"


def original(path: Path, text: str) -> Path | None:
    m = ORIGINAL.search(text)
    if not m:
        return None
    f = (KNOWLEDGE / m.group(1)).resolve()
    if KNOWLEDGE.resolve() not in f.parents or f.suffix.lower() not in ORIGINAL_TYPES or not f.is_file():
        raise SystemExit(f"{path.name}: 原檔 {m.group(1)} must be a pdf/docx/xlsx/pptx file under knowledge/")
    return f


def doc(path: Path) -> tuple[dict, Path | None]:
    text = path.read_text(encoding="utf-8")
    if MOBILE.search(text):
        raise SystemExit(f"{path.name}: has a mobile number; remove it before publishing")
    orig = original(path, text)
    title, secs = sections(ORIGINAL.sub("", text))
    if not title or not secs:
        raise SystemExit(f"{path.name}: needs a '# ' title and at least one section")
    digest = hashlib.sha256(text.encode() + (orig.read_bytes() if orig else b""))
    return ({"storage_path": storage_key(path.name, orig.suffix.lower() if orig else ".md"), "title": title,
             "sha256": digest.hexdigest(), "markdown": text, "sections": [{"heading": h, "content": c} for h, c in secs]},
            orig)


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


def post(payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(ENDPOINT, data=body, headers=signed_headers(secret(), body), method="POST")
    with urllib.request.urlopen(req, timeout=180) as res:
        return json.load(res)


def send(items: list[tuple[dict, Path | None]]) -> dict:
    for d, orig in items:  # one original per request keeps each body small
        if orig:
            post({"files": [{"storage_path": d["storage_path"], "base64": base64.b64encode(orig.read_bytes()).decode()}]})
    return post({"docs": [d for d, _ in items]})


def self_check() -> None:
    title, secs = sections("# 標題\n\n來源：測試。\n\n## 問題一？\n\n答案 O'Neil。\n\n## 問題二？\n\n- 一\n- 二\n")
    assert title == "標題" and [h for h, _ in secs] == [None, "問題一？", "問題二？"], secs
    assert MOBILE.search("手機 0912-345-678") and not MOBILE.search("02-6604-5432")
    assert storage_key("00-公司登記基本資料.md").isascii() and len(storage_key("a.md")) == len("knowledge/") + 16 + 3
    assert storage_key("a.md", ".pdf").endswith(".pdf") and ORIGINAL.sub("", "# T\n\n原檔：原檔/x.pdf\n\n## Q\n").count("原檔") == 0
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
        items = [doc(p) for p in sorted(KNOWLEDGE.glob("*.md"))]
        n = sum(len(d["sections"]) for d, _ in items)
        if args.send:
            r = send(items)
            print(f"圖書館已更新：{r['documents']} 份、{r['sections']} 節，下架 {r['archived']} 份（原檔也已存到 Supabase）")
        else:
            print(f"{len(items)} documents, {n} sections, {sum(1 for _, o in items if o)} originals ready (dry run; add --send to publish)")
