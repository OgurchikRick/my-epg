import gzip
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET
from merge_epg import build

NOW = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)

def feed(entries):
    root = ET.Element('tv')
    for cid, title in entries:
        c = ET.SubElement(root, 'channel', id=cid)
        ET.SubElement(c, 'display-name').text = title
    for cid, title in entries:
        p = ET.SubElement(root, 'programme', channel=cid, start='20261215110000 +0000', stop='20261215120000 +0000')
        ET.SubElement(p, 'title').text = title
    return ET.tostring(root, encoding='utf-8')

class MergerTests(unittest.TestCase):
    def test_merge_and_failure_preserves_output(self):
        payloads = {'https://primary': gzip.compress(feed([('1','Primary'),('unused','Not requested')])),
                    'https://secondary': feed([('foreign1','Conflict'),('foreign2','Mapped'),('3','Unmapped')])}
        config = {'sources': [{'name':'primary','url':'https://primary','match_same_ids':True,'required_matches':True},
                              {'name':'secondary','url':'https://secondary','id_map':{'foreign1':'1','foreign2':'2'}}]}
        def fake_download(url, path):
            path.write_bytes(payloads[url])
        with tempfile.TemporaryDirectory() as tmp, patch('merge_epg.download', fake_download):
            out = Path(tmp)
            chosen = build(config, {'1','2','3'}, out, NOW)
            self.assertEqual(set(chosen), {'1','2'})
            archive = out / 'merged_epg.xml.gz'
            before = archive.read_bytes()
            root = ET.fromstring(gzip.decompress(before))
            self.assertEqual([e.get('id') for e in root.findall('channel')], ['1','2'])
            self.assertEqual([e.findtext('title') for e in root.findall('programme')], ['Primary','Mapped'])
            del payloads['https://secondary']
            with self.assertRaises(RuntimeError):
                build(config, {'1','2','3'}, out, NOW)
            self.assertEqual(archive.read_bytes(), before)
    def test_fallback(self):
        config = {'sources':[{'name':'primary','url':'https://fail','fallback_urls':['https://backup'],'match_same_ids':True,'required_matches':True}]}
        def fake_download(url,path):
            if url.endswith('fail'): raise OSError('network')
            path.write_bytes(feed([('1','Backup')]))
        with tempfile.TemporaryDirectory() as tmp, patch('merge_epg.download', fake_download):
            self.assertIn('1', build(config, {'1'}, Path(tmp), NOW))

if __name__ == '__main__':
    unittest.main()
