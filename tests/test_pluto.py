"""ADALM-Pluto: recognising model and firmware, and the flashing steps, without a Pluto or a real eject."""
import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'webapp'))
import app as web
import pluto

# The table of the info.html both firmwares write (template /www/index.html, values filled in at boot)
INFO = ('<title>ADALM-PLUTO On-board documentation</title><table> <thead> <tr> <th>Model</th> <th>{model}</th> </tr> </thead>'
        ' <tbody> <tr> <td>Serial</td> <td>{serial}</td> </tr> <tr> <td>Build</td> <td>{build}</td> </tr> </tbody></table>')
REV_C = 'Analog Devices PlutoSDR Rev.C (Z7010-AD9363A)'
CONFIG = '[NETWORK]\nhostname = pluto\nipaddr = 192.168.2.1\nipaddr_host = 192.168.2.10\nnetmask = 255.255.255.0\n'


def frm(body=b'x' * 4096):
    return body + hashlib.md5(body).hexdigest().encode() + b'\n'


def drive(root, model=REV_C, build='v0.40', serial='104473abc'):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'info.html').write_text(INFO.format(model=model, serial=serial, build=build), encoding='utf-8')
    (root / 'config.txt').write_text(CONFIG, encoding='utf-8')
    return str(root)


class Recognise(unittest.TestCase):
    def test_info_table(self):
        info = pluto.parse_info(INFO.format(model=REV_C, serial='1044', build='0.5.16.7'))
        self.assertEqual(info, {'model': REV_C, 'serial': '1044', 'build': '0.5.16.7'})

    def test_firmware_kinds(self):
        for build, kind in (('v0.40', 'adi'), ('v0.38', 'adi'), ('0.5.16.7', 'plutodvb2'), ('0.6.0', 'plutodvb2'),
                            ('tezuka-v0.3.24', 'tezuka'), ('0303', 'unknown'), ('', 'unknown')):
            with self.subTest(build=build):
                self.assertEqual(pluto.firmware_kind(build), kind)

    def test_only_a_genuine_pluto(self):
        for model in (REV_C, 'Analog Devices PlutoSDR Rev.B (Z7010-AD9363)', 'Analog Devices PlutoSDR Rev.C (Z7010-AD9364)'):
            self.assertTrue(pluto.GENUINE.fullmatch(model), model)
        for model in ('Pluto+ (Z7010-AD9363A)', 'LibreSDR Rev.5 (Z7020-AD9363A)', 'ANTSDR E200', ''):
            self.assertFalse(pluto.GENUINE.fullmatch(model), model)

    def test_ip_from_config(self):
        self.assertEqual(pluto.parse_ip(CONFIG.replace('192.168.2.1\n', '192.168.5.1\n')), '192.168.5.1')
        self.assertEqual(pluto.parse_ip(''), '192.168.2.1')

    def test_find_and_describe(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = drive(Path(tmp) / 'E', build='0.5.16.7')
            (Path(tmp) / 'F').mkdir()                                  # another drive: no info.html
            (Path(tmp) / 'G').mkdir()
            (Path(tmp) / 'G' / 'info.html').write_text('<title>something else</title>')
            with patch.object(pluto, '_mqtt_up', return_value=True):
                found = pluto.find([a, str(Path(tmp) / 'F'), str(Path(tmp) / 'G')])
        self.assertEqual(len(found), 1)
        p = found[0]
        self.assertEqual((p['kind'], p['datv_tx'], p['genuine'], p['ip'], p['mqtt']), ('plutodvb2', True, True, '192.168.2.1', True))

    def test_clone_is_not_flashable(self):
        p = pluto.describe('E:\\', INFO.format(model='Pluto+ (Z7010-AD9363A)', serial='1', build='v0.38'), CONFIG, False)
        self.assertFalse(p['flashable'])
        self.assertIn('genuine', p['why_not'])


class FirmwareFiles(unittest.TestCase):
    def test_frm_checksum(self):
        good = frm()
        self.assertTrue(pluto.check_frm(good))
        self.assertFalse(pluto.check_frm(good[:-34] + b'y' + good[-33:]))
        self.assertFalse(pluto.check_frm(b'short'))

    def fake(self, data, frm_bytes):
        fw = {'label': 'Test 1.0', 'build': '1.0', 'url': 'https://example.invalid/test-fw.zip',
              'zip_sha256': hashlib.sha256(data).hexdigest(), 'frm_sha256': hashlib.sha256(frm_bytes).hexdigest()}
        class Response(io.BytesIO):
            headers = {'Content-Length': str(len(data))}
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return fw, (lambda url, timeout=0: Response(data))

    def zipped(self, frm_bytes):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('pluto.frm', frm_bytes)
        return buf.getvalue()

    def test_fetch_verifies_and_caches(self):
        good = frm()
        data = self.zipped(good)
        fw, opener = self.fake(data, good)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(pluto.FIRMWARES, {'test': fw}), \
             patch.object(pluto, 'CACHE', Path(tmp)):
            self.assertEqual(pluto.fetch('test', opener=opener), good)
            self.assertTrue((Path(tmp) / 'test-fw.zip').is_file())
            self.assertEqual(pluto.fetch('test', opener=lambda *a, **k: self.fail('downloaded twice')), good)

    def test_fetch_refuses_a_wrong_download(self):
        good = frm()
        fw, opener = self.fake(self.zipped(good), good)
        fw['zip_sha256'] = '0' * 64
        with tempfile.TemporaryDirectory() as tmp, patch.dict(pluto.FIRMWARES, {'test': fw}), \
             patch.object(pluto, 'CACHE', Path(tmp)):
            with self.assertRaises(ValueError):
                pluto.fetch('test', opener=opener)
            self.assertEqual(list(Path(tmp).iterdir()), [])                  # nothing kept


class Flashing(unittest.TestCase):
    def setUp(self):
        pluto.flash.update(state='idle', error='', message='', percent=0)
        self.addCleanup(pluto.flash.update, state='idle', error='', message='', percent=0)

    def run_flash(self, before_build, after_build, kind='adi'):
        """Flash with a temporary folder as the Pluto drive. The finder sees the old Pluto, then nothing (ejected,
        writing), then the Pluto with after_build. Returns (final state, ejected drives, finder calls, the drive)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = drive(Path(tmp.name) / 'E', build=before_build)
        ejected, calls = [], []
        def finder(mqtt_check=False):
            calls.append(1)
            if not ejected:
                return pluto.find([root], mqtt_check=False)
            if len(calls) < 6:
                return []
            drive(root, build=after_build)
            return pluto.find([root], mqtt_check=False)
        good = frm()
        threads = []
        with patch.object(pluto.threading, 'Thread', side_effect=lambda target, args, daemon: threads.append((target, args)) or
                          type('T', (), {'start': lambda self: None})()):
            pluto.start(kind, root, finder=finder, fetcher=lambda k, progress: good, ejector=ejected.append, wait=lambda s: None)
        target, args = threads[0]
        target(*args)
        self.assertEqual((Path(root) / 'pluto.frm').read_bytes(), good)
        return pluto.snapshot(), ejected, calls, root

    def test_flash_to_the_end(self):
        state, ejected, calls, root = self.run_flash('0.5.16.7', 'v0.40')
        self.assertEqual(state['state'], 'done', state)
        self.assertEqual(ejected, [root])

    def test_same_version_waits_until_the_pluto_went_away(self):
        state, ejected, calls, root = self.run_flash('v0.40', 'v0.40')
        self.assertEqual(state['state'], 'done', state)
        self.assertGreaterEqual(len(calls), 6)                               # not "done" before the reboot

    def test_update_that_did_not_take(self):
        state, *_ = self.run_flash('0.5.16.7', '0.5.16.7')
        self.assertEqual(state['state'], 'error')
        self.assertIn('did not take', state['error'])

    def test_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone = drive(Path(tmp) / 'E', model='LibreSDR Rev.5 (Z7020-AD9363A)')
            finder = lambda mqtt_check=False: pluto.find([clone], mqtt_check=False)
            with self.assertRaises(ValueError):
                pluto.start('adi', clone, finder=finder)
            with self.assertRaises(ValueError):
                pluto.start('nonsense', clone, finder=finder)
            with self.assertRaises(ValueError):
                pluto.start('adi', 'Z:\\', finder=finder)
            self.assertFalse((Path(clone) / 'pluto.frm').exists())
        self.assertEqual(pluto.snapshot()['state'], 'idle')

    def test_api(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(web, 'CONFIG', Path(tmp) / 'config.json'):
            client = web.app.test_client()
            p = pluto.describe('E:\\', INFO.format(model=REV_C, serial='1', build='v0.40'), CONFIG, False)
            with patch.object(pluto, 'find', return_value=[p]):
                r = client.get('/api/pluto').json
            self.assertEqual(r['plutos'][0]['kind'], 'adi')
            self.assertIn('plutodvb2', r['firmwares'])
            with patch.object(pluto, 'find', return_value=[]):
                self.assertEqual(client.post('/api/pluto/flash', json={'firmware': 'adi', 'drive': 'E:\\'}).status_code, 400)
            page = client.get('/setup').get_data(as_text=True)
            self.assertIn('data-fw="plutodvb2"', page)


if __name__ == '__main__':
    unittest.main()
