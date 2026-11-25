"""Ask questions against the ERP documentation index built by ingest.py.

    .venv/bin/python query.py "居家服務的排班規則是什麼？"
    .venv/bin/python query.py --mode naive "財務系統怎麼開立發票？"
    .venv/bin/python query.py                      # interactive; empty line quits

Modes: mix (graph + vector, default), hybrid, local, global, naive (vector only).
"""

import argparse
import asyncio
import logging
import sys

from claude_rag import USAGE, WORKING_DIR, answer_llm_func, build_rag, has_credentials
from lightrag.utils import logger

MODES = ["mix", "hybrid", "local", "global", "naive"]


async def run(questions: list[str], mode: str) -> None:
    rag = build_rag()
    init = await rag._ensure_lightrag_initialized()
    if isinstance(init, dict) and not init.get("success", True):
        sys.exit(init.get("error"))
    try:
        interactive = not questions
        while True:
            if interactive:
                try:
                    question = input("\n問題> ").strip()
                except EOFError:
                    break
                if not question:
                    break
            elif questions:
                question = questions.pop(0)
            else:
                break
            # No rerank model is configured; LightRAG warns on every query unless it is off.
            answer = await rag.aquery(question, mode=mode, model_func=answer_llm_func, enable_rerank=False)
            print(f"\n{answer}")
    finally:
        await rag.finalize_storages()
        print("\n" + USAGE.report(), file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question", nargs="*", help="question(s); omit for interactive mode")
    parser.add_argument("--mode", choices=MODES, default="mix")
    parser.add_argument("-v", "--verbose", action="store_true", help="show LightRAG's retrieval log")
    args = parser.parse_args()
    logger.setLevel(logging.INFO if args.verbose else logging.WARNING)

    if not has_credentials():
        sys.exit("ANTHROPIC_API_KEY 未設定：請在 RAG/.env 填入 Claude API 金鑰後再執行。")
    if not (WORKING_DIR / "ingested.json").exists():
        sys.exit("尚未建立索引：請先執行 .venv/bin/python ingest.py")
    asyncio.run(run(list(args.question), args.mode))


if __name__ == "__main__":
    main()
