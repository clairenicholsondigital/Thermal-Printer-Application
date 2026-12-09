"""1.6.0 Actual-size robustness: read-back of the final job, top layout, measuring scales,
PDF unit checks, the persistent print journal and recorded measurements. No printer needed.

Set THERMAL_F11_VENDOR_DIR (extracted Rongta_Portable_Printer_Linux_Driver) to also run the
official filters; THERMAL_F11_LD_LIBRARY_PATH if its CUPS libraries are not installed;
THERMAL_F11_QEMU and THERMAL_F11_ARM_SYSROOT to run the Pi filter as well.
"""
import io
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import threading
import unittest
import zlib
from dataclasses import replace
from unittest.mock import patch

from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import FloatObject, NameObject
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

import converter
import printer_driver
from bluetooth_link import PrinterError
from printer_driver import F11Actual, F11Job, commanded_geometry, packet
from printer_service import DEFAULTS, JOURNAL_LIMIT, PrinterService
import test_app
from test_printing import FakeLink


def outline_pdf(pagesize=A4, x=40, y=70, width=100, height=50, stroke=0.25):
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=pagesize, invariant=1)
    pdf.setLineWidth(stroke*mm)
    pdf.rect(x*mm, y*mm, width*mm, height*mm, fill=0, stroke=1)
    pdf.line((x+10)*mm, y*mm, (x+10)*mm, (y+4)*mm)    # an asymmetric mark, to catch mirroring
    pdf.showPage(); pdf.save()
    return buffer.getvalue()


# ── A tiny F11 encoder with an identity Huffman code (each byte is its own 8-bit code) ──
def identity_tree():
    pre, mid, ids = [], [], iter(range(256, 1024))
    def build(lo, hi):
        if hi-lo == 1:
            return ('leaf', lo)
        node = next(ids); half = (lo+hi)//2
        return ('node', node, build(lo, half), build(half, hi))
    def inorder(n):
        if n[0] == 'leaf':
            mid.append(n[1]); return
        inorder(n[2]); mid.append(n[1]); inorder(n[3])
    root = build(0, 256)
    def preorder(n):
        pre.append(n[1])
        if n[0] == 'node':
            preorder(n[2]); preorder(n[3])
    preorder(root); inorder(root)
    return struct.pack('<'+'H'*len(pre), *pre)+struct.pack('<'+'H'*len(mid), *mid)


def row_packet(seq, stride, data, padding=0):
    body = struct.pack('<HHBH', seq, 0, 17, stride)+bytes(4)+bytes([padding])+data
    body = body[:2]+struct.pack('<H', len(body)-4)+body[4:]
    return packet(13, body)


def synthetic_job(image, rows=None, short=None, empty_first=True):
    """image: mode '1' feed-frame page (white=1). Ink is a set bit, MSB leftmost, as the F11 uses."""
    stride = (image.width+7)//8
    data = (packet(17, b'\x00')+packet(7, b'\x10')+packet(4, b'\x03\x08\x08')+packet(11, b'')
            +packet(14, identity_tree()))
    inverted = image.convert('L').point(lambda p: 255 if p < 128 else 0).convert('1')
    for y in (rows if rows is not None else range(image.height)):
        line = inverted.crop((0, y, image.width, y+1)).tobytes()
        line = line+bytes(stride-len(line))
        if empty_first and y == 0:
            data += row_packet(0, stride, b'', padding=7)
            continue
        if short and y in short:
            line = line[:short[y]]
        data += row_packet(y, stride, line)
    return data+packet(12, b'')+packet(8, b'\x01\x3c\x00')


