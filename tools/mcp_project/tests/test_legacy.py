"""Compatibility fixtures for saved technical records."""
import json
import tempfile
from pathlib import Path
from wikicore.areas.wiki import wikilog
from wikicore.formats import taskmodel, ledger
from wikicore.areas.conversion import graphicsblocks
from wikicore.base.fsutil import sha256_bytes
from wikicore.areas.web.web_record_store import SOURCES_BLOCK_RE

old = "<!-- wikillm:server -->"
card = taskmodel.Card("# План\n\n## Архив задачи (wikillm)\n\n" + old + "\n\x60\x60\x60json\n{}\n\x60\x60\x60\n")
revised = taskmodel.Card(card.with_server(taskmodel.SEC_ARCHIVE, {"n": 2}))
assert revised.plan_sha256 == card.plan_sha256
assert old in revised.text and "(wikillm)" in revised.text
mixed = taskmodel.Card(revised.with_server(taskmodel.SEC_CONFIRM, [{"kind": "test"}]))
assert mixed.confirmations and mixed.server(taskmodel.SEC_ARCHIVE)["n"] == 2
assert "product-agent:server" in mixed.text and mixed.plan_sha256 == card.plan_sha256

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "log.md"
    wikilog.append_records(path, ledger.LogState(), [{"type": "first"}])
    path.write_bytes(path.read_bytes().replace(b"product-agent-record", b"wikillm-record"))
    wikilog.append_records(path, ledger.parse_log(path), [{"type": "second"}])
    parsed = ledger.parse_log(path)
    assert parsed.ok and len(parsed.records) == 2

def block(text):
    meta = json.dumps(dict(id="1", content_sha256=sha256_bytes(text.encode())))
    return "<!-- product-agent-graphics-begin " + meta + " -->\n" + text + "<!-- product-agent-graphics-end -->"

prior = block("abc\n").replace("product-agent", "wikillm")
changed = graphicsblocks.replace_blocks(prior, {"1": block("new\n")})
assert "wikillm-graphics" in changed and not graphicsblocks.edited_blocks(changed)
assert len(SOURCES_BLOCK_RE.findall("\x60\x60\x60wikillm-sources\n{}\n\x60\x60\x60\n\x60\x60\x60product-agent-sources\n{}\n\x60\x60\x60")) == 2

from wikicore.areas.web.web_record_store import parse_sources_block
data, error = parse_sources_block('\x60\x60\x60wikillm-sources\n[{"n":1,"material_type":"article"}]\n\x60\x60\x60\n'
                                  '\x60\x60\x60product-agent-sources\n[{"n":2,"material_type":"article"}]\n\x60\x60\x60')
assert error is None and set(data) == {1, 2}
