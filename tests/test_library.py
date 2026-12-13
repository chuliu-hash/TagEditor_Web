"""使用隔离数据集验证编辑、打标、恢复、质量报告及导出。"""
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import app
from tageditor.core.annotations import SUFFIX, read_annotation, update_annotation
from tageditor.image import tagger
from tageditor.ops import jobs
from tageditor.translate import prompt_workspace, prompt_tool


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(app.config, UPLOAD_FOLDER=tmp.name, TESTING=True))
        self.enterContext(patch('tageditor.translate.translation._lookup_cn_from_db', return_value={}))
        self.client = app.test_client()
        for n in ('a', 'b'):
            Image.new('RGBA', (64, 32), (255, 80, 0, 64)).save(self.root / (n + '.png'))

    def post(self, url, **data):
        response = self.client.post(url, json=data)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.json

    def last(self):
        return self.client.get('/history').json['items'][0]['id']

    def test_namespaces_and_stale_save(self):
        self.post('/datasets', name='样本')
        self.assertEqual(self.client.get('/catalog?dataset=样本').json['items'], {})
        self.assertEqual(self.client.get('/catalog?dataset=..').status_code, 400)
        old = self.client.get('/get_caption/a.png').json['revision']
        self.post('/annotation/a.png', revision=old, tags=['Cat','cat'], description='text', reviewed=True)
        stale = self.client.post('/annotation/a.png', json=dict(revision=old,tags=[],description='',reviewed=False))
        self.assertEqual(stale.status_code,409)
        self.assertEqual(read_annotation(self.root, 'a')['tags'], ['cat'])
        self.assertEqual(self.client.get('/history?dataset=样本').json['items'], [])
        self.assertEqual(self.client.get('/catalog').json['items']['a.png']['reviewed'], True)

    def test_undo_redo_scope_and_later_changes(self):
        update_annotation(self.root,'a',tags=['cat'])
        original = (self.root/'a.png').read_bytes()
        for bad in (dict(mode='all',images=[]), {}, dict(mode='all',images=['missing.png'])):
            self.assertIn(self.client.post('/clear_all',json=bad).status_code,(400,409))
        self.post('/clear_all',mode='all',images=['a.png'])
        key=self.last()
        self.assertTrue((self.root/'b.png').is_file())
        self.post('/history',id=key,action='undo')
        self.assertEqual((self.root/'a.png').read_bytes(),original)
        self.post('/history',id=key,action='redo')
        self.assertFalse((self.root/'a.png').exists())
        self.post('/history',id=key,action='undo')
        update_annotation(self.root,'a',tags=['dog'])
        self.assertEqual(self.client.post('/history',json=dict(id=key,action='redo')).status_code,409)

    def test_rename_with_outside_collision(self):
        Image.new('RGB',(1,1)).save(self.root/'x-64x32-1.jpg')
        response=self.client.post('/rename_files',json=dict(images=['a.png'],name='x'))
        self.assertEqual(response.status_code,409)
        self.post('/rename_files',images=['a.png'],name='new')
        self.assertTrue((self.root/'new-64x32-1.png').is_file())
        self.post('/history',id=self.last(),action='undo')
        self.assertTrue((self.root/'a.png').is_file())

    def test_bad_metadata_repair_dedup_and_quality(self):
        update_annotation(self.root,'a',tags=['cat','Cat','grass'],description='Here.')
        bad=self.root/('b'+SUFFIX)
        bad.write_text('{"tags":[],"description":"","metadata":null}')
        (self.root/'none.txt').write_text('orphan')
        report=self.client.get('/quality').json
        self.assertEqual(report['exact'],[['a.png','b.png']])
        self.assertEqual(report['orphans'],['none'])
        self.assertEqual(report['issues']['标注损坏'],['b.png'])
        with self.client.get('/thumbnail/a.png') as response:
            self.assertEqual(response.mimetype,'image/webp')
            self.assertTrue(response.data)
        self.post('/repair',images=['a.png','b.png'],action='dedup')
        self.assertEqual(read_annotation(self.root,'a')['tags'],['cat','grass'])
        self.post('/repair',images=['b.png'],action='reset')
        self.assertEqual(read_annotation(self.root,'b')['tags'],[])
        self.post('/history',id=self.last(),action='undo')
        with self.assertRaises(ValueError): read_annotation(self.root,'b')

    def test_direct_download(self):
        update_annotation(self.root,'a',tags=['cat'],description='One.\nTwo.')
        url=self.post('/export_zip',images=['a.png'],format='combined',prepare=True)['download']
        with self.client.get(url) as response:
            with zipfile.ZipFile(io.BytesIO(response.data)) as z:
                self.assertEqual(z.namelist(),['train/a.png','train/a.txt'])
                self.assertEqual(z.read('train/a.txt'),b'cat\nOne. Two.')

    def test_resizing_and_original_recovery(self):
        try:
            import cv2
        except ImportError:
            self.skipTest('需要本地 OpenCV')
        update_annotation(self.root,'a',tags=['cat'],metadata={'reviewed':True})
        before=(self.root/'a.png').read_bytes()
        for mode, size in [('long',32),('short',16),('pixels',512)]:
            self.assertEqual(self.post('/batch_resize',images=['a.png'],mode=mode,size=size)['updated'],1)
            with Image.open(self.root/'a.png') as img: self.assertEqual(img.size,(32,16))
            self.assertFalse(read_annotation(self.root,'a')['metadata']['reviewed'])
            self.post('/history',id=self.last(),action='undo')
            self.assertEqual((self.root/'a.png').read_bytes(),before)
        self.post('/batch_alpha_to_white?target=a.png&color=0000ff')
        with Image.open(self.root/'a.png') as img:
            r, g, b=img.getpixel((0,0))
            self.assertGreater(b,r)

    def wait_for(self,state):
        for _ in range(250):
            job=self.client.get('/jobs').json['job']
            if job['state']==state: return job
            time.sleep(.02)
        self.fail(str(job))

    def test_wd14_all_predictions_and_manual_protection(self):
        labels=Mock()
        labels.iterrows.return_value=list(enumerate([dict(name='cat',category=0),dict(name='blue_sky',category=0),
                                                     dict(name='hero',category=4),dict(name='rating',category=9)]))
        session=Mock()
        session.get_inputs.return_value=[SimpleNamespace(name='image')]
        session.run.return_value=[np.array([[.85,.2,.12,.99]])]
        update_annotation(self.root,'b',tags=['locked'],metadata={'tag_source':'manual'})
        with patch.object(tagger,'wd14_load_model',return_value=dict(session=session,label_df=labels)), \
             patch.object(tagger,'wd14_preprocess_image',return_value=np.zeros((1,3))):
            self.post('/jobs',action='start',kind='wd14',images=['a.png','b.png'],strategy='overwrite',
                      general_threshold=.5,character_threshold=.1)
            status=self.wait_for('complete')
            self.assertEqual(status['failures'],[])
            self.assertEqual(status['skipped'],1)
            self.assertEqual(read_annotation(self.root,'a')['tags'],['cat','hero'])
            self.post('/refilter',images=['a.png'],general_threshold=.15,character_threshold=.5)
            self.assertEqual(read_annotation(self.root,'a')['tags'],['cat','blue sky'])
            self.assertEqual(session.run.call_count,1)
            self.assertEqual(read_annotation(self.root,'b')['tags'],['locked'])

    def test_stale_image_save(self):
        try:
            import cv2
        except ImportError:
            self.skipTest('需要本地 OpenCV')
        version = self.client.get('/image_version/a.png').json['version']
        raw = (self.root/'a.png').read_bytes()
        self.post('/batch_resize', images=['a.png'], mode='long', size=32)
        response = self.client.post('/process_image',data=dict(filename='a.png',version=version,
                                    image=(io.BytesIO(raw),'a.png')))
        self.assertEqual(response.status_code,409)
        with Image.open(self.root/'a.png') as result:
            self.assertEqual(result.size,(32,16))

    def test_adaptive_batch(self):
        session=Mock()
        def run(_, inputs):
            if len(inputs['x'])>1: raise RuntimeError('out of memory')
            return [inputs['x']]
        session.run.side_effect=run
        batch=np.arange(7)
        np.testing.assert_array_equal(tagger._run_batch(session,'x',batch),batch)

    def test_pause_restart_retry(self):
        for i in range(3): (self.root/f'{i}.png').touch()
        entered=threading.Event()
        release=threading.Event()
        def execute(app,dataset,options,kind,names):
            entered.set();release.wait(3)
            return ([dict(item=names[0],error='failed')] if names[0]=='0.png' else []),0
        with patch.object(jobs,'_execute',side_effect=execute):
            job=self.post('/jobs',action='start',kind='caption',images=['0.png','1.png','2.png'])['job']
            self.assertTrue(entered.wait(3))
            self.post('/jobs',action='pause',id=job['id']);release.set()
            self.assertEqual(self.wait_for('paused')['done'],2)
            path=self.root/'.job.json'
            saved=json.loads(path.read_text(encoding='utf8'));saved['state']='running'
            path.write_text(json.dumps(saved),encoding='utf8')
            self.assertEqual(self.client.get('/jobs').json['job']['state'],'paused')
            self.post('/jobs',action='resume',id=job['id'])
            self.assertEqual(len(self.wait_for('complete')['failures']),1)
        with patch.object(jobs,'_execute',return_value=([],0)):
            self.post('/jobs',action='retry',id=job['id'])
            result=self.wait_for('complete')
            self.assertEqual((result['done'],result['failures']),(1,[]))

    def test_import_priority_and_collisions(self):
        response = self.client.post('/upload', data={'files': [
            (io.BytesIO(b'Primary, description.'), 'a.nl.txt'),
            (io.BytesIO('cat， sky\r\nIgnored.'.encode('utf-8-sig')), 'a.txt')]})
        self.assertEqual(response.status_code, 302)
        record = read_annotation(self.root, 'a')
        self.assertEqual(record['tags'], ['cat', 'sky'])
        self.assertEqual(record['description'], 'Primary, description.')
        self.assertEqual(self.client.get('/catalog').json['items']['a.png']['tags'], ['cat', 'sky'])
        duplicate = self.client.post('/upload', data={'files': [
            (io.BytesIO(b'dog'), 'a.txt'), (io.BytesIO(b'fish'), 'A.TXT')]})
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(read_annotation(self.root, 'a'), record)
        for name in ('a.png','a.jpg'):
            r = self.client.post('/upload', data={'files': (io.BytesIO(b'new'), name)})
            self.assertEqual(r.status_code, 409)
        self.assertEqual(self.client.post('/export_zip',json={'format':'nl'}).status_code,400)

    def test_concurrent_saves(self):
        from concurrent.futures import ThreadPoolExecutor
        revision=self.client.get('/get_caption/a.png').json['revision']
        def save(value):
            with app.test_client() as client:
                return client.post('/annotation/a.png',json=dict(revision=revision, tags=[value],
                                    description=value, reviewed=False)).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(save,['one','two'])),[200,409])
        record=read_annotation(self.root,'a')
        self.assertEqual(record['tags'],[record['description']])

    def test_cancel_after_batch(self):
        entered, release = threading.Event(), threading.Event()
        def execute(*args):
            entered.set(); release.wait(3)
            return [],0
        with patch.object(jobs,'_execute',side_effect=execute):
            job=self.post('/jobs',action='start',kind='wd14',images=['a.png'])['job']
            self.assertTrue(entered.wait(3))
            self.post('/jobs',action='cancel',id=job['id'])
            release.set()
            self.assertEqual(self.wait_for('cancelled')['done'],1)

    def test_vlm_uses_tags_and_preserves_manual_description(self):
        update_annotation(self.root,'a',tags=['cat'])
        update_annotation(self.root,'b',description='Manual.',metadata={'description_source':'manual'})
        client=Mock()
        client.chat.completions.create.return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='A cat.'))])
        cfg=dict(api_url='local',api_key='test',model='stub',thinking='off',max_tokens=256)
        with patch.dict(sys.modules,openai=SimpleNamespace(OpenAI=Mock(return_value=client))), \
             patch.object(tagger,'get_vision_config',return_value=cfg), \
             patch.object(tagger,'get_prompt',return_value='describe'), \
             patch.object(tagger,'log_llm_usage'):
            self.post('/jobs',kind='caption',action='start',strategy='overwrite',images=['a.png','b.png'])
            job=self.wait_for('complete')
            self.assertEqual(job['failures'],[])
            self.assertEqual(job['skipped'],1)
            self.assertIn('cat',client.chat.completions.create.call_args.kwargs['messages'][1]['content'][1]['text'])
            self.assertEqual(read_annotation(self.root,'a')['description'],'A cat.')
            self.assertEqual(read_annotation(self.root,'b')['description'],'Manual.')

    def test_prompt_restore(self):
        with patch.object(prompt_workspace,'session_dir',return_value=str(self.root)):
            for name in ('first','second'):
                prompt_tool._save_result_to_session('test',name,'change',{'caption':name,'diff':[]})
            self.post('/prompt_sessions/test/restore',index=0)
            result=prompt_workspace.read_session('test')
            self.assertEqual(result['prompt'],'first')
            self.assertEqual(result['versions'][-1]['result']['caption'],'second')


if __name__=='__main__':
    unittest.main()
