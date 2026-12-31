"""Сводка смешанных моделей не меняет тело и пользовательские поля."""
import sys
import unittest
from pathlib import Path
from wikicore.areas.conversion.graphicssummary import update_graphics_summary
from wikicore.areas.conversion.graphicsblocks import make_block


class Tests(unittest.TestCase):
    def test_body(self):
        check={'description':{'kind':'diagram','topic':['Test'],'structure':[],'pattern':[]},'insertable':True}
        body='manual outside\n'+make_block('a',check,'one')+'more manual\n'+make_block('b',check,'two')
        before='---\noriginal_file: book.pdf\ngraphics_model: old\n---\n'+body
        after=update_graphics_summary(before)
        self.assertEqual(after.split('\n---\n',1)[1],body)
        self.assertIn('original_file: book.pdf',after)
        self.assertIn('"model": "one"',after)
        self.assertIn('"model": "two"',after)


if __name__=='__main__':
    unittest.main()
