import unittest
from PIL import Image, ImageDraw
import converter


def shadowed_page(width=1400, height=2000):
    """A photo of a white page under uneven light: paper 170 (shadow) to 235, staff lines, a solid block."""
    image = Image.new('L', (width, height))
    draw = ImageDraw.Draw(image)
    for x in range(width):
        draw.line([(x, 0), (x, height)], fill=170 + 65 * x // width)
    for y in range(200, height - 200, 40):
        draw.rectangle([40, y, width - 40, y + 2], fill=45)
    draw.rectangle([300, 300, 620, 620], fill=20)
    return image


class CleanBackgroundTests(unittest.TestCase):
    def test_paper_turns_white_and_ink_stays(self):
        out = converter.clean_paper_background(shadowed_page()).load()
        paper = [out[x, y] for x in range(0, 1400, 7) for y in range(5, 2000, 40) if not (300 <= x <= 620 and 300 <= y <= 620)]
        self.assertGreater(sum(v == 255 for v in paper) / len(paper), 0.97)
        self.assertLess(out[700, 201], 120)    # a staff line
        self.assertLess(out[460, 460], 60)     # a solid black area is not bleached

    def test_white_page_is_unchanged(self):
        page = Image.new('L', (400, 300), 255)
        ImageDraw.Draw(page).line([(20, 150), (380, 150)], fill=0, width=3)
        self.assertEqual(list(converter.clean_paper_background(page).getdata()), list(page.getdata()))

    def test_off_by_default_so_existing_output_is_identical(self):
        settings = converter.Settings.parse({}, 1)
        self.assertFalse(settings.clean_background)
        photo = shadowed_page(600, 850).convert('RGB')
        default, _ = converter.prepare_image(photo, settings)
        explicit, _ = converter.prepare_image(photo, converter.Settings.parse({'clean_background': False}, 1))
        self.assertEqual(default.tobytes(), explicit.tobytes())

    def test_clean_up_makes_a_much_lighter_job(self):
        photo = shadowed_page(600, 850).convert('RGB')
        _, raw = converter.prepare_image(photo, converter.Settings.parse({}, 1))
        _, clean = converter.prepare_image(photo, converter.Settings.parse({'clean_background': True}, 1))
        self.assertLess(clean['coverage'], raw['coverage'] / 2)

    def test_setting_must_be_a_boolean(self):
        with self.assertRaises(converter.ConversionError):
            converter.Settings.parse({'clean_background': 'yes'}, 1)


if __name__ == '__main__':
    unittest.main()
