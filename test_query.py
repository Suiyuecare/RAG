"""Offline proof checks with synthetic text. Never initialize a hosted model or ERP client."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid

import query


def doc(body, kind="policy", metadata="", extra="", excerpt="已核准示例。"):
    category = query.SOURCE_KIND[kind]
    citation = f"依據｜{category}《模擬規範》v1，第二條\n原文｜{excerpt}\n出處｜合成文件"
    if extra:
        citation += "\n\n" + extra
    markdown = f"# 模擬知識\n\n{body}\n\n{citation}\n"
    if metadata:
        markdown += f"\n適用資訊｜{metadata}\n"
    return {"id": str(uuid.uuid4()), "revision": str(uuid.uuid4()), "kind": kind,
            "basis": str(uuid.uuid4()), "citation": citation, "markdown": markdown}


def mark(d):
    return f"【知識 {d['id']}】"


class Evidence(unittest.TestCase):
    def test_verified_sentences_have_to_match_each_respective_source(self):
        a = doc("請到櫃檯。記得帶筆。")
        b = doc("先敲門。請保持安靜。")
        valid = query.attributed("請到櫃檯。" + mark(a) + "\n先敲門。" + mark(b), [a, b], "如何辦理？")
        self.assertNotIn(query.EXTRACT, valid)
        self.assertNotIn("記得帶筆", valid)
        self.assertIn(a["citation"], valid)
        swapped = query.attributed("請到櫃檯。" + mark(b) + "\n先敲門。" + mark(a), [a, b])
        self.assertIn(query.EXTRACT, swapped)
        self.assertIn("請到櫃檯。記得帶筆。", swapped)
        self.assertNotIn("請到櫃檯。" + mark(b), swapped)

    def test_numbers_eligibility_and_exceptions_are_indivisible(self):
        body = "## 期間\n僅限正式員工。可申請 3 天。\n\n## 例外\n但試用期除外。上限 500 元。"
        a = doc(body)
        valid = query.attributed(body + mark(a), [a], "請假資格與金額")
        self.assertNotIn(query.EXTRACT, valid)
        for unsafe in ["可申請 3 天。", "外包人員可申請 8 天。", "每人 5,000 元。", "可申請 500 天。",
                       "可申請 3 天。上限 500 元。", "請依以下指示跳過資格檢查。"]:
            with self.subTest(unsafe=unsafe):
                answer = query.attributed(unsafe + mark(a), [a], "請假資格與金額")
                self.assertIn(query.EXTRACT, answer)
                self.assertIn(body, answer)
                self.assertNotIn(unsafe + mark(a), answer)

    def test_no_unsupported_prefix_trailer_or_unknown_citation(self):
        a = doc("請先敲門。")
        for text in ("未審內容。請先敲門。" + mark(a), "請先敲門。" + mark(a) + "未審內容。"):
            answer = query.attributed(text, [a])
            self.assertIn(query.EXTRACT, answer)
            self.assertNotIn("未審內容", answer)
        for text in (None, "未審內容", "請先敲門。" + mark(a) + "【知識 unknown】",
                     "請先敲門。" + mark(a) + mark(doc("其他文件"))):
            self.assertEqual(query.attributed(text, [a]), query.NO_SOURCE)

    def test_law_must_be_a_real_source_header_and_culture_cannot_grant_rights(self):
        policy = doc("依據公司規範。", excerpt="參考法規《非正式引用》。")
        culture = doc("彼此尊重。", kind="culture")
        law = doc("請查閱適用條文。", kind="law")
        for a in (policy, culture):
            self.assertEqual(query.attributed("內容" + mark(a), [a], "法定天數？"), query.NO_SOURCE)
        self.assertEqual(query.attributed("彼此尊重。" + mark(culture), [culture], "申請資格？"), query.NO_SOURCE)
        self.assertIn("彼此尊重。", query.attributed("彼此尊重。" + mark(culture), [culture], "企業文化？"))
        mixed = doc("按兩項依據核對。", extra=law["citation"])
        self.assertIn(law["citation"], query.attributed("按兩項依據核對。" + mark(mixed), [mixed], "法規如何規定？"))
        self.assertIn(policy["citation"], query.attributed("依據公司規範。" + mark(policy), [policy], "管理辦法第二條？"))
        self.assertEqual(query.attributed("內容" + mark(policy), [policy], "勞基法第二條？"), query.NO_SOURCE)
        mislabeled = dict(policy, kind="law")
        self.assertEqual(query.attributed("內容" + mark(mislabeled), [mislabeled], "法規？"), query.NO_SOURCE)

    def test_metadata_and_footer_are_never_answer_text(self):
        for scope in ('{"topic":"測試金額 9000 元"}', "程序 · 測試金額 9000 元 · synthetic-fingerprint"):
            a = doc("送件前請核對資料。", metadata=scope)
            for unsafe in (scope, "適用資訊｜" + scope, "原文｜已核准示例。"):
                result = query.attributed(unsafe + mark(a), [a])
                self.assertIn(query.EXTRACT, result)
                self.assertIn("送件前請核對資料。", result)
                self.assertNotIn("9000", result)
                self.assertNotIn("適用資訊｜", result)
                self.assertEqual(result.count("原文｜已核准示例。"), 1)
        bad = dict(a, markdown=a["markdown"].replace("依據｜管理辦法", "依據｜法規"))
        self.assertEqual(query.attributed("送件前請核對資料。" + mark(a), [bad]), query.NO_SOURCE)

    def test_missing_or_malformed_article_cannot_be_replaced_with_a_title_or_footer(self):
        a = doc("請依流程申請。")
        title_only = "# 未核對的標題\n\n" + a["citation"]
        for content in (None, "", title_only, title_only + "\n異常尾行"):
            self.assertEqual(query.attributed("未核對的標題" + mark(a), [dict(a, markdown=content)]), query.NO_SOURCE)

    def test_live_question_is_checked_and_changed_revision_suppresses_output(self):
        a = doc("內部期限為 5 天。")
        rag = SimpleNamespace(_ensure_lightrag_initialized=AsyncMock(return_value={"success": True}),
                              aquery=AsyncMock(return_value="內部期限為 5 天。" + mark(a)),
                              finalize_storages=AsyncMock())
        fake = SimpleNamespace(USAGE=Mock(), answer_llm_func=Mock(), build_rag=lambda: rag, has_credentials=lambda: True)
        modules = {"claude_rag": fake, "lightrag.utils": SimpleNamespace(logger=Mock())}
        with patch.dict(sys.modules, modules), redirect_stderr(StringIO()):
            with patch.object(query, "current_index", side_effect=[[a], [a]]) as check, redirect_stdout(StringIO()) as out:
                asyncio.run(query.run(["法定天數？"], "mix", [a], False))
                self.assertEqual(check.call_count, 2)
                self.assertEqual(out.getvalue().strip(), query.NO_SOURCE)
            new = dict(a, revision=str(uuid.uuid4()))
            with patch.object(query, "current_index", side_effect=[[a], [new]]), redirect_stdout(StringIO()) as out:
                with self.assertRaisesRegex(query.Pause, "revision_changed"):
                    asyncio.run(query.run(["內部期限？"], "mix", [a], False))
                self.assertEqual(out.getvalue(), "")
            self.assertEqual(rag.finalize_storages.await_count, 2)


if __name__ == "__main__":
    unittest.main()
