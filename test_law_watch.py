"""Offline fixtures only. No service tokens, employees or actual legal text."""
import contextlib
from email.message import Message
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import law_watch as law


CODE = "A1234567"
HTML = """<html><table><tr><td>
<a id="hlLawName" href="LawAll.aspx?pcode=A1234567">合成法規</a></td></tr>
<tr id="trLNNDate"><th>修正日期：</th><td>民國 112 年 02 月 11 日</td></tr></table>
<div class="law-reg-content"><div class="row"><div class="col-no">第 1 條</div>
<div class="law-article">測試 範例。</div></div></div><footer>訪客 1</footer></html>"""
ITEM = {"id": str(uuid.uuid4()), "previous": None, "title": "合成法規",
        "excerpt": "測試範例。", "reference": law.BASE + CODE}


class LawWatchTest(unittest.TestCase):
    def test_exact_host_and_canonical_path(self):
        for part in ["LawAll.aspx?pcode=A1234567", "LawSingle.aspx?PCode=A1234567&flno=5-1#A",
                     "LawHistory.aspx?pcode=a1234567"]:
            self.assertEqual(law.code_of("https://law.moj.gov.tw/LawClass/" + part), CODE)
        with patch.object(law, "read") as read:
            for ref in ["http://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=A1234567",
                        "https://law.moj.gov.tw.evil.invalid/LawClass/LawAll.aspx?pcode=A1234567",
                        "https://law.moj.gov.tw@localhost/LawClass/LawAll.aspx?pcode=A1234567",
                        "https://127.0.0.1/", law.BASE + CODE + "&private=1", law.BASE + "../test",
                        "https://other.gov.tw/", law.BASE + CODE + "%0a", law.BASE + CODE + "\n"]:
                with self.assertRaisesRegex(law.Failure, "unsupported_reference"):
                    law.observe({**ITEM, "reference": ref}, {})
            read.assert_not_called()
        self.assertIsNone(law.NoRedirect().redirect_request(None))

    def test_revision_and_legal_text_not_counter(self):
        data = law.parse(HTML, CODE)
        self.assertEqual(data[2], "2023-02-11")
        self.assertEqual(data[3], law.parse(HTML.replace("訪客 1", "訪客 2").replace("測試 範例", "測試範例"), CODE)[3])
        self.assertNotEqual(data[3], law.parse(HTML.replace("測試", "更改"), CODE)[3])
        self.assertTrue(law.parse(HTML.replace("修正日期", "廢止日期"), CODE)[4])
        self.assertEqual(law.parse(HTML.replace("112 年", "113 年"), CODE)[2], "2024-02-11")

    def test_wrong_document_incomplete_or_invalid_date(self):
        for html in [HTML.replace(CODE, "A0000000"), HTML.replace("02 月", "13 月"),
                     HTML.replace("112 年", "999 年"), HTML.replace("law-reg-content", "menu"),
                     HTML[:HTML.index("測試")], "<html>伺服器維護中</html>"]:
            with self.assertRaises(law.Failure):
                law.parse(html, CODE)
        with self.assertRaisesRegex(law.Failure, "unverified"):
            law.observe({**ITEM, "title": "別份資料"}, {CODE: law.parse(HTML, CODE)})

    def test_media_and_size_are_checked(self):
        for media, size in [("application/json", 4000), ("text/html", 5)]:
            with patch.object(law.urllib.request, "build_opener") as opener:
                response = opener.return_value.open.return_value.__enter__.return_value
                response.status = 200
                response.headers = Message()
                response.headers["Content-Type"] = media
                response.read.return_value = HTML.encode()
                with self.assertRaisesRegex(law.Failure, "invalid_response"):
                    law.read(law.urllib.request.Request(law.BASE + CODE), media="text/html", size=size)

    def test_only_fixed_code_is_sent_and_no_legal_text_is_posted(self):
        seen = []
        ids = sorted(str(uuid.uuid4()) for _ in range(3))
        items = [{**ITEM, "id": ids[0]}, {**ITEM, "id": ids[1], "excerpt": "新文字"},
                 {**ITEM, "id": ids[2], "reference": "https://unsupported.invalid/test"}]
        def read(request, **options):
            if request.full_url == law.ERP:
                self.assertEqual(request.get_header("X-core-module"), "lawwatch")
                self.assertTrue(request.get_header("X-core-signature"))
                command = json.loads(request.data)
                seen.append(command)
                if command["action"] == "list":
                    return json.dumps({"items": items})
                self.assertNotIn("合成", json.dumps(command, ensure_ascii=False))
                status = "failed" if "reason" in command else ("baseline" if command["matches"] else "changed")
                return json.dumps({"status": status, "tasks": int(status != "baseline")})
            self.assertEqual(request.full_url, law.BASE + CODE)
            self.assertFalse(request.get_header("X-core-signature"))
            self.assertIsNone(request.data)
            return HTML
        with patch.object(law, "read", side_effect=read) as reader:
            self.assertEqual(law.run("secret" * 6),
                             {"baseline": 1, "changed": 1, "failed": 1, "unchanged": 0, "skipped": 0, "tasks": 2})
            self.assertEqual(reader.call_count, 5)
        self.assertEqual(set(seen[1]), {"action", "previous", "source", "matches", "date", "fingerprint"})
        self.assertEqual(seen[-1]["reason"], "unsupported_reference")

    def test_network_failure_is_reported_without_raw_error(self):
        with patch.object(law, "fetch_law", side_effect=law.Failure("network")), patch.object(law, "rpc") as rpc:
            rpc.side_effect = [{"items": [ITEM]}, {"status": "failed", "tasks": 1}]
            self.assertEqual(law.run("secret" * 6)["failed"], 1)
            self.assertEqual(rpc.call_args.args[1]["reason"], "network")
        with patch.object(law, "read", side_effect=law.Failure("stale")):
            self.assertEqual(law.rpc("secret"*6, {"action": "report"})["status"], "skipped")

    def test_local_secret_and_exclusive_lock(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(law, "rpc") as rpc:
            config = Path(directory) / "test.env"
            config.write_text(law.SIGNING_ENV_NAME+"="+"secret"*6, encoding="utf-8")
            rpc.return_value = {"items": []}
            with patch.object(law.sys, "argv", ["law_watch.py", "--config", str(config)]), \
                 contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                os.chmod(config, 0o644)
                self.assertEqual(law.main(), 2)
                os.chmod(config, 0o600)
                with config.open() as locked:
                    law.fcntl.flock(locked, law.fcntl.LOCK_EX)
                    self.assertEqual(law.main(), 2)
                rpc.assert_not_called()
                self.assertEqual(law.main(), 0)
                rpc.assert_called_once()
        with self.assertRaises(law.Failure):
            law.run("short")


if __name__ == "__main__":
    unittest.main()
