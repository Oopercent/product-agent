"""Parse_error не останавливает следующие группы; ручной повтор строго один."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wikicore.areas.conversion.conversiongraphics import finalize_graphics
from wikicore.base.fsutil import sha256_file


class Tests(unittest.TestCase):
    def test_continue_and_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);work=root/'work';work.mkdir();source=root/'book.pdf';source.write_bytes(b'pdf')
            assets=[]
            for i in range(1,7):
                image=work/f'{i}.png';image.write_bytes(bytes([i]))
                assets.append({'id':f'pdf-{i}','page':i,'image':str(image),'image_sha256':sha256_file(image),
                               'text':'English page','values_absent':False})
            (work/'assets-response.json').write_text(json.dumps({'status':'completed','assets':assets}),encoding='utf-8')
            (work/'converted.md').write_text('---\noriginal_file: book.pdf\n---\n'+''.join(f'## Страница {i}\n\nText\n' for i in range(1,7)),encoding='utf-8')
            calls=[]
            def request(scope,items,model,**kwargs):
                path=scope/'result.json'
                if path.exists():
                    return json.loads(path.read_text())
                calls.append(([i['id'] for i in items],scope.name))
                if items[0]['id']=='pdf-1' and scope.name=='initial':
                    result={'status':'parse_error','diagnostics':{'http_status':200},'reason':'too long'}
                else:
                    result={'status':'completed','checks':[{'id':i['id'],'description':{'kind':'none','topic':[],'structure':[],'pattern':[]},'insertable':True} for i in items]}
                scope.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(result));return result
            context=SimpleNamespace(vault=SimpleNamespace(root=root))
            with patch('wikicore.areas.conversion.conversiongraphics.subprocess.run',return_value=SimpleNamespace(returncode=0)),patch('wikicore.areas.conversion.conversiongraphics.request_batch',side_effect=request),patch.dict('os.environ',{'ROUTERAI_API_KEY':'fake'}):
                first=finalize_graphics(context,source,work,{'python':'test'},'auto')
                self.assertEqual(first['status'],'completed_with_failures')
                self.assertEqual(first['failed_groups'][0]['pages'],[1,2,3])
                self.assertEqual(len(calls),2)
                second=finalize_graphics(context,source,work,{'python':'test'},'auto',retry_failed=True)
                self.assertEqual(second['status'],'completed')
                self.assertEqual(len(calls),3)
                self.assertEqual(calls[-1][1],'manual-1')


if __name__=='__main__':
    unittest.main()
