"""Offline pipe between the signed ERP edge and an isolated index. No external network."""
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import knowledge_sync as sync
from test_knowledge_sync import fake_index
from query import attributed, EXTRACT


def exchange(url, headers, body, method):
    assert url == sync.SYNC and method == "POST"
    print(json.dumps({"body":body.decode(), "headers":headers}))
    return json.loads(input())


sync.request = exchange
with tempfile.TemporaryDirectory() as tmp:
    sync.RAG_DIR = Path(tmp).resolve()/"RAG"
    sync.ROOT = sync.RAG_DIR/"rag_storage/governed"
    for command in sys.stdin:
        assert command.strip() == "refresh"
        sync.build(fake_index)
        try:
            docs = sync.current_index()
        except sync.Pause as e:
            if str(e) != "no_current_index":
                raise
            docs = []
        for doc in docs:
            # A valid id alone cannot support a fabricated rule. Verify this on
            # the exact ERP-rendered snapshot, including its multiple sources.
            reply = attributed("合成錯誤金額 98765 元。【知識 " + doc["id"] + "】", [doc], "怎麼辦理？")
            assert reply.startswith(EXTRACT)
            assert doc["citation"] in reply
            assert "合成錯誤金額 98765 元" not in reply and "適用資訊｜" not in reply
        print(json.dumps({"docs":docs}))
