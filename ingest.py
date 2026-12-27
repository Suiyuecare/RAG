"""知識中心索引。一般執行只讀 ERP 核准快照，--dry-run 僅供盤點舊檔。"""
from __future__ import annotations
import argparse
import asyncio
import hashlib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

from knowledge_sync import RAG_DIR, Pause, build, configure

ERP_ROOT = RAG_DIR.parent
DOC_EXTS = {".md", ".txt", ".pdf", ".docx", ".pptx", ".xlsx"}
SKIP_PARTS = {"node_modules", ".git", "dist"}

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


def dry_run(files: list[tuple[Path, str]]) -> None:
    tokens, other = Counter(), Counter()
    for path, _ in files:
        name = rel(path)
        estimate = estimate_tokens(path)
        state = "候選檔"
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
    print(f"\n{len(files)} files, inventory only, ~{sum(tokens.values()):,} Markdown/text tokens in total.")


async def preflight() -> None:
    import anthropic
    from claude_rag import EXTRACT_MODEL, call_claude, has_credentials
    if not has_credentials():
        sys.exit("ANTHROPIC_API_KEY 未設定：請在 RAG/.env 填入 Claude API 金鑰後再執行。")
    try:
        await call_claude(EXTRACT_MODEL, [{"role": "user", "content": "Reply with OK."}], effort="low")
    except anthropic.AuthenticationError:
        sys.exit("Claude 拒絕了這把 API 金鑰（401）：請檢查 RAG/.env 的 ANTHROPIC_API_KEY。")
    except anthropic.NotFoundError:
        sys.exit(f"找不到模型 {EXTRACT_MODEL}：請檢查 RAG/.env 的 LLM_MODEL / EXTRACT_MODEL。")


async def ingest(pending: list[tuple[Path, str]], manifest: dict) -> int:
    import anthropic
    from claude_rag import OUTPUT_DIR, WORKING_DIR, USAGE, build_rag
    WORKING_DIR.mkdir(parents=True, exist_ok=True)
    manifest_file = WORKING_DIR / "ingested.json"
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
            manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"    done in {time.monotonic() - started:.0f}s", flush=True)
    finally:
        await rag.finalize_storages()
        print("\n" + USAGE.report())

    print(f"\nIndexed {len(pending) - len(failed)}/{len(pending)} files.")
    for name in failed:
        print(f"  failed: {name}")
    return 1 if failed else 0


def build_current(files):
    if asyncio.run(ingest(files, {})):
        raise Pause("index_incomplete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="僅盤點原始檔，不會納入 RAG")
    parser.add_argument("--module", action="append")
    parser.add_argument("--file", action="extend", nargs="+", type=Path)
    args = parser.parse_args()
    if args.dry_run:
        files = [(p.resolve(), "") for p in args.file] if args.file else collect(args.module)
        dry_run(files)
        return
    if args.file or args.module:
        parser.error("不能指定原始檔建圖，請透過 ERP 編纂並審核")
    if args.config:
        configure(args.config)
    build(build_current)


if __name__ == "__main__":
    try:
        main()
    except Pause as exc:
        sys.exit(str(exc))
