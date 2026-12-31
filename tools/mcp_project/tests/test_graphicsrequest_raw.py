"""Сырой ответ ошибки разбора, секреты и отсутствие повтора: только заглушка."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wikicore.areas.conversion.graphicsrequest import request_batch


class Tests(unittest.TestCase):
    def test_parse_error_record(self):
        calls=[]
        def post(*args,**kwargs):
            calls.append(1)
            return SimpleNamespace(status_code=200,text='response',json=lambda:{
                'choices':[{'finish_reason':'stop','message':{'content':'bad synthetic-secret JSON'}}],
                'usage':{'prompt_tokens':3}})
        with tempfile.TemporaryDirectory() as tmp,patch.dict('os.environ',{'ROUTERAI_API_KEY':'synthetic-secret'}):
            items=[{'id':'a','text':'English text','data':b'image'}]
            result=request_batch(tmp,items,'model',post=post)
            self.assertEqual(result['status'],'parse_error')
            self.assertEqual(result['processing_outcome'],'processed_not_accepted')
            self.assertIn('GraphicsParseError:',result['reason'])
            self.assertNotIn('synthetic-secret',result['raw_response'])
            self.assertIn('bad',result['raw_response'])
            request_batch(tmp,items,'model',post=post)
            self.assertEqual(len(calls),1)

    def test_batch_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                request_batch(tmp,[{}]*4,'model')


if __name__=='__main__':
    unittest.main()
