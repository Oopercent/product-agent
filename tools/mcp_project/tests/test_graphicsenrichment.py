"""Числовой фильтр, схема обогащения, язык и дубли: без API."""
import json
import sys
import unittest
from pathlib import Path
from wikicore.formats.graphicsenrichment import check_enrichment, parse_enrichments, language_of, enrichment_markdown


def entry(lines):
    return {'id':'a','kind':'chart','topic':[],'structure':lines,'pattern':[]}


class Tests(unittest.TestCase):
    def test_numbers(self):
        checked=check_enrichment(entry(['Rate 11% and 99%']), 'Rate 11%')
        self.assertEqual(checked['removed_number_count'],1)
        self.assertFalse(checked['unreliable'])
        self.assertNotIn('99%',checked['description']['structure'][0])
        checked=check_enrichment(entry(['Rate 98% and 99%']), 'Rate 11%')
        self.assertTrue(checked['unreliable'])
        self.assertEqual(enrichment_markdown(checked),'')

    def test_table_numbers_forbidden(self):
        value = entry(['Rate 11%'])
        value['kind'] = 'table'
        checked = check_enrichment(value, 'Rate 11%')
        self.assertEqual(checked['removed_number_count'], 1)
        self.assertTrue(checked['unreliable'])

    def test_sign_unit(self):
        checked=check_enrichment(entry(['Rate -11%']), 'Rate 11%')
        self.assertEqual(checked['removed_number_count'],1)

    def test_duplicates_language(self):
        value=entry(['Столбцы обозначают категории'])
        value['pattern']=['Столбцы обозначают категории.']
        checked=check_enrichment(value,'Русский текст страницы')
        self.assertEqual(len(checked['duplicates']),1)
        self.assertTrue(checked['language_ok'])
        self.assertFalse(check_enrichment(value,'English page')['language_ok'])

    def test_parser(self):
        raw='```json\n'+json.dumps({'descriptions':[entry(['Columns denote categories'])]})+'\n```'
        self.assertEqual(parse_enrichments(raw,['a'])[0]['structure'],['Columns denote categories'])
        self.assertEqual(language_of('English page'),'en')
        self.assertEqual(language_of('Текст страницы'),'ru')


if __name__=='__main__':
    unittest.main()
