"""Legacy Markdown inventory only. Production publication belongs to ERP reviewers."""
from __future__ import annotations  # macOS system python3 is 3.9

import argparse
import hashlib
import hmac
import re
import time
import uuid
from pathlib import Path

RAG_DIR = Path(__file__).resolve().parent
KNOWLEDGE = RAG_DIR / "knowledge"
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


def signed_headers(key: str, body: bytes, now: float | None = None) -> dict:
    ts, nonce = str(int(now if now is not None else time.time())), str(uuid.uuid4())
    sig = hmac.new(key.encode(), f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Core-Module": "library", "X-Core-Timestamp": ts, "X-Core-Nonce": nonce, "X-Core-Signature": sig,
            "Content-Type": "application/json"}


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
    ap.add_argument("--check", action="store_true", help="self-check only")
    args = ap.parse_args()
    self_check()
    if not args.check:
        items = [doc(p) for p in sorted(KNOWLEDGE.glob("*.md"))]
        n = sum(len(d["sections"]) for d, _ in items)
        print(f"{len(items)} candidates, {n} sections, {sum(1 for _, o in items if o)} originals. No publication.")
