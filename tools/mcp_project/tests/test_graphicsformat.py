"""Лимиты, none, JSON fence и целостное соответствие пачки id."""
import json
import sys
import unittest
from pathlib import Path
from wikicore.formats.graphicsformat import parse_descriptions, description_markdown, GraphicsParseError


def entry(kind='diagram', identity='a'):
    return {'id':identity,'kind':kind,'elements':[] if kind=='none' else ['Visible label'],
            'relations':[],'values':[],'explicit_conclusions':[],'truncated':False}


class Tests(unittest.TestCase):
    def test_fence_none(self):
        raw='```json\n'+json.dumps({'descriptions':[entry('none')]})+'\n```'
        parsed=parse_descriptions(raw,['a'])
        self.assertEqual(description_markdown(parsed[0]),'')

    def test_limits(self):
        value=entry('table');value['elements']=['x'*2000]
        parse_descriptions(json.dumps({'descriptions':[value]}),['a'])
        value['kind']='diagram'
        with self.assertRaises(GraphicsParseError):
            parse_descriptions(json.dumps({'descriptions':[value]}),['a'])

    def test_entire_batch(self):
        for records in ([entry(),entry()], [entry()], [entry(),entry(identity='c')]):
            with self.subTest(records=records), self.assertRaises(GraphicsParseError):
                parse_descriptions(json.dumps({'descriptions':records}),['a','b'])

    def test_empty_invalid(self):
        for raw in ('','{}','not json'):
            with self.subTest(raw=raw),self.assertRaises(GraphicsParseError):
                parse_descriptions(raw,['a'])

    def test_valid_render(self):
        parsed=parse_descriptions(json.dumps({'descriptions':[entry()]}),['a'])
        self.assertIn('Модельная интерпретация',description_markdown(parsed[0]))


if __name__=='__main__':
    unittest.main()
