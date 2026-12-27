"""受管主機問答。每題查詢前後均須確認 ERP 有效版本，無法確認時停止。"""
import argparse
import asyncio
import logging
import os
from pathlib import Path
import re
import sys
import unicodedata

from knowledge_sync import Pause, configure, current_index, directory, require

MODES = ["mix", "hybrid", "local", "global", "naive"]


NO_SOURCE = "未找到可核對的現行依據，請洽權責部門。"
EXTRACT = "回答未能逐段核對，以下改列核准原文。請確認適用條件與例外。"
MARK = re.compile(r"【知識 ([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})】")
SOURCE_KIND = {"law": "法規", "policy": "管理辦法", "culture": "企業文化"}
LEGAL = re.compile(r"法規|依法|法定|法律|法令|勞基法|勞動基準法|長照法|長服法|長期照顧服務法|個資法|個人資料保護法|民法|刑法")
RULE = re.compile(r"條文|第[０-９0-9一二三四五六七八九十百]+條|天數|金額|工資|薪資|薪水|獎金|核准|批准|核決|簽核|給假|資格|幾天|多少|多久|條件|例外|適用|權利|義務")
BINDING = re.compile(
    r"[0-9０-９%％]|[一二三四五六七八九十百千萬兩半]+(?:個月|年|月|日|天|小時|次|元)|"
    r"不得|不應|無須|必須|應當|得以|限於|僅限|禁止|方可|只有|但|若|除非|除外|以下|以上|未滿|至少|最多|不適用"
)


def _norm(value):
    return unicodedata.normalize("NFC", value.replace("\r\n", "\n")).strip()


def _evidence(doc, question):
    """Separate ERP's rendered article from its authoritative footer and scope metadata."""
    if not all(isinstance(doc.get(key), str) for key in ("citation", "markdown", "kind")):
        return None
    citation = _norm(doc["citation"])
    markdown = _norm(doc["markdown"])
    # The optional last line contains a scope descriptor or its fingerprint, never evidence.
    markdown = re.sub(r"\n+適用資訊｜[^\n]*\Z", "", markdown)
    footer = "\n\n" + citation
    if not citation or not markdown.endswith(footer):
        return None
    body = _norm(re.sub(r"^# [^\n]+(?:\n|$)", "", markdown[:-len(footer)]))
    if not any(line.strip() and not line.lstrip().startswith("#") for line in body.splitlines()):
        return None
    if re.search(r"(?m)^\s*(?:適用資訊|依據|出處|原文)｜|【知識 ", body):
        return None

    # Only citation headers can establish the kind. A mention inside a policy, excerpt
    # or untrusted model answer cannot turn it into a statute.
    kinds = re.findall(r"(?:^|\n\n)依據｜(法規|管理辦法|企業文化)《", citation)
    if not kinds:  # Early single-source snapshots did not prefix the citation with 依據｜.
        kinds = re.findall(r"^(法規|管理辦法|企業文化)《", citation)
    if not kinds or kinds[0] != SOURCE_KIND.get(doc["kind"]):
        return None
    if LEGAL.search(question) and "法規" not in kinds:
        return None
    if RULE.search(question) and not {"法規", "管理辦法"}.intersection(kinds):
        return None
    return body, citation


def _verified(text, body, question):
    if text == body:
        return True
    # Exceptions may be in a later sentence or section. Keep the complete approved
    # text for amounts, eligibility and other rules, including all qualifying clauses.
    if LEGAL.search(question) or RULE.search(question + body) or BINDING.search(question + body):
        return False
    return bool(text) and any(text == _norm(sentence)
                              for sentence in re.split(r"(?<=[。！？])|\n", body)
                              if not sentence.startswith("#"))


def attributed(answer, docs, question=""):
    """Each passage must match the source immediately following it. Never echo free prose."""
    if not isinstance(answer, str):
        return NO_SOURCE
    answer = _norm(answer)
    question = _norm(question)
    marks = list(MARK.finditer(answer))
    if not marks or answer.count("【知識") != len(marks):
        return NO_SOURCE
    lookup = {doc["id"]: doc for doc in docs}
    cited = {}
    rendered = []
    valid = not answer[marks[-1].end():].strip()
    start = 0
    for mark in marks:
        ref = mark.group(1)
        if ref not in lookup:
            return NO_SOURCE
        if ref not in cited:
            evidence = _evidence(lookup[ref], question)
            if not evidence:
                return NO_SOURCE
            cited[ref] = evidence
        claim = _norm(answer[start:mark.start()])
        valid = valid and _verified(claim, cited[ref][0], question)
        rendered.append(f"{claim}【知識 {ref}】")
        start = mark.end()
    if not valid:
        rendered = [EXTRACT] + [f"{body}【知識 {ref}】" for ref, (body, _) in cited.items()]
    sources = [f"【知識 {ref}】{citation}" for ref, (_, citation) in cited.items()]
    return "\n\n".join(rendered + sources)


async def run(questions, mode, docs, verbose):
    from claude_rag import USAGE, answer_llm_func, build_rag, has_credentials
    from lightrag.utils import logger
    logger.setLevel(logging.INFO if verbose else logging.WARNING)
    if not has_credentials():
        sys.exit("請在受管主機設定 ANTHROPIC_API_KEY。")
    rag = build_rag()
    init = await rag._ensure_lightrag_initialized()
    if isinstance(init, dict) and not init.get("success", True):
        sys.exit(init.get("error"))
    try:
        interactive = not questions
        while interactive or questions:
            try:
                question = input("\n問題> ").strip() if interactive else questions.pop(0)
            except EOFError:
                break
            if not question:
                break
            require(current_index() == docs, "revision_changed")
            prompt = ("只摘錄本次檢索到的完整核准原文，每段後緊接該文件的【知識 UUID】標記。"
                      "保留所有條件與例外，不改寫或推算。省略文件首標題、依據及適用資訊。沒有標記請回答查無依據。\n問題：" + question)
            answer = await rag.aquery(prompt, mode=mode, model_func=answer_llm_func, enable_rerank=False)
            require(current_index() == docs, "revision_changed")
            print(attributed(answer, docs, question))
    finally:
        await rag.finalize_storages()
        print(USAGE.report(), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("question", nargs="*")
    parser.add_argument("--mode", choices=MODES, default="mix")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.config:
        configure(args.config)
    docs = current_index()
    folder = directory(docs)
    os.environ.update(WORKING_DIR=str(folder / "store"), OUTPUT_DIR=str(folder / "parsed"))
    asyncio.run(run(list(args.question), args.mode, docs, args.verbose))


if __name__ == "__main__":
    try:
        main()
    except Pause as err:
        sys.exit(f"無法核對現行核准索引（{err}）。請確認同步狀態或改用 ERP 問館員。")
