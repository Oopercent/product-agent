"""Маркированные описания: только блоки, защита ручных изменений по SHA."""
import json
import re
from wikicore.base.fsutil import sha256_bytes
from wikicore.formats.graphicsenrichment import PROMPT_VERSION, enrichment_markdown

from wikicore.base.legacy import NAMES
LABEL = "(?:" + "|".join(NAMES) + ")"
BLOCK=re.compile(r'<!-- '+LABEL+r'-graphics-begin (\{[^\n]+\}) -->\n(.*?)<!-- '+LABEL+r'-graphics-end -->',re.S)


def make_block(identity,checked,model,*,values_absent=False):
    text=enrichment_markdown(checked,values_absent=values_absent)
    if not text:
        return ''
    meta={'id':identity,'model':model,'prompt_version':PROMPT_VERSION,
          'content_sha256':sha256_bytes(text.encode())}
    return '<!-- product-agent-graphics-begin '+json.dumps(meta,ensure_ascii=False,separators=(',',':'))+' -->\n'+text+'<!-- product-agent-graphics-end -->\n'


def edited_blocks(markdown):
    edited=[]
    for match in BLOCK.finditer(markdown):
        meta=json.loads(match.group(1))
        if sha256_bytes(match.group(2).encode())!=meta['content_sha256']:
            edited.append(meta['id'])
    return edited


def replace_blocks(markdown,replacements,*,confirmed_ids=()):
    edited=edited_blocks(markdown)
    if any(identity in replacements and identity not in confirmed_ids for identity in edited):
        raise ValueError('ручные правки внутри блоков: '+', '.join(edited))
    seen=set()
    def replace(match):
        identity=json.loads(match.group(1))['id']
        if identity in seen:
            raise ValueError('повтор идентификатора блока')
        seen.add(identity)
        block = replacements.get(identity,match.group())
        if match.group().startswith("<!-- " + NAMES[1] + "-"):
            for side in ("begin", "end"):
                block = block.replace("<!-- product-agent-graphics-" + side,
                                      "<!-- " + NAMES[1] + "-graphics-" + side)
        return block
    return BLOCK.sub(replace,markdown)