class ReadBackTests(unittest.TestCase):
    def page(self):
        image = Image.new('1', (1608, 300), 1)
        ImageDraw.Draw(image).rectangle((3, 100, 10, 199), fill=0)
        ImageDraw.Draw(image).point((1600, 150), fill=0)
        return image

    def test_geometry_is_exact_to_the_dot(self):
        found = F11Job.geometry(synthetic_job(self.page()))
        self.assertEqual(found['ink_box_dots'], [3, 100, 1601, 200])
        self.assertEqual(found['ink_dots'], [1598, 100])
        self.assertEqual(found['rows'], 300)
        self.assertEqual(found['head_dots'], 1608)
        self.assertEqual(found['incomplete_lead_rows'], [[0, 0, 0]])
        self.assertEqual([c for c, _ in found['controls']], [17, 7, 4, 11, 12, 8])

    def test_missing_repeated_or_partial_rows_are_refused(self):
        page = self.page()
        for rows in ([y for y in range(300) if y != 150], [*range(300), 299]):
            with self.assertRaisesRegex(PrinterError, 'missing or repeated'):
                F11Job.geometry(synthetic_job(page, rows=rows))
        with self.assertRaisesRegex(PrinterError, 'incomplete image row'):
            F11Job.geometry(synthetic_job(page, short={150: 100}))
        # The vendor's own short row in its blank lead rows is reported, not used.
        found = F11Job.geometry(synthetic_job(page, short={1: 197}))
        self.assertIn([1, 197, 0], found['incomplete_lead_rows'])
        damaged = bytearray(synthetic_job(page)); damaged[-30] ^= 1
        with self.assertRaisesRegex(PrinterError, 'could not be read back'):
            F11Job.geometry(bytes(damaged))

    def test_actual_size_is_refused_unless_the_bytes_match_the_preview(self):
        job = synthetic_job(self.page())
        self.assertTrue(commanded_geometry(job, (3, 100, 1601, 200), True)['matches_preview'])
        self.assertTrue(commanded_geometry(job, (5, 98, 1599, 202), True)['matches_preview'])
        with self.assertRaisesRegex(PrinterError, 'does not match the approved actual-size preview'):
            commanded_geometry(job, (3, 100, 1601, 203), True)
        # Fill A4 and pictures are fitted by the driver: recorded, never blocked.
        recorded = commanded_geometry(job, (0, 0, 10, 10), False)
        self.assertFalse(recorded['matches_preview'])
        self.assertIn('error', commanded_geometry(b'junk', None, False))


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = converter.Settings(size='actual', mode='threshold', sharpen=False)

    def render(self, data):
        source = self.root/'source.pdf'; source.write_bytes(data)
        return converter.render_actual_pdf(source, 1, self.root)

    def drawing(self, image, meta):
        box = meta['drawing']['box_dots']
        feed = image.transpose(Image.Transpose.ROTATE_90) if image.width > image.height else image
        return feed.crop(box)

    def test_landscape_drawing_turns_long_side_across_without_changing_a_dot(self):
        original = self.render(outline_pdf(landscape(A4), x=50, y=40))
        page, page_meta = converter.prepare_actual_pdf(original, replace(self.settings, layout='page', scale_marks=False))
        top, top_meta = converter.prepare_actual_pdf(original, replace(self.settings, scale_marks=False))
        self.assertEqual(top_meta['layout'], 'top'); self.assertEqual(top_meta['orientation'], 'portrait')
        self.assertTrue(top_meta['drawing']['turned'])
        self.assertFalse(top_meta['preserve_pdf_positions'])
        self.assertEqual(top_meta['drawing']['dots'], page_meta['drawing']['dots'][::-1])
        self.assertGreater(top_meta['drawing']['dots'][0], top_meta['drawing']['dots'][1])
        self.assertEqual(top_meta['drawing']['box_dots'][1], converter.mm_dots(converter.ACTUAL_TOP_MM))
        # Pixel-identical artwork: a quarter turn, no resampling, no mirroring.
        moved = self.drawing(top, top_meta).transpose(Image.Transpose.ROTATE_90)
        self.assertEqual(moved.tobytes(), self.drawing(page, page_meta).tobytes())
        self.assertEqual(top.size, F11Actual.PAGE_SIZE)
        F11Actual.check_printable(top)

    def test_portrait_drawings_keep_or_turn_to_put_the_long_side_across(self):
        for width, height, turned in ((100, 50, False), (50, 100, True)):
            with self.subTest(width=width):
                _, meta = converter.prepare_actual_pdf(self.render(outline_pdf(width=width, height=height)), self.settings)
                self.assertEqual(meta['drawing']['turned'], turned)
                across, along = meta['drawing']['dots']
                self.assertGreater(across, along)
                self.assertLessEqual(abs(across-converter.mm_dots(100.25)), 1)
                self.assertLessEqual(abs(along-converter.mm_dots(50.25)), 1)

    def test_top_layout_moves_edge_drawings_inside_and_refuses_oversize(self):
        image, meta = converter.prepare_actual_pdf(self.render(outline_pdf(x=130)), self.settings)
        F11Actual.check_printable(image)
        with self.assertRaisesRegex(converter.ConversionError, 'too big for the F11 print area'):
            converter.prepare_actual_pdf(self.render(outline_pdf(x=4, y=20, width=200, height=255)), self.settings)

    def test_scales_have_exact_length_and_stay_clear_of_the_drawing(self):
        for layout in ('top', 'page'):
            with self.subTest(layout=layout):
                image, meta = converter.prepare_actual_pdf(self.render(outline_pdf(landscape(A4), x=50, y=40)),
                                                           replace(self.settings, layout=layout))
                feed = image.transpose(Image.Transpose.ROTATE_90) if image.width > image.height else image
                F11Actual.check_printable(feed); feed = feed.convert('L')
                self.assertEqual(set(meta['scales']), {'along', 'across'})
                gap = converter.mm_dots(converter.SCALE_GAP_MM)
                x0, y0, x1, y1 = meta['drawing']['box_dots']
                for direction, scale in meta['scales'].items():
                    self.assertEqual(scale['dots'], converter.mm_dots(scale['mm']))
                    self.assertEqual(scale['nominal_mm_at_203dpi'], round(scale['dots']*25.4/203, 2))
                    sx0, sy0, sx1, sy1 = scale['box_dots']
                    self.assertTrue(sx1 <= x0-gap or sx0 >= x1+gap or sy1 <= y0-gap or sy0 >= y1+gap, direction)
                    end = converter.SCALE_TICK['end']-1
                    if direction == 'along':
                        ends = [(sx0+end, sy0), (sx0+end, sy0+scale['dots'])]
                        outside = (sx0+end, sy0+scale['dots']+converter.SCALE_LINE)
                    else:
                        ends = [(sx0, sy0+end), (sx0+scale['dots'], sy0+end)]
                        outside = (sx0+scale['dots']+converter.SCALE_LINE, sy0+end)
                    for point in ends:
                        self.assertEqual(feed.getpixel(point), 0, (direction, point))
                    self.assertEqual(feed.getpixel(outside), 255, direction)
                # The along scale lies beside the drawing's own rows, so it measures the same feed.
                self.assertEqual(meta['scales']['along']['box_dots'][1], y0)

    def test_scales_can_be_turned_off_and_missing_room_is_said_plainly(self):
        _, meta = converter.prepare_actual_pdf(self.render(outline_pdf()), replace(self.settings, scale_marks=False))
        self.assertEqual(meta['scales'], {}); self.assertEqual(meta['warnings'], [])
        _, meta = converter.prepare_actual_pdf(self.render(outline_pdf(x=5, y=12, width=190, height=275)),
                                               replace(self.settings, layout='page'))
        self.assertEqual(meta['scales'], {})
        self.assertTrue(any('no empty space' in w for w in meta['warnings']))

    def test_labels_use_a_fixed_font(self):
        self.assertTrue(all(len(v) == 35 for v in converter.GLYPHS.values()))
        a = Image.new('1', (200, 40), 1); b = Image.new('1', (200, 40), 1)
        converter.draw_text(ImageDraw.Draw(a), (0, 0), '100 mm'); converter.draw_text(ImageDraw.Draw(b), (0, 0), '100 mm')
        self.assertEqual(a.tobytes(), b.tobytes())
        self.assertIsNotNone(a.convert('L').point(lambda p: 255-p).getbbox())

    def test_settings_validation(self):
        for bad in ({'layout': 'middle'}, {'layout': 1}, {'scale_marks': 'yes'}):
            with self.assertRaises(converter.ConversionError):
                converter.Settings.parse(bad, 1)
        self.assertEqual(converter.Settings.parse({}, 1).layout, 'top')


class PdfUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, data):
        path = self.root/'source.pdf'; path.write_bytes(data); return path

    def test_user_unit_is_found_plain_or_compressed(self):
        self.assertIsNone(converter.pdf_user_unit(self.write(outline_pdf())))
        self.assertEqual(converter.pdf_user_unit(self.write(b'%PDF-1.7\n1 0 obj<</Type/Page/UserUnit 2>>endobj')), 2)
        hidden = zlib.compress(b'<</Type/Page/UserUnit 1.5>>')
        self.assertEqual(converter.pdf_user_unit(self.write(b'%%PDF-1.7\n1 0 obj<</Length %d/Filter/FlateDecode>>stream\n'
                                                            % len(hidden)+hidden+b'\nendstream')), 1.5)

    def test_a4_page_with_a_custom_unit_is_refused(self):
        reader = PdfReader(io.BytesIO(outline_pdf())); writer = PdfWriter()
        page = reader.pages[0]; page[NameObject('/UserUnit')] = FloatObject(2); writer.add_page(page)
        out = io.BytesIO(); writer.write(out)
        with self.assertRaisesRegex(converter.ConversionError, 'UserUnit 2'):
            converter.render_actual_pdf(self.write(out.getvalue()), 1, self.root)

    def test_page_rotation_is_recorded(self):
        reader = PdfReader(io.BytesIO(outline_pdf())); writer = PdfWriter()
        writer.add_page(reader.pages[0].rotate(90)); out = io.BytesIO(); writer.write(out)
        original = converter.render_actual_pdf(self.write(out.getvalue()), 1, self.root)
        _, meta = converter.prepare_actual_pdf(original, converter.Settings(size='actual', mode='threshold'))
        self.assertEqual(meta['pdf_rotate'], 90)
        self.assertTrue(meta['pdf_landscape'])


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name); self.link = FakeLink()
        self.link.release.set()
        self.service = PrinterService(self.root/'jobs', config_path=self.root/'config.json', link=self.link)
        scales = {'along': {'mm': 50, 'dots': 400, 'nominal_mm_at_203dpi': 50.04},
                  'across': {'mm': 100, 'dots': 799, 'nominal_mm_at_203dpi': 99.97}}
        self.snapshot = (b'preview', {'dpi': 203, 'settings': {'paper': 'a4'}, 'size_contract': F11Actual.CONTRACT,
                                      'layout': 'top', 'scales': scales, 'drawing': {'dots': [801, 402]}}, b'pdf')
        self.info = {'job_sha256': 'ab'*32, 'preview_sha256': 'cd'*32, 'bytes': 3,
                     'commanded': {'ink_box_dots': [1, 2, 3, 4], 'matches_preview': True, 'rows': 2375}}

    def tearDown(self):
        self.service.close(); self.tmp.cleanup()

    def run_task(self, kind, request):
        with patch('printer_service.prepare_job', return_value=(b'raw', self.info)):
            task = self.service.start(kind, request*32, self.snapshot, config=DEFAULTS, confirmed=True)
            self.service.worker.join(4)
        return task['task_id']

    def test_prints_and_checks_are_separate_entries_that_survive_a_restart(self):
        check = self.run_task('check', 'a')
        printed = self.run_task('print', 'b')
        self.service.outcome(printed, 'visible')
        reopened = PrinterService(self.root/'again', config_path=self.root/'config.json', link=FakeLink())
        try:
            entries = {e['id']: e for e in reopened.journal}
            self.assertEqual(entries[check]['kind'], 'check')
            self.assertEqual(entries[printed]['kind'], 'print')
            self.assertTrue(entries[printed]['used_checked_job'])
            self.assertEqual(entries[printed]['job_sha256'], 'ab'*32)
            self.assertEqual(entries[printed]['transfer'], {'sent': 3})
            self.assertEqual(entries[printed]['status'], 'sent')
            self.assertEqual(entries[printed]['outcome'], 'visible')
            self.assertEqual(entries[printed]['commanded']['ink_box_dots'], [1, 2, 3, 4])
            self.assertEqual(entries[printed]['page']['scales']['along']['dots'], 400)
            self.assertEqual(reopened.state()['last_record']['id'], printed)
            self.assertEqual(reopened.diagnostics()['print_journal'][-1]['id'], printed)
        finally:
            reopened.close()

    def test_measurements_are_recorded_against_one_print_and_change_nothing_else(self):
        printed = self.run_task('print', 'c')
        config = dict(self.service.config)
        entry = self.service.measure(printed, {'along': 46, 'across': 99.8})
        result = entry['measurements'][-1]['results']
        self.assertFalse(result['along']['within_tolerance'])
        self.assertEqual(result['along']['percent'], round(100*46/50.04, 2))
        self.assertTrue(result['across']['within_tolerance'])
        self.assertEqual(self.service.config, config)
        self.assertEqual(self.link.sent, [b'raw'])
        for bad in ({}, {'diagonal': 3}, {'along': 0}, {'along': '50'}, None):
            with self.assertRaises(PrinterError):
                self.service.measure(printed, bad)
        with self.assertRaises(PrinterError):
            self.service.measure('unknown', {'along': 50})

    def test_corrupt_or_unwritable_journal_never_blocks_printing(self):
        (self.root/'print-journal.json').write_text('not json')
        damaged = PrinterService(self.root/'d', config_path=self.root/'config.json', link=FakeLink())
        try:
            self.assertEqual(damaged.journal, [])
            self.assertIn('could not be read', damaged.journal_error)
            self.assertTrue(list(self.root.glob('print-journal.json.invalid-*')))
        finally:
            damaged.close()
        blocker = self.root/'blocked'; blocker.write_text('a file, not a folder')
        self.service.journal_path = blocker/'print-journal.json'
        self.run_task('print', 'e')
        self.assertEqual(self.link.sent, [b'raw'])
        self.assertIn('could not be saved', self.service.state()['journal_error'])

    def test_journal_is_bounded(self):
        for n in range(JOURNAL_LIMIT+5):
            self.service.record(f'id{n}', kind='check')
        saved = json.loads((self.root/'print-journal.json').read_text())
        self.assertEqual(len(saved), JOURNAL_LIMIT); self.assertEqual(saved[-1]['id'], f'id{JOURNAL_LIMIT+4}')


