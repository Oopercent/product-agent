"""Проверка полей conversion без запуска программ и изменения рабочего YAML."""
import os
import sys
import unittest
from unittest.mock import patch
from wikicore.base.conversionconfig import parse_conversion
from wikicore.base.config import ConfigError


class Tests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(parse_conversion(None),{})
        value=parse_conversion({})
        self.assertEqual(value['graphics']['batch_size'],3)
        self.assertEqual(value['python'], sys.executable)

    def test_explicit_pandoc(self):
        with patch.dict(os.environ, AGENT_PANDOC=sys.executable), patch('shutil.which') as lookup:
            self.assertEqual(parse_conversion({})['pandoc'], sys.executable)
            lookup.assert_not_called()
        with patch.dict(os.environ, AGENT_PANDOC='relative/pandoc.exe'):
            with self.assertRaisesRegex(ConfigError, 'AGENT_PANDOC'):
                parse_conversion({})

    def test_no_implicit_pandoc(self):
        with patch.dict(os.environ, AGENT_PANDOC=''), patch('shutil.which') as lookup:
            lookup.return_value = sys.executable
            self.assertEqual(parse_conversion({})['pandoc'], '')
            lookup.assert_not_called()
            lookup.return_value = None
            self.assertEqual(parse_conversion({})['pandoc'], '')

    def test_unknown(self):
        with self.assertRaises(ConfigError):
            parse_conversion({'unknown':True})
    def test_large_batch(self):
        with self.assertRaises(ConfigError):
            parse_conversion({'graphics':{'batch_size':4}})


if __name__=='__main__':
    unittest.main()
