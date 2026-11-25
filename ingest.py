"""Index the ERP documentation into the RAG-Anything store.

Corpus: the root *.md files, the interview answers in RAG/knowledge/*.md,
each module's top-level *.md files (README,
PRODUCT, DESIGN, ...), and everything RAG-Anything can parse under each
module's docs/ folder (Markdown, text, PDF, Word, PowerPoint, Excel).

    .venv/bin/python ingest.py --dry-run           # list files, no Claude calls
    .venv/bin/python ingest.py --limit 3           # index the first 3 pending files
    .venv/bin/python ingest.py --module Finance    # one module (repeatable)
    .venv/bin/python ingest.py                     # everything new or changed
"""

import argparse
import asyncio
import hashlib
import json
import logging
import re
import sys
import time
from collections import Counter
from pathlib import Path

import anthropic

from claude_rag import (
    ERP_ROOT,
    EXTRACT_MODEL,
    OUTPUT_DIR,
    RAG_DIR,
    USAGE,
    WORKING_DIR,
    build_rag,
    call_claude,
    has_credentials,
)
from lightrag.utils import logger

DOC_EXTS = {".md", ".txt", ".pdf", ".docx", ".pptx", ".xlsx"}
SKIP_PARTS = {"node_modules", ".git", "dist"}
MANIFEST = WORKING_DIR / "ingested.json"
_CJK = re.compile(r"[　-鿿豈-﫿＀-￯]")


def rel(path: Path) -> str:
    return path.relative_to(ERP_ROOT).as_posix()


def collect(modules: list[str] | None) -> list[tuple[Path, str]]:
    """Return (path, sha256) for every corpus file, dropping byte-identical copies."""
    # Root notes plus the company interview answers in RAG/knowledge/.
    candidates = [] if modules else sorted(ERP_ROOT.glob("*.md")) + sorted((RAG_DIR / "knowledge").glob("*.md"))
    for mod in sorted(p for p in ERP_ROOT.iterdir() if p.is_dir()):
        if mod.name.startswith(".") or mod.name == "RAG" or (modules and mod.name not in modules):
            continue
        candidates += sorted(p for p in mod.glob("*.md") if p.is_file())
        docs = mod / "docs"
        if docs.is_dir():
            candidates += sorted(
                p
                for p in docs.rglob("*")
                if p.is_file()
                and p.suffix.lower() in DOC_EXTS
                and not SKIP_PARTS & set(p.relative_to(docs).parts)
            )
    seen, files = set(), []
    for path in candidates:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest not in seen:  # e.g. the V3 and V4 finance decks are the same file
            seen.add(digest)
            files.append((path, digest))
    return files


def estimate_tokens(path: Path) -> int | None:
    """Rough content size: one token per CJK character, four characters per token otherwise."""
    if path.suffix.lower() not in {".md", ".txt"}:
        return None
    text = path.read_text(encoding="utf-8", errors="ignore")
    cjk = len(_CJK.findall(text))
    return cjk + (len(text) - cjk) // 4


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}


def dry_run(files: list[tuple[Path, str]], pending: list[tuple[Path, str]]) -> None:
    pending_names = {rel(p) for p, _ in pending}
    tokens, other = Counter(), Counter()
    for path, _ in files:
        name = rel(path)
        estimate = estimate_tokens(path)
        state = "pending" if name in pending_names else "indexed"
        size = f"~{estimate:,} tok" if estimate is not None else f"{path.stat().st_size / 1e6:.1f} MB"
        print(f"  {state:8} {size:>12}  {name}")
        module = name.split("/")[0] if "/" in name else "(root)"
        if estimate is not None:
            tokens[module] += estimate
        else:
            other[module] += 1
    print("\nBy module (Markdown/text tokens, plus PDF/Office files):")
    for module in sorted(set(tokens) | set(other)):
        print(f"  {module:16} ~{tokens[module]:>9,} tok   {other[module]} PDF/Office")
    print(f"\n{len(files)} files, {len(pending)} pending, ~{sum(tokens.values()):,} Markdown/text tokens in total.")


async def preflight() -> None:
    if not has_credentials():
        sys.exit("ANTHROPIC_API_KEY 未設定：請在 RAG/.env 填入 Claude API 金鑰後再執行。")
    try:
        await call_claude(EXTRACT_MODEL, [{"role": "user", "content": "Reply with OK."}], effort="low")
    except anthropic.AuthenticationError:
        sys.exit("Claude 拒絕了這把 API 金鑰（401）：請檢查 RAG/.env 的 ANTHROPIC_API_KEY。")
    except anthropic.NotFoundError:
        sys.exit(f"找不到模型 {EXTRACT_MODEL}：請檢查 RAG/.env 的 LLM_MODEL / EXTRACT_MODEL。")


async def ingest(pending: list[tuple[Path, str]], manifest: dict) -> int:
    await preflight()
    rag = build_rag()
    init = await rag._ensure_lightrag_initialized()
    if isinstance(init, dict) and not init.get("success", True):
        sys.exit(init.get("error"))

    failed = []
    try:
        for i, (path, digest) in enumerate(pending, 1):
            name, doc_id = rel(path), f"doc-{digest[:32]}"
            print(f"[{i}/{len(pending)}] {name}", flush=True)
            started = time.monotonic()
            try:
                previous = manifest.get(name)
                if previous and previous["doc_id"] != doc_id:
                    # The file changed: drop the old version from the graph first.
                    await rag.lightrag.adelete_by_doc_id(previous["doc_id"])
                await rag.process_document_complete(
                    file_path=str(path),
                    output_dir=str(OUTPUT_DIR),
                    doc_id=doc_id,
                    file_name=name,
                    display_stats=False,
                )
                if not await rag.is_document_fully_processed(doc_id):
                    raise RuntimeError("LightRAG did not mark the document as processed (see log above)")
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
                raise
            except Exception as e:
                failed.append(name)
                print(f"    FAILED: {e}", flush=True)
                continue
            manifest[name] = {"sha256": digest, "doc_id": doc_id}
            MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"    done in {time.monotonic() - started:.0f}s", flush=True)
    finally:
        await rag.finalize_storages()
        print("\n" + USAGE.report())

    print(f"\nIndexed {len(pending) - len(failed)}/{len(pending)} files.")
    for name in failed:
        print(f"  failed: {name}")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="list the corpus and pending files, call nothing")
    parser.add_argument("--module", action="append", help="only this top-level module, e.g. Finance (repeatable)")
    parser.add_argument("--file", action="extend", nargs="+", type=Path, help="index these files instead of the corpus")
    parser.add_argument("--limit", type=int, help="index at most N pending files")
    parser.add_argument("--force", action="store_true", help="re-index files even if unchanged")
    parser.add_argument("-v", "--verbose", action="store_true", help="show LightRAG's progress log")
    args = parser.parse_args()
    logger.setLevel(logging.INFO if args.verbose else logging.WARNING)

    if args.file:
        files = [(p.resolve(), hashlib.sha256(p.read_bytes()).hexdigest()) for p in args.file]
    else:
        files = collect(args.module)
    manifest = load_manifest()
    pending = [(p, h) for p, h in files if args.force or manifest.get(rel(p), {}).get("sha256") != h]
    if args.limit is not None:
        pending = pending[: args.limit]

    if args.dry_run:
        dry_run(files, pending)
        return
    if not pending:
        print(f"All {len(files)} files are already indexed.")
        return
    WORKING_DIR.mkdir(parents=True, exist_ok=True)
    sys.exit(asyncio.run(ingest(pending, manifest)))


if __name__ == "__main__":
    main()