class MeasurementHTTPTests(unittest.TestCase):
    setUp = test_app.HTTPTests.setUp
    tearDown = test_app.HTTPTests.tearDown
    request = test_app.HTTPTests.request

    def test_measurement_route_needs_the_token_and_a_known_print(self):
        body = json.dumps({'task_id': 'x', 'measured': {'along': 50}})
        status, _, _ = self.request('POST', '/api/printer/measurement', body, {'Content-Type': 'application/json'})
        self.assertIn(status, (401, 403))
        status, _, response = self.request('POST', '/api/printer/measurement', body, self.headers)
        self.assertEqual(status, 400, response)
        self.assertIn('no longer in the print history', json.loads(response)['error'])


@unittest.skipUnless(os.environ.get('THERMAL_F11_VENDOR_DIR'), 'official F11 driver not supplied')
class RealDriverTests(unittest.TestCase):
    """Paired same-size drawings, both page orientations and layouts, through the real filters."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); vendor = Path(os.environ['THERMAL_F11_VENDOR_DIR'])
        self.ppd = vendor/'ppd/F11.ppd'; self.vendor = vendor

    def driver(self, arch):
        binary = self.root/arch/'rastertoRtPortable'; binary.parent.mkdir(exist_ok=True)
        shutil.copyfile(self.vendor/'filter'/arch/'rastertoRtPortable', binary); binary.chmod(0o755)
        return {'ready': True, 'filter': str(binary), 'ppd': str(self.ppd), 'cupsfilter': 'unused',
                'information': printer_driver.ppd_information(self.ppd)}

    def job(self, arch, data, settings):
        folder = self.root/arch/str(len(list((self.root/arch).glob('case*'))))
        folder = folder.with_name('case'+folder.name); folder.mkdir(parents=True)
        source = folder/'source.pdf'; source.write_bytes(data)
        meta = converter.export_result(converter.render_actual_pdf(source, 1, folder), settings, folder)
        png = (folder/'thermal.png').read_bytes(); driver = self.driver(arch); original = printer_driver.run_stage
        def stage(command, *a, **kw):
            if arch == 'aarch64':
                sysroot = os.environ['THERMAL_F11_ARM_SYSROOT']
                command = [os.environ['THERMAL_F11_QEMU'], '-L', sysroot, '-E',
                           'LD_LIBRARY_PATH='+sysroot+'/usr/lib/aarch64-linux-gnu', *command]
            elif os.environ.get('THERMAL_F11_LD_LIBRARY_PATH'):
                kw['env'] = kw['env'] | {'LD_LIBRARY_PATH': os.environ['THERMAL_F11_LD_LIBRARY_PATH']}
            return original(command, *a, **kw)
        with patch('printer_driver.find_driver', return_value=driver), patch('printer_driver.run_stage', side_effect=stage):
            return meta, printer_driver.prepare_job(png, meta, DEFAULTS, folder/'driver', threading.Event(), lambda _: None)

    def test_commanded_dots_match_nominal_size_in_every_case(self):
        arches = ['debian12_x64']+(['aarch64'] if os.environ.get('THERMAL_F11_QEMU') else [])
        cases = [(landscape(A4), 50, 40, 100, 50), (landscape(A4), 182, 40, 100, 50),
                 (A4, 55, 15, 50, 100), (A4, 55, 222, 100, 50)]
        hashes = {}
        for arch in arches:
            for n, (page, x, y, w, h) in enumerate(cases):
                for layout in ('top', 'page'):
                    with self.subTest(arch=arch, case=n, layout=layout):
                        settings = converter.Settings(size='actual', mode='threshold', sharpen=False, layout=layout)
                        meta, (data, info) = self.job(arch, outline_pdf(page, x, y, w, h), settings)
                        commanded = info['commanded']
                        self.assertTrue(commanded['matches_preview'])
                        across, along = meta['drawing']['dots']
                        expected = sorted((converter.mm_dots(w+0.25), converter.mm_dots(h+0.25)))
                        self.assertLessEqual(abs(sorted((across, along))[0]-expected[0]), 1)
                        self.assertLessEqual(abs(sorted((across, along))[1]-expected[1]), 1)
                        if layout == 'top':
                            self.assertGreaterEqual(across, along)
                        hashes.setdefault((n, layout), set()).add(info['job_sha256'])
        self.assertTrue(all(len(v) == 1 for v in hashes.values()), 'x86_64 and Pi jobs differ')
