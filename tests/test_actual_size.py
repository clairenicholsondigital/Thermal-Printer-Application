import tempfile, unittest
from pathlib import Path
from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import A4, A3, letter
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
import converter

DOTS_PER_MM = 203 / 25.4


def black_box(mono):
    """Width and height in printer dots of everything black on the prepared page."""
    box = mono.convert('L').point(lambda v: 255 if v < 128 else 0).getbbox()
    return box[2] - box[0], box[3] - box[1]


class ActualSizeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.dir = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def pdf(self, pagesize, w_mm, h_mm, name='board.pdf'):
        # One folder per PDF: render_page keeps one cached page per upload folder, as in the app.
        folder = self.dir / name.replace('.', '_'); folder.mkdir()
        path = folder / name
        c = canvas.Canvas(str(path), pagesize=pagesize)
        c.rect(40 * mm, 60 * mm, w_mm * mm, h_mm * mm, stroke=0, fill=1)
        c.showPage(); c.save()
        return converter.render_page(path, 1, folder)

    def prepare(self, original, **settings):
        return converter.prepare_image(original, converter.Settings.parse({'mode': 'threshold', **settings}, 1))

    def assertDots(self, measured, mm_expected, tolerance=3):
        self.assertLessEqual(abs(measured - mm_expected * DOTS_PER_MM), tolerance, f'{measured} dots for {mm_expected} mm')

    def test_kicad_style_a4_pdf_prints_at_real_size(self):
        mono, meta = self.prepare(self.pdf(A4, 50, 30), size='actual')
        w, h = black_box(mono)
        self.assertDots(w, 50); self.assertDots(h, 30)
        self.assertTrue(meta['actual_size']); self.assertEqual(meta['warnings'], [])
        self.assertAlmostEqual(meta['content_mm'][0], 50, delta=0.5); self.assertAlmostEqual(meta['content_mm'][1], 30, delta=0.5)
        self.assertEqual((meta['width'], meta['height']), (round(210 * DOTS_PER_MM), round(297 * DOTS_PER_MM)))

    def test_real_size_does_not_depend_on_the_pdf_page_size(self):
        for size in (letter, A3):
            mono, meta = self.prepare(self.pdf(size, 50, 30, f'{size[0]}.pdf'), size='actual')
            w, h = black_box(mono)
            self.assertDots(w, 50); self.assertDots(h, 30)

    def test_fill_a4_still_enlarges_and_is_the_default(self):
        self.assertEqual(converter.Settings.parse({}, 1).size, 'fit')
        mono, meta = self.prepare(self.pdf(A4, 50, 30))
        self.assertGreater(black_box(mono)[0], 150 * DOTS_PER_MM); self.assertFalse(meta['actual_size'])

    def test_actual_size_ignores_blank_paper_so_trim_off_still_prints_real_size(self):
        original = self.pdf(A4, 50, 30)
        trimmed, _ = self.prepare(original, size='actual', crop=True)
        whole, _ = self.prepare(original, size='actual', crop=False)
        self.assertEqual(black_box(trimmed), black_box(whole))
        self.assertDots(black_box(whole)[0], 50)

    def test_too_big_for_a4_is_shrunk_with_a_plain_warning(self):
        mono, meta = self.prepare(self.pdf((A3[1], A3[0]), 300, 150), size='actual')
        self.assertFalse(meta['actual_size'])
        self.assertTrue(any('bigger than fits on A4' in w and '300 × 150 mm' in w for w in meta['warnings']), meta['warnings'])
        self.assertLessEqual(black_box(mono)[0], meta['width'])

    def test_wide_drawing_turns_sideways_to_stay_real_size(self):
        mono, meta = self.prepare(self.pdf(A3, 250, 120), size='actual')
        self.assertTrue(meta['actual_size']); self.assertEqual(meta['orientation'], 'landscape')
        w, h = black_box(mono); self.assertDots(w, 250, 4); self.assertDots(h, 120, 4)

    def test_picture_with_resolution_prints_at_its_size(self):
        source = self.dir / 'upload.png'
        image = Image.new('RGB', (round(50 / 25.4 * 300), round(30 / 25.4 * 300)), 'black')
        image.save(source, dpi=(300, 300))
        converter.inspect_upload(source, self.dir)
        with Image.open(self.dir / 'source.png') as saved:
            mono, meta = self.prepare(saved.convert('RGB'), size='actual')
        w, h = black_box(mono); self.assertDots(w, 50); self.assertDots(h, 30)
        self.assertEqual(meta['warnings'], [])

    def test_picture_without_resolution_says_what_it_assumed(self):
        source = self.dir / 'screenshot.png'
        Image.new('RGB', (378, 227), 'black').save(source)
        converter.inspect_upload(source, self.dir)
        with Image.open(self.dir / 'source.png') as saved:
            mono, meta = self.prepare(saved.convert('RGB'), size='actual')
        self.assertTrue(any('96 pixels per inch' in w for w in meta['warnings']))
        self.assertDots(black_box(mono)[0], 378 / 96 * 25.4)

    def box(self, mono):
        return mono.convert('L').point(lambda v: 255 if v < 128 else 0).getbbox()

    def test_measured_correction_pre_stretches_each_direction(self):
        # Dad's printer: 100 × 50 mm came out 95 × 40 mm (across × along).
        mono, meta = self.prepare(self.pdf(A4, 50, 30), size='actual', across=0.95, along=0.8)
        w, h = black_box(mono)
        self.assertDots(w, 50 / 0.95); self.assertDots(h, 30 / 0.8)
        self.assertEqual(meta['orientation'], 'portrait'); self.assertEqual(meta['correction'], [0.95, 0.8])
        self.assertAlmostEqual(meta['content_mm'][0], 50, delta=0.5); self.assertAlmostEqual(meta['content_mm'][1], 30, delta=0.5)

    def test_correction_follows_the_driver_turning_sideways_pages(self):
        # Sideways, the page's width runs along the paper, so "along" applies to it.
        mono, meta = self.prepare(self.pdf(A3, 200, 60), size='actual', across=0.95, along=0.8)
        self.assertEqual(meta['orientation'], 'landscape'); self.assertTrue(meta['actual_size'])
        w, h = black_box(mono)
        self.assertDots(w, 200 / 0.8, 4); self.assertDots(h, 60 / 0.95)

    def test_no_correction_is_byte_identical(self):
        original = self.pdf(A4, 50, 30)
        for size in ('fit', 'actual'):
            plain, _ = self.prepare(original, size=size)
            ones, _ = self.prepare(original, size=size, across=1, along=1.0)
            self.assertEqual(plain.tobytes(), ones.tobytes())

    def test_fill_a4_with_correction_keeps_the_shape(self):
        mono, meta = self.prepare(self.pdf(A4, 50, 30), across=0.95, along=0.8)
        w, h = black_box(mono)
        fx, fy = (0.95, 0.8) if meta['orientation'] == 'portrait' else (0.8, 0.95)
        self.assertAlmostEqual((w * fx) / (h * fy), 50 / 30, delta=0.02)  # as printed: same shape as drawn

    def test_top_places_the_drawing_at_the_top_without_changing_its_size(self):
        original = self.pdf(A4, 50, 30)
        middle, _ = self.prepare(original, size='actual')
        top, meta = self.prepare(original, size='actual', position='top')
        self.assertEqual(black_box(top), black_box(middle))
        border = round(8 * DOTS_PER_MM)
        self.assertLessEqual(abs(self.box(top)[1] - border), 25, self.box(top))
        self.assertGreater(self.box(middle)[1], 900)

    def test_top_on_a_sideways_page_is_the_edge_that_prints_first(self):
        mono, meta = self.prepare(self.pdf(A3, 200, 60), size='actual', position='top')
        self.assertEqual(meta['orientation'], 'landscape')
        border = round(8 * DOTS_PER_MM)
        self.assertLessEqual(abs((mono.width - self.box(mono)[2]) - border), 25)
        turned = mono.transpose(Image.Transpose.ROTATE_90)  # what printer_driver.py sends
        self.assertLessEqual(abs(self.box(turned)[1] - border), 25)

    def test_correction_and_position_are_checked(self):
        for bad in ({'across': 0.2}, {'along': 2}, {'across': 'x'}, {'position': 'bottom'}):
            with self.assertRaises(converter.ConversionError):
                converter.Settings.parse(bad, 1)

    def test_size_must_be_fit_or_actual(self):
        with self.assertRaises(converter.ConversionError):
            converter.Settings.parse({'size': 'huge'}, 1)


if __name__ == '__main__':
    unittest.main()
