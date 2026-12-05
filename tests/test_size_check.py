import http.client, json, os, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import converter

DOTS_PER_MM = 203 / 25.4


def longest_run(values):
    best = run = 0
    for v in values:
        run = run + 1 if v else 0; best = max(best, run)
    return best


class SizeCheckSheetTests(unittest.TestCase):
    def prepared(self, **settings):
        with tempfile.TemporaryDirectory() as folder:
            pdf = Path(folder) / 'check.pdf'; converter.size_check_pdf(pdf)
            original = converter.render_page(pdf, 1, folder)
            return converter.prepare_image(original, converter.Settings.parse({'mode': 'threshold', 'size': 'actual', **settings}, 1))

    def test_the_two_lines_are_170_and_180_mm(self):
        mono, meta = self.prepared()
        self.assertTrue(meta['actual_size']); self.assertEqual(meta['orientation'], 'portrait')
        page = mono.convert('L'); w, h = page.size; px = page.load()
        across = max(longest_run(px[x, y] < 128 for x in range(w)) for y in range(h))
        along = max(longest_run(px[x, y] < 128 for y in range(h)) for x in range(w))
        # Each line runs from the centre of its first mark to the centre of its last: plus half a 0.4 mm mark each end.
        self.assertLessEqual(abs(across - 170.4 * DOTS_PER_MM), 5, across)
        self.assertLessEqual(abs(along - 180 * DOTS_PER_MM), 5, along)

    def test_it_stays_actual_size_with_the_standard_and_a_stronger_correction(self):
        for correction in (converter.STANDARD_CORRECTION, {'across': 0.9, 'along': 0.8}):
            _, meta = self.prepared(**correction)
            self.assertTrue(meta['actual_size'], correction); self.assertEqual(meta['warnings'], [])

    def test_standard_correction_comes_from_the_driver_and_our_printer(self):
        self.assertAlmostEqual(converter.STANDARD_CORRECTION['across'], 1599 / 1678, places=3)
        self.assertEqual(converter.SIZE_CHECK, {'across': 170, 'along': 180})


class SizeCorrectionServerTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'HOME': self.home.name}); self.env.start()
        self.start()

    def start(self):
        from app import LocalServer
        self.server = LocalServer(('127.0.0.1', 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        status, headers, _ = self.request('GET', '/')
        self.headers = {'Cookie': headers['Set-Cookie'].split(';', 1)[0], 'X-Thermal-Token': self.server.token}

    def stop(self):
        self.server.shutdown(); self.thread.join(); self.server.server_close()

    def tearDown(self):
        self.stop(); self.env.stop(); self.home.cleanup()

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=60)
        c.request(method, path, body, headers or {}); r = c.getresponse(); data = r.read(); c.close()
        return r.status, dict(r.getheaders()), data

    def correction(self):
        status, _, body = self.request('GET', '/api/size-correction', headers=self.headers)
        self.assertEqual(status, 200); return json.loads(body)

    def test_standard_until_saved_then_kept_on_the_pi(self):
        first = self.correction()
        self.assertFalse(first['saved']); self.assertEqual((first['across'], first['along']), (converter.STANDARD_CORRECTION['across'], 0.88))
        status, _, body = self.request('POST', '/api/size-correction', json.dumps({'across': 0.951, 'along': 0.93}), self.headers)
        self.assertEqual(status, 200, body); self.assertTrue(json.loads(body)['saved'])
        self.assertTrue((Path(self.home.name) / '.config/thermal-prep/size-correction.json').exists())
        self.stop(); self.start()   # the app restarts (for example after an update)
        again = self.correction(); self.assertTrue(again['saved']); self.assertEqual((again['across'], again['along']), (0.951, 0.93))
        status, _, body = self.request('POST', '/api/size-correction', json.dumps({'reset': True}), self.headers)
        self.assertFalse(json.loads(body)['saved']); self.assertEqual(self.correction()['along'], 0.88)

    def test_rejects_nonsense_and_requires_the_app_token(self):
        for bad in ({'across': 2, 'along': 1}, {'across': 'x', 'along': 1}, {'across': 1}, []):
            status, _, _ = self.request('POST', '/api/size-correction', json.dumps(bad), self.headers)
            self.assertEqual(status, 400, bad)
        status, _, _ = self.request('POST', '/api/size-correction', json.dumps({'across': 1, 'along': 1}), {})
        self.assertEqual(status, 403)
        status, _, _ = self.request('GET', '/api/size-correction')
        self.assertEqual(status, 403)

    def test_size_check_sheet_opens_like_a_document(self):
        status, _, body = self.request('POST', '/api/size-check', b'', self.headers)
        self.assertEqual(status, 200, body); job = json.loads(body)
        self.assertEqual((job['name'], job['pages'], job['kind']), ('Size check sheet.pdf', 1, 'pdf'))
        status, _, body = self.request('POST', '/api/convert', json.dumps({'id': job['id'], 'settings': {'size': 'actual', 'mode': 'threshold', **converter.STANDARD_CORRECTION}}), self.headers)
        self.assertEqual(status, 200, body); self.assertTrue(json.loads(body)['actual_size'])


if __name__ == '__main__':
    unittest.main()
