"""Offline checks against a synthetic governed corpus. No network or hosted model."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import knowledge_sync as sync
from query import attributed


def sample():
    return {"id":str(uuid.uuid4()), "basis":str(uuid.uuid4()), "revision":str(uuid.uuid4()),
            "kind":"policy", "citation":"管理辦法《借用示例》第二條 v1",
            "markdown":"# 借用\n請至櫃檯登記。\n\n管理辦法《借用示例》第二條 v1"}


def fake_index(files):
    store = Path(os.environ["WORKING_DIR"])
    store.mkdir()
    manifest = {p.relative_to(sync.RAG_DIR.parent).as_posix(): {"sha256": sha} for p,sha in files}
    (store / "ingested.json").write_text(json.dumps(manifest))


class Sync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve() / "RAG"
        self.data = [sample()]
        self.rpc = {"schema":1, "documents":self.data}
        for mock in (patch.dict(os.environ, {}, clear=True), patch.object(sync, "RAG_DIR", root),
                     patch.object(sync, "ROOT", root/"rag_storage/governed"),
                     patch.object(sync, "erp", return_value=self.rpc)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_only_governed_source(self):
        sync.build(fake_index)
        self.assertEqual(sync.current_index(), self.data)
        file, = (sync.directory(self.data)/"sources").glob("*.md")
        self.assertIn(self.data[0]["citation"], file.read_text())
        sync.build(lambda _: self.fail("unchanged index rebuilt"))

    def test_unexpected_fields_or_invalid_source(self):
        for change in ({"kind":"interview"}, {"citation":" "}, {"basis":None},
                       {"employee_body":"employee suggestion"}, {"id":"../hidden"}, {"revision":""}):
            with patch.dict(self.data[0], change):
                with self.assertRaisesRegex(sync.Pause, "invalid_snapshot"):
                    sync.snapshot()
        self.data.append(self.data[0])
        with self.assertRaisesRegex(sync.Pause, "invalid_snapshot"):
            sync.snapshot()

    def test_old_corpus_is_not_a_fallback(self):
        old = sync.ROOT.parent
        old.mkdir(parents=True)
        (old/"ingested.json").write_text("{}")
        with self.assertRaisesRegex(sync.Pause, "no_current_index"):
            sync.current_index()

    def test_withdrawal_and_replacement(self):
        sync.build(fake_index)
        previous = sync.directory(self.data)
        self.data.clear()
        with self.assertRaises(sync.Pause):
            sync.current_index()
        sync.build(lambda _: self.fail("empty index sent to model"))
        self.data.append(sample())
        with self.assertRaises(sync.Pause):
            sync.current_index()
        sync.build(fake_index)
        self.assertNotEqual(sync.directory(sync.current_index()),previous)

    def test_withdrawal_while_building(self):
        def withdraw(files):
            fake_index(files)
            self.data.clear()
        with self.assertRaisesRegex(sync.Pause, "revision_changed"):
            sync.build(withdraw)

    def test_incomplete_build_and_modified_copy(self):
        with self.assertRaisesRegex(sync.Pause, "index_incomplete"):
            sync.build(lambda files: None)
        sync.build(fake_index)
        file, = (sync.directory(self.data)/"sources").glob("*.md")
        file.write_text("changed")
        with self.assertRaises(sync.Pause):
            sync.current_index()

    def test_uncited_model_output_is_not_shown(self):
        for answer in ("不可靠的回答", "不可靠的回答【知識 unknown】"):
            self.assertNotIn("不可靠", attributed(answer,self.data))
        doc = self.data[0]
        self.assertIn(doc["citation"],attributed("內容【知識 "+doc["id"]+"】",self.data))

    def test_no_git_by_default(self):
        sync.build(fake_index)
        with patch.object(sync, "github", side_effect=AssertionError("external write")):
            sync.step()

    def test_mirror_refuses_public_repo(self):
        with patch.object(sync, "installation_token",return_value="test"), patch.object(
            sync, "github", return_value={"id":sync.REPO_ID,"full_name":sync.REPO,"private":False}) as api:
            with self.assertRaisesRegex(sync.Pause,"repo_not_private"):
                sync.mirror(self.data)
            api.assert_called_once_with(sync.REPOS,"test")

    def test_snapshot_not_available_offline(self):
        sync.build(fake_index)
        with patch.object(sync,"erp",side_effect=sync.Pause("network_retry")):
            with self.assertRaisesRegex(sync.Pause,"network_retry"):
                sync.current_index()


class Gate(unittest.TestCase):
    def test_raw_ingestion_and_legacy_publish_refused(self):
        for command in (["ingest.py","--file","unknown.md"],["ingest.py","--module","HR"],
                        ["load_library.py","--send"]):
            r = subprocess.run([sys.executable,"-B",*command],cwd=sync.RAG_DIR,
                               env={"PATH":os.environ["PATH"]},capture_output=True)
            self.assertEqual(r.returncode,2,r.stderr)

    def test_signature_and_nonce(self):
        key="a"*32
        with patch.dict(os.environ,{sync.SIGNING_ENV_NAME:key}), patch.object(sync,"request",return_value={"schema":1,"documents":[]}) as send:
            for _ in range(2):
                self.assertEqual(sync.snapshot(),[])
            first, second = [call.args for call in send.call_args_list]
            url, h, body, method = first
            self.assertEqual((url, method), (sync.SYNC, "POST"))
            self.assertEqual(json.loads(body),{"action":"snapshot"})
            self.assertEqual(h["X-Core-Module"], "knowledgesync")
            self.assertNotEqual(h["X-Core-Nonce"],second[1]["X-Core-Nonce"])
            prefix = (h["X-Core-Timestamp"]+"."+h["X-Core-Nonce"]+".").encode()
            self.assertEqual(h["X-Core-Signature"],hmac.new(key.encode(),prefix+body,hashlib.sha256).hexdigest())


if __name__ == "__main__":
    unittest.main()
