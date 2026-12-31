"""Диагностика, ограничение запроса и фильтр пересказа без API."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wikicore.areas.conversion.graphicsrequest import request_batch
from wikicore.formats.graphicsdiagnostics import repetition_score,safe_error


class Tests(unittest.TestCase):
    def test_repetition(self):
        text='The columns show distinct categories grouped by product type'
        self.assertEqual(repetition_score(text,text),1)
        self.assertEqual(repetition_score('Different layout and visual connections',text),0)

    def test_error_diagnostics(self):
        def post(*args,**kwargs):
            return SimpleNamespace(status_code=429,text='Bearer synthetic-secret rate limit')
        with tempfile.TemporaryDirectory() as tmp,patch.dict('os.environ',{'ROUTERAI_API_KEY':'synthetic-secret'}):
            result=request_batch(tmp,[{'id':'a','text':'English text','data':b'image'}],'test',post=post)
            self.assertEqual(result['status'],'not_processed')
            self.assertEqual(result['diagnostics']['http_status'],429)
            self.assertNotIn('synthetic-secret',json.dumps(result))
            self.assertGreater(result['diagnostics']['request_bytes'],0)
            self.assertEqual(result['diagnostics']['image_count'],1)

    def test_read_error_text(self):
        import httpx
        def post(*args,**kwargs):
            try:
                raise ConnectionResetError(10054,'connection closed by remote host synthetic-secret')
            except ConnectionResetError as exc:
                raise httpx.ReadError('read failed') from exc
        with tempfile.TemporaryDirectory() as tmp,patch.dict('os.environ',{'ROUTERAI_API_KEY':'synthetic-secret'}):
            result=request_batch(tmp,[{'id':'a','text':'English text','data':b'image'}],'test',post=post)
            self.assertEqual(result['status'],'unknown')
            self.assertEqual(result['reason'],'ReadError')
            self.assertIn('ConnectionResetError',result['diagnostics']['error_text'])
            self.assertIn('closed by remote host',result['diagnostics']['error_text'])
            self.assertNotIn('synthetic-secret',json.dumps(result))

    def test_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            result=request_batch(tmp,[{'id':'a','text':'English','data':b'x'*100}],'test',
                                 options={'max_request_bytes':10},post=lambda:None)
            self.assertEqual(result['status'],'request_too_large')
            self.assertFalse((Path(tmp)/'intent.json').exists())


if __name__=='__main__':
    unittest.main()
