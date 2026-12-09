"""Local, deterministic PDF to monochrome artwork conversion."""
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import hashlib
import io
import threading
import json
import math
import os
import re
import subprocess
import warnings
import zlib

from PIL import ImageFont, ImageDraw, Image, ImageChops, ImageEnhance, ImageFilter, ImageMath, ImageOps, UnidentifiedImageError
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader

MAX_PAGES = 100
RENDER_SIDE = 4200
PAPER_MM = {"a4": (210, 297), "letter": (215.9, 279.4)}
ACTUAL_LAYOUTS = ("top", "page")


class ConversionError(ValueError):
    pass


def inspect_upload(source, directory):
    """Detect content, validate it, and normalise photos before conversion."""
    with Path(source).open("rb") as stream:
        header = stream.read(1024)
    if b"%PDF-" in header:
        return inspect_pdf(source), "pdf"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.format not in ("JPEG", "PNG"):
                    raise ConversionError("Choose a PDF, JPG or PNG file.")
                if image.width * image.height > 40_000_000:
                    raise ConversionError("Choose an image under 40 megapixels.")
                if getattr(image, "n_frames", 1) != 1:
                    raise ConversionError("Choose a still PNG image, not an animation.")
                dpi = image.info.get("dpi")
                image = ImageOps.exif_transpose(image)
                before = image.width
                image.thumbnail((RENDER_SIDE, RENDER_SIDE), Image.Resampling.LANCZOS)
                # Transparent areas represent white paper, never black ink.
                rgba = image.convert("RGBA")
                background = Image.new("RGBA", rgba.size, "white")
                background.alpha_composite(rgba)
                # Record the real size (dots per inch after shrinking) only when the image says what it is.
                extra = {}
                if dpi and isinstance(dpi, tuple) and dpi[0] and float(dpi[0]) >= 1:
                    scaled = float(dpi[0]) * image.width / before
                    extra["dpi"] = (scaled, scaled)
                background.convert("RGB").save(Path(directory) / "source.png", **extra)
        return 1, "image"
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        if isinstance(exc, ConversionError):
            raise
        raise ConversionError("This image could not be read. Choose a valid JPG or PNG under 40 megapixels.") from exc


@dataclass(frozen=True)
class Settings:
    page: int = 1
    dpi: int = 203
    paper: str = "a4"
    orientation: str = "auto"
    rotation: int = 0
    crop: bool = True
    margin: float = 8
    mode: str = "dither"
    threshold: int = 170
    brightness: float = 1
    contrast: float = 1
    coloured_lines: bool = False
    sharpen: bool = True
    clean_background: bool = False
    size: str = "fit"
    position: str = "middle"
    # Measured on this printer: printed size ÷ intended size, across the print head and along the paper.
    across: float = 1.0
    along: float = 1.0
    # A4 PDF Actual size only. "top": the drawing alone, long side across the print head,
    # 10 mm below the top edge. "page": keep the PDF page's own positions.
    layout: str = "top"
    # A4 PDF Actual size only: print measuring scales beside the drawing.
    scale_marks: bool = True

    @classmethod
    def parse(cls, data, pages):
        if not isinstance(data, dict):
            raise ConversionError("Settings must be an object.")
        allowed = set(cls.__dataclass_fields__)
        if set(data) - allowed:
            raise ConversionError("Unknown conversion setting.")
        values = asdict(cls()) | data
        for key in ("page", "dpi", "rotation", "threshold"):
            if type(values[key]) is not int:
                raise ConversionError(f"Invalid {key}.")
        for key in ("margin", "brightness", "contrast", "across", "along"):
            v = values[key]
            if type(v) not in (int, float) or not math.isfinite(v):
                raise ConversionError(f"Invalid {key}.")
        for key in ("crop", "coloured_lines", "sharpen", "clean_background", "scale_marks"):
            if type(values[key]) is not bool:
                raise ConversionError(f"Invalid {key}.")
        for key in ("paper", "orientation", "mode", "size", "position", "layout"):
            if type(values[key]) is not str:
                raise ConversionError(f"Invalid {key}.")
        enums = {"dpi": (203, 300), "paper": PAPER_MM,
                 "orientation": ("auto", "portrait", "landscape"),
                 "rotation": (0, 90, 180, 270), "mode": ("dither", "threshold"), "size": ("fit", "actual"), "position": ("middle", "top"),
                 "layout": ACTUAL_LAYOUTS}
        for key, options in enums.items():
            if values[key] not in options:
                raise ConversionError(f"Invalid {key}.")
        ranges = {"page": (1, pages), "threshold": (1, 254),
                  "margin": (3, 25), "brightness": (0.6, 1.6), "contrast": (0.6, 1.8),
                  "across": (0.5, 1.5), "along": (0.5, 1.5)}
        for key, (low, high) in ranges.items():
            if not low <= values[key] <= high:
                raise ConversionError(f"{key.capitalize()} must be between {low} and {high}.")
        return cls(**values)


def run_poppler(args, timeout):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError as exc:
        raise ConversionError("Poppler is missing. Run the installer to add poppler-utils.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ConversionError("This PDF took too long to process. Try a smaller or simpler PDF.") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", errors="replace")
        if "password" in error.lower() or "encrypted" in error.lower():
            raise ConversionError("Open this PDF in your usual viewer and save an unlocked copy first.")
        raise ConversionError("The PDF could not be read. Try exporting a fresh PDF from the original application.")
    return result.stdout


def inspect_pdf(path):
    with Path(path).open("rb") as stream:
        if b"%PDF-" not in stream.read(1024):
            raise ConversionError("Please choose a PDF file.")
    info = run_poppler(["pdfinfo", str(path)], 15).decode("utf-8", errors="replace")
    match = re.search(r"^Pages:\s+(\d+)", info, re.M)
    if not match or not 1 <= int(match[1]) <= MAX_PAGES:
        raise ConversionError(f"Choose a PDF containing 1 to {MAX_PAGES} pages.")
    if re.search(r"^Encrypted:\s+yes", info, re.M):
        raise ConversionError("Please save an unlocked copy of this PDF first.")
    return int(match[1])


def render_page(source, page, directory):
    """Cache only the last rendered page, bounding disk use for long documents."""
    directory = Path(directory)
    cache = directory / "rendered-page.txt"
    image_path = directory / "rendered.png"
    if not (cache.exists() and cache.read_text() == str(page) and image_path.exists()):
        cache.unlink(missing_ok=True)
        run_poppler(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile",
                     "-scale-to", str(RENDER_SIDE), "-png", str(source),
                     str(directory / "rendered")], 60)
        cache.write_text(str(page))
    with Image.open(image_path) as im:
        rendered = im.convert("RGB")
    size = pdf_page_size_mm(source, page)
    if size:
        # pdftoppm -scale-to makes the longest side RENDER_SIDE pixels, whatever the page rotation.
        dpi = max(rendered.size) / (max(size) / 25.4)
        rendered.info["dpi"] = (dpi, dpi)
    return rendered


def pdf_page_size_mm(source, page):
    """The page's real width and height in millimetres, from the PDF itself."""
    info = run_poppler(["pdfinfo", "-f", str(page), "-l", str(page), str(source)], 15).decode("utf-8", errors="replace")
    match = re.search(r"^Page\s+\d+\s+size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", info, re.M) or re.search(r"^Page size:\s+([\d.]+)\s+x\s+([\d.]+)\s+pts", info, re.M)
    if not match:
        return None
    return float(match[1]) / 72 * 25.4, float(match[2]) / 72 * 25.4


def render_actual_pdf(source, page, directory):
    """Render the full A4 MediaBox at native resolution, without inferring DPI or cropping ink."""
    info = run_poppler(['pdfinfo','-box','-f',str(page),'-l',str(page),str(source)],15).decode('utf-8',errors='replace')
    boxes = {}
    for name in ('MediaBox','CropBox'):
        match = re.search(r'^(?:Page\s+\d+\s+)?'+name+r':\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)',info,re.M)
        if not match:
            raise ConversionError('The PDF page dimensions could not be read. Export an A4 PDF and open it again.')
        boxes[name] = tuple(map(float,match.groups()))
    unit = pdf_user_unit(source)
    if unit is not None and abs(unit-1) > 1e-6:
        raise ConversionError(f'This PDF sets a custom unit size (UserUnit {unit:g}), so its real size is unclear. '
                              'Export it again as a standard A4 PDF. It has not been printed or shrunk.')
    rotation = re.search(r'^(?:Page\s+\d+\s+)?rot:\s+(-?\d+)',info,re.M)
    media = boxes['MediaBox']
    mm = sorted(((media[2]-media[0])*25.4/72,(media[3]-media[1])*25.4/72))
    if any(abs(a-b)>0.2 for a,b in zip(mm,(210,297))):
        raise ConversionError('Actual size needs an A4 PDF page. Export this page as A4, or choose Fill A4. It has not been shrunk.')
    if any(abs(a-b)>0.02 for a,b in zip(media,boxes['CropBox'])):
        raise ConversionError('This PDF has a cropped page boundary. Export a full A4 PDF to keep its positions and size.')
    directory = Path(directory)
    run_poppler(['pdftoppm','-f',str(page),'-l',str(page),'-singlefile','-r','203','-png',
                 str(source),str(directory/'actual-source')],60)
    with Image.open(directory/'actual-source.png') as image:
        result = image.convert('RGB')
    from printer_driver import F11Actual
    if any(abs(a-b)>3 for a,b in zip(sorted(result.size),F11Actual.PAGE_SIZE)):
        raise ConversionError('The PDF page does not render at A4 dimensions. Export a standard A4 PDF and open it again.')
    result.info['a4_pdf_actual'] = True
    result.info['dpi'] = (203,203)
    result.info['pdf_rotate'] = int(rotation[1]) % 360 if rotation else 0
    return result


def pdf_user_unit(source):
    """The largest /UserUnit a PDF declares, or None. Poppler ignores UserUnit entirely, so an
    A4-sized page with UserUnit 2 would otherwise pass as A4 while meaning a page twice as big.
    Searches plain objects and Flate-compressed object streams; no PDF library is needed."""
    data = Path(source).read_bytes()
    chunks = [data]
    for match in re.finditer(rb'stream\r?\n',data):
        start = match.end(); end = data.find(b'endstream',start)
        if end < 0:
            break
        try:
            chunks.append(zlib.decompressobj().decompress(data[start:end],16*1024*1024))
        except zlib.error:
            pass
    values = [float(v) for chunk in chunks for v in re.findall(rb'/UserUnit\s+([0-9]*\.?[0-9]+)',chunk)]
    return max(values,key=lambda v:abs(v-1)) if values else None


# ── A4 PDF Actual size: placement and measuring scales ─────────────────────────────────────
# Everything below works in whole printer dots in the paper-feed frame (x across the print head,
# y along the paper, row 0 at the edge that prints first). Moves are crops, pastes and quarter
# turns: nothing is resampled, so the drawing keeps exactly the dots the PDF rendered to.
def mm_dots(mm):
    return round(mm*203/25.4)


ACTUAL_TOP_MM = 10          # the drawing's top edge, from the top of the sheet (printed fine before)
ACTUAL_SIDE_MM = 4          # keep clear of the extreme ends of the print head
SCALE_GAP_MM = 3            # clear space between the drawing and a scale
SCALE_LONGEST_MM, SCALE_SHORTEST_MM = 100, 20
SCALE_LINE = 2              # dots, about 0.25 mm
SCALE_TICK = {'end':mm_dots(4),'cm':mm_dots(3),'half':mm_dots(1.5)}
GLYPH_SCALE = 3             # 5 x 7 glyphs drawn 3x: about 1.9 x 2.6 mm on paper
GLYPHS = {'0':'01110100011001110101110011000101110','1':'00100011000010000100001000010001110',
    '2':'01110100010000100010001000100011111','3':'11111000100010000010000011000101110',
    '4':'00010001100101010010111110001000010','5':'11111100001111000001000011000101110',
    '6':'00110010001000011110100011000101110','7':'11111000010001000100010000100001000',
    '8':'01110100011000101110100011000101110','9':'01110100011000101111000010001001100',
    'm':'00000000001101010101101011010110101',' ':'0'*35}


def text_size(text):
    return (len(text)*6-1)*GLYPH_SCALE, 7*GLYPH_SCALE


def draw_text(draw, xy, text):
    """A fixed bitmap font, so labels are identical on every Pi and Pillow version."""
    x0,y0 = xy
    for n,char in enumerate(text):
        for i,bit in enumerate(GLYPHS[char]):
            if bit == '1':
                x = x0+(n*6+i%5)*GLYPH_SCALE; y = y0+(i//5)*GLYPH_SCALE
                draw.rectangle((x,y,x+GLYPH_SCALE-1,y+GLYPH_SCALE-1),fill=0)


def scale_block(length_mm, direction):
    """Size of a scale's footprint: (across, along) dots for its direction."""
    span = mm_dots(length_mm)+SCALE_LINE
    depth = SCALE_TICK['end']+mm_dots(1)+text_size(f'{length_mm} mm')[1 if direction == 'across' else 0]
    return (depth, span) if direction == 'along' else (span, depth)


def draw_scale(image, origin, length_mm, direction):
    """One straight scale with ticks every 5 mm and long end ticks exactly length_mm apart.
    Returns what was drawn: the end-tick centres are `dots` apart (round(mm x 203 / 25.4))."""
    draw = ImageDraw.Draw(image)
    x0,y0 = origin; dots = mm_dots(length_mm)
    if direction == 'along':
        draw.rectangle((x0,y0,x0+SCALE_LINE-1,y0+dots+SCALE_LINE-1),fill=0)
        for k in range(0,length_mm+1,5):
            kind = 'end' if k in (0,length_mm) else 'cm' if k % 10 == 0 else 'half'
            y = y0+mm_dots(k)
            draw.rectangle((x0,y,x0+SCALE_TICK[kind]-1,y+SCALE_LINE-1),fill=0)
        label_x = x0+SCALE_TICK['end']+mm_dots(1)
        draw_text(draw,(label_x,y0),'0')
        draw_text(draw,(label_x,y0+dots+SCALE_LINE-text_size('0')[1]),f'{length_mm} mm')
    else:
        draw.rectangle((x0,y0,x0+dots+SCALE_LINE-1,y0+SCALE_LINE-1),fill=0)
        for k in range(0,length_mm+1,5):
            kind = 'end' if k in (0,length_mm) else 'cm' if k % 10 == 0 else 'half'
            x = x0+mm_dots(k)
            draw.rectangle((x,y0,x+SCALE_LINE-1,y0+SCALE_TICK[kind]-1),fill=0)
        label_y = y0+SCALE_TICK['end']+mm_dots(1)
        draw_text(draw,(x0,label_y),'0')
        draw_text(draw,(x0+dots+SCALE_LINE-text_size(f'{length_mm} mm')[0],label_y),f'{length_mm} mm')
    w,h = scale_block(length_mm,direction)
    return {'mm':length_mm,'dots':dots,'nominal_mm_at_203dpi':round(dots*25.4/203,2),
            'box_dots':[x0,y0,x0+w,y0+h],'direction':direction}


def free(image, box, gap):
    """True when box (plus gap) is inside the safe print area and holds no ink."""
    from printer_driver import F11Actual
    side = mm_dots(ACTUAL_SIDE_MM)
    left,top,right,bottom = F11Actual.PRINTABLE_BOX
    x0,y0,x1,y1 = box
    if x0 < left+side or x1 > right-side or y0 < top or y1 > bottom:
        return False
    region = image.crop((max(0,x0-gap),max(0,y0-gap),min(image.width,x1+gap),min(image.height,y1+gap)))
    return ImageOps.invert(region.convert('L')).getbbox() is None


def scale_lengths(extent_dots):
    """Longest first: up to 100 mm, preferring at least 50 mm, in whole centimetres."""
    preferred = max(50,min(SCALE_LONGEST_MM,int(extent_dots*25.4/203)//10*10))
    return list(range(preferred,SCALE_SHORTEST_MM-1,-10))


def place_scales(image, drawing):
    """Put an along-the-paper scale beside the drawing and an across-the-head scale below it
    (or the other side), only in empty space. Returns ({direction: scale}, warnings)."""
    gap = mm_dots(SCALE_GAP_MM)
    x0,y0,x1,y1 = drawing
    placed, missing = {}, []
    for direction in ('along','across'):
        done = None
        for length in scale_lengths(y1-y0 if direction == 'along' else x1-x0):
            w,h = scale_block(length,direction)
            candidates = ([(x1+gap,y0),(x0-gap-w,y0)] if direction == 'along'
                          else [(x0,y1+gap),(x0,y0-gap-h),(x1-w,y1+gap)])
            for cx,cy in candidates:
                if free(image,(cx,cy,cx+w,cy+h),gap):
                    done = draw_scale(image,(cx,cy),length,direction)
                    break
            if done:
                break
        if done:
            placed[direction] = done
        else:
            missing.append('along the paper' if direction == 'along' else 'across the print head')
    warnings = ([f'There was no empty space beside the drawing for the measuring scale {" or ".join(missing)}. '
                 'Measure the drawing itself instead.'] if missing else [])
    return placed, warnings


def top_layout(feed, box):
    """The drawing alone, long side across the print head where it fits, 10 mm from the top.
    Across the head, dots are fixed by the print head itself; along the paper, length depends
    on the paper moving exactly one dot per row. Short, early runs along the paper are best."""
    from printer_driver import F11Actual
    drawing = feed.crop(box)
    left,top,right,bottom = F11Actual.PRINTABLE_BOX
    side, gap = mm_dots(ACTUAL_SIDE_MM), mm_dots(SCALE_GAP_MM)
    width = right-left-2*side
    room = scale_block(SCALE_SHORTEST_MM,'along')[0]+gap   # leave space for the along scale
    turned = drawing.transpose(Image.Transpose.ROTATE_270)  # a landscape page reads upright again
    options = [(drawing,False),(turned,True)]
    options.sort(key=lambda o:o[0].width < o[0].height)     # long side across first
    y = max(top,mm_dots(ACTUAL_TOP_MM))
    for candidate,is_turned in options:
        if candidate.width <= width and y+candidate.height <= bottom:
            spare = width-candidate.width
            # Centre the drawing plus a scale column when there is room; otherwise just centre it.
            x = left+side+((spare-room)//2 if spare >= room else spare//2)
            page = Image.new('1',feed.size,1)
            page.paste(candidate,(x,y))
            return page,is_turned,(x,y,x+candidate.width,y+candidate.height)
    raise ConversionError('This drawing is too big for the F11 print area at actual size, either way round. '
                          'It has not been shrunk. Choose Fill A4 to print it smaller.')


def prepare_actual_pdf(original, settings):
    from printer_driver import F11Actual
    from bluetooth_link import PrinterError
    if settings.dpi != 203 or settings.paper != 'a4':
        raise ConversionError('Actual-size PDFs use A4 at 203 DPI for the Rongta F11.')
    landscape = original.width > original.height
    grey = tone_image(original,settings)
    mono = monochrome(grey,settings)
    # Poppler rounds the outer page edge up; pad/crop only blank edge pixels, in the page's own frame.
    size = F11Actual.PAGE_SIZE[::-1] if landscape else F11Actual.PAGE_SIZE
    page = Image.new('1',size,1)
    page.paste(mono,(0,0))
    # The paper-feed frame: a landscape page turns a quarter turn, its right-hand edge printing first.
    feed = page.transpose(Image.Transpose.ROTATE_90) if landscape else page
    source_box = F11Actual.ink_box(feed)
    layout = settings.layout if source_box else 'page'
    warnings, turned, drawing = [], False, source_box
    if layout == 'top':
        feed,turned,drawing = top_layout(feed,source_box)
    else:
        try:
            F11Actual.check_printable(feed)
        except PrinterError as exc:
            raise ConversionError(str(exc)) from exc
    scales = {}
    if settings.scale_marks and drawing:
        scales,scale_warnings = place_scales(feed,drawing)
        warnings += scale_warnings
    try:
        F11Actual.check_printable(feed)
    except PrinterError as exc:   # cannot happen with the placement above; never print it if it does
        raise ConversionError(str(exc)) from exc
    # Show the page as it will print. Keep-on-page landscape pages stay landscape as before.
    keep_landscape = landscape and layout == 'page'
    out = feed.transpose(Image.Transpose.ROTATE_270) if keep_landscape else feed
    black = out.convert('L').histogram()[0]
    coverage = 100*black/(out.width*out.height)
    if not black:
        warnings.append('The output has no black pixels. Check the original PDF and darkness.')
    elif coverage < 0.05:
        warnings.append('Very little of this page will print. Zoom in and check that the details are still present.')
    if coverage > 45:
        warnings.append('This page has heavy black coverage. Check that shaded components have not merged together.')
    to_mm = lambda dots: round(dots*25.4/203,2)
    drawing_info = None if drawing is None else {
        'box_dots':list(drawing),'dots':[drawing[2]-drawing[0],drawing[3]-drawing[1]],
        'mm_at_203dpi':[to_mm(drawing[2]-drawing[0]),to_mm(drawing[3]-drawing[1])],
        'axes':['across the print head','along the paper'],'turned':turned,
        'top_mm':to_mm(drawing[1])}
    content = None if drawing is None else ([round(v,1) for v in drawing_info['mm_at_203dpi']][::-1]
                                            if keep_landscape else [round(v,1) for v in drawing_info['mm_at_203dpi']])
    return out, {'width':out.width,'height':out.height,'dpi':203,
        'paper_mm':[297,210] if keep_landscape else [210,297],
        'orientation':'landscape' if keep_landscape else 'portrait',
        'actual_size':True,'correction':[1,1],'size_contract':F11Actual.CONTRACT,
        'layout':layout,'preserve_pdf_positions':layout == 'page',
        'pdf_landscape':landscape,'pdf_rotate':original.info.get('pdf_rotate',0),
        'drawing':drawing_info,'scales':scales,'content_mm':content,
        'black_pixels':black,'coverage':round(coverage,3),'warnings':warnings,
        'settings':asdict(replace(settings,across=1,along=1,crop=False,rotation=0))}


def tone_image(image, settings):
    image = image.convert('RGB')
    if settings.coloured_lines:
        r,g,b = image.split()
        grey = ImageChops.darker(ImageChops.darker(r,g),b)
    else:
        grey = ImageOps.grayscale(image)
    if settings.clean_background:
        grey = clean_paper_background(grey)
    grey = ImageEnhance.Brightness(grey).enhance(settings.brightness)
    grey = ImageEnhance.Contrast(grey).enhance(settings.contrast)
    if settings.sharpen:
        grey = grey.filter(ImageFilter.UnsharpMask(radius=0.7,percent=90,threshold=3))
    return grey


def monochrome(image, settings):
    return image.convert('1',dither=Image.Dither.FLOYDSTEINBERG) if settings.mode == 'dither' else image.point(
        lambda p:255 if p >= settings.threshold else 0,mode='1')


PAPER_WINDOW = 29      # about 240 px at 1/8 scale: larger than a solid block, so blocks are not bleached
DARKEST_PAPER = 96     # never treat anything darker than this as paper
WHITE_FROM = 232       # after levelling, lighter than this is paper


def _divide(grey, level):
    """grey * 255 / level, capped at 255. Pillow 9.4 (Bookworm) has ImageMath.eval; newer Pillow
    removed it in favour of unsafe_eval with the same expression language."""
    run = getattr(ImageMath, "unsafe_eval", None) or ImageMath.eval
    return run("convert(min(a * 255 / b, 255), 'L')", a=grey, b=level)


def clean_paper_background(grey):
    """Level room lighting on a photo of a white page so the paper prints white, not as dots.
    Ink is kept: each pixel is divided by the local paper brightness, then only near-white snaps to white."""
    small = grey.resize((max(1, -(-grey.width // 8)), max(1, -(-grey.height // 8))), Image.Resampling.BOX)
    small = small.filter(ImageFilter.MaxFilter(PAPER_WINDOW))
    small = small.point(lambda v: max(v, DARKEST_PAPER)).filter(ImageFilter.GaussianBlur(2))
    level = small.resize(grey.size, Image.Resampling.BILINEAR)
    return _divide(grey, level).point(lambda v: 255 if v >= WHITE_FROM else v)


SCREEN_DPI = 96   # assumed for pictures that do not say their real size


def prepare_image(original, settings):
    image = original.convert("RGB")
    warnings = []
    dpi = original.info.get("dpi")
    source_dpi = float(dpi[0]) if isinstance(dpi, tuple) and dpi and dpi[0] and float(dpi[0]) >= 1 else None
    # Minimum channel retains bright saturated colours during white-margin detection.
    r, g, b = image.split()
    minimum = ImageChops.darker(ImageChops.darker(r, g), b)
    bounds = minimum.point(lambda p: 255 if p < 245 else 0).getbbox()
    if bounds is None:
        warnings.append("The source page appears blank or extremely faint. Check the original before printing.")
    # Actual size: blank paper is not part of the drawing, so it is always trimmed (that never changes the scale).
    if (settings.crop or settings.size == "actual") and bounds:
        pad = max(2, round(max(image.size) * 0.004))
        l, t, r, b = bounds
        image = image.crop((max(0, l-pad), max(0, t-pad),
                            min(image.width, r+pad), min(image.height, b+pad)))
    # The drawing's own extent (without the small trim padding), for "Prints … mm" on screen.
    ink = (bounds[2] - bounds[0], bounds[3] - bounds[1]) if bounds else image.size
    if settings.rotation:
        image = image.rotate(-settings.rotation, expand=True)
        if settings.rotation in (90, 270):
            ink = (ink[1], ink[0])

    paper_w, paper_h = PAPER_MM[settings.paper]
    orientation = settings.orientation
    actual = settings.size == "actual"
    m = settings.margin * 2

    def factors(o):
        # The driver turns sideways pages upright, so on a landscape page the page's width runs along the paper.
        return (settings.across, settings.along) if o == "portrait" else (settings.along, settings.across)

    def room(o):
        # The page inside the border, in millimetres as they come out of this printer, for each page axis.
        pw, ph = (paper_w, paper_h) if o == "portrait" else (paper_h, paper_w)
        fx, fy = factors(o)
        return (pw - m) * fx, (ph - m) * fy

    if actual:
        if source_dpi is None:
            warnings.append("This picture does not say how big it really is, so actual size treats it as a screen picture (96 pixels per inch).")
        per_mm = (source_dpi or SCREEN_DPI) / 25.4
        real_w, real_h = image.width / per_mm, image.height / per_mm
        fits_in = lambda o: real_w <= room(o)[0] + 1e-9 and real_h <= room(o)[1] + 1e-9
        fits_portrait, fits_landscape = fits_in("portrait"), fits_in("landscape")
        if orientation == "auto":
            # Upright when it fits; sideways when only that fits, or when it fits neither way but is wider than tall.
            orientation = "portrait" if fits_portrait or (not fits_landscape and real_w <= real_h) else "landscape"
        if not fits_in(orientation):
            actual = False
            space = room(orientation)
            drawing = (ink[0] / per_mm, ink[1] / per_mm)
            warnings.append(f"At actual size this is {drawing[0]:.0f} × {drawing[1]:.0f} mm, bigger than fits on A4 with a "
                            f"{settings.margin:g} mm border ({space[0]:.0f} × {space[1]:.0f} mm), so it has been shrunk to fit.")
    if orientation == "auto":
        portrait = min(room("portrait")[0]/image.width, room("portrait")[1]/image.height)
        landscape = min(room("landscape")[0]/image.width, room("landscape")[1]/image.height)
        orientation = "landscape" if landscape > portrait else "portrait"
    fx, fy = factors(orientation)
    if orientation == "landscape":
        paper_w, paper_h = paper_h, paper_w
    width = round(paper_w / 25.4 * settings.dpi)
    height = round(paper_h / 25.4 * settings.dpi)
    margin = round(settings.margin / 25.4 * settings.dpi)
    if actual:
        # Same physical size: source pixels per mm → printer pixels per mm (203 DPI on A4).
        scale = (settings.dpi / 25.4) / per_mm
    else:
        scale = min((width-2*margin)*fx/image.width, (height-2*margin)*fy/image.height)
    # Pre-stretch each direction by this printer's measured shrink (1.0 = unchanged).
    sx, sy = scale / fx, scale / fy
    size = (max(1, round(image.width*sx)), max(1, round(image.height*sy)))
    fit = scale
    image = image.resize(size, Image.Resampling.LANCZOS)
    grey = tone_image(image,settings)
    page = Image.new("L", (width, height), 255)
    if settings.position == "top":
        # The top of the sheet as it comes out of the printer, just inside the border. The driver turns a
        # sideways page upright by rotating it a quarter turn anticlockwise, so its right-hand edge becomes the top.
        where = ((width-grey.width)//2, margin) if orientation == "portrait" else (width-margin-grey.width, (height-grey.height)//2)
    else:
        where = ((width-grey.width)//2, (height-grey.height)//2)
    page.paste(grey, where)
    mono = monochrome(page,settings)
    hist = mono.convert("L").histogram()
    black = hist[0]
    coverage = 100 * black / (width * height)
    if not black:
        warnings.append("The output has no black pixels. Increase darkness or the cut-off, or select detail-preserving dots.")
    elif coverage < 0.05:
        warnings.append("Very little of this page will print. Zoom in and check that the details are still present.")
    if coverage > 45:
        warnings.append("This page has heavy black coverage. Check that shaded components have not merged together.")
    # Size as it should come out of the printer (after the correction).
    content_mm = [round(ink[0] * fit / settings.dpi * 25.4, 1), round(ink[1] * fit / settings.dpi * 25.4, 1)]
    return mono, {"width": width, "height": height, "dpi": settings.dpi, "content_mm": content_mm,
                  "actual_size": actual, "correction": [settings.across, settings.along],
                  "paper_mm": [paper_w, paper_h], "orientation": orientation,
                  "black_pixels": black, "coverage": round(coverage, 3),
                  "warnings": warnings, "settings": asdict(settings)}


def comparison_page(original, settings, selection):
    """Three native-resolution crops, never resized after monochrome conversion."""
    if not isinstance(selection, dict) or set(selection) != {"x", "y"}:
        raise ConversionError("Choose a detail position on the page.")
    if any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 100 for v in selection.values()):
        raise ConversionError("Detail positions must be between 0 and 100 percent.")
    base, source_meta = prepare_image(original, settings)
    side = round(60 / 25.4 * 203)
    left = round((base.width-side)*selection["x"]/100)
    top = round((base.height-side)*selection["y"]/100)
    sheet = Image.new("1", (1678,2374), 1)
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 24)
    except OSError:
        font = ImageFont.load_default()
    draw.text((64,64), "Detail comparison: 60 mm crops, same scale, one density.", fill=0,font=font)
    variants = [("Dither / brightness 1.00", "dither",1.0),
                ("Dither / brightness 1.10", "dither",1.1),
                ("Threshold 170 / brightness 1.00", "threshold",1.0)]
    for i,(label,mode,brightness) in enumerate(variants):
        mono,_ = prepare_image(original, replace(settings,mode=mode,brightness=brightness,threshold=170))
        y = 150 + i*680
        draw.text((64,y),label,fill=0,font=font)
        sheet.paste(mono.crop((left,top,left+side,top+side)),(64,y+40))
    meta = dict(source_meta, width=1678,height=2374,paper_mm=[210,297],orientation="portrait",
                comparison={"selection":selection,"crop_pixels":[left,top,side,side],"size_mm":60},
                warnings=source_meta["warnings"])
    return sheet,meta


def export_result(original, settings, directory, comparison=None):
    if settings.dpi != 203 or settings.paper != "a4":
        raise ConversionError("Prepare A4 at 203 DPI for the Rongta F11.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    actual_pdf = original.info.get('a4_pdf_actual') is True and settings.size == 'actual'
    if actual_pdf and comparison is not None:
        raise ConversionError('Actual size keeps the whole PDF page. Choose Fill A4 to make a detail comparison.')
    mono, metadata = prepare_actual_pdf(original,settings) if actual_pdf else (
        comparison_page(original, settings, comparison) if comparison is not None else prepare_image(original, settings))
    mono.save(directory / "thermal.png", dpi=(settings.dpi, settings.dpi), optimize=True)
    # Flate compression of pixel data. No JPEG encoding and no second conversion.
    w, h = [mm / 25.4 * 72 for mm in metadata["paper_mm"]]
    pdf = canvas.Canvas(str(directory / "thermal.pdf"), pagesize=(w, h), pageCompression=1, invariant=1)
    pdf.setTitle("Thermal Prep - prepared artwork")
    pdf.setAuthor("Thermal Prep")
    if actual_pdf:
        # One PDF point scale: avoid stretching the ceil-rounded raster onto the page.
        iw,ih = mono.width*72/203,mono.height*72/203
        pdf.drawImage(ImageReader(mono),0,h-ih,width=iw,height=ih)
    else:
        pdf.drawImage(ImageReader(mono), 0, 0, width=w, height=h)
    pdf.showPage()
    pdf.save()
    # Match the successful Pi script BEFORE approval. Printing consumes these cached bytes.
    from printer_driver import render_prepared_pdf
    final_png = (directory/'thermal.png').read_bytes() if actual_pdf else render_prepared_pdf(
        (directory / "thermal.pdf").read_bytes(), directory, threading.Event(), lambda message: None)[0]
    (directory / "thermal.png").write_bytes(final_png)
    with Image.open(io.BytesIO(final_png)) as final:
        metadata.update(width=final.width, height=final.height,
                        black_pixels=final.convert("L").histogram()[0])
        metadata["coverage"] = round(100*metadata["black_pixels"]/(final.width*final.height),3)
    metadata["preview_stage"] = "pdf-actual-size" if actual_pdf else "driver-input"
    metadata["preview_sha256"] = hashlib.sha256(final_png).hexdigest()
    preview = original.copy()
    preview.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
    preview.save(directory / "original.png")
    (directory / "settings.json").write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


# ── Size check sheet and the printer's size correction ─────────────────────────────────────────
# Starting point for any Rongta F11: across, the driver fits the 1,678-dot A4 width into the head's
# 1,599 dots; along the paper, the feed measured on our F11 (100 x 50 mm board, Dec 2026). A correction
# measured on the size check sheet replaces this.
STANDARD_CORRECTION = {"across": round(1599 / 1678, 4), "along": 0.88}
SIZE_CHECK = {"across": 170, "along": 180}   # mm between the end marks of the two lines


def size_check_pdf(path):
    """An A4 page with a 170 mm line across and a 180 mm line along the paper, marked every centimetre."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setTitle("Thermal Prep size check")
    c.setFont("Helvetica-Bold", 11)
    c.drawString(20 * mm, 263 * mm, "THERMAL PREP SIZE CHECK - measure with a ruler")
    c.setFont("Helvetica", 8)
    c.drawString(20 * mm, 258.5 * mm, "Across: from the 0 mark to the 17 mark should be 170 mm.   Along: from 0 to 18 should be 180 mm.")
    c.setLineWidth(0.4 * mm)
    c.setLineCap(0)
    y = 250 * mm   # the line across the paper
    c.line(20 * mm, y, 190 * mm, y)
    for n in range(18):
        x = (20 + 10 * n) * mm
        c.line(x, y, x, y - (4 if n % 5 else 6) * mm)
        c.drawCentredString(x, y - 9 * mm, str(n))
    x = 25 * mm    # the line along the paper, 0 at the top (the end that prints first)
    top, bottom = 230 * mm, 50 * mm
    c.line(x, top, x, bottom)
    for n in range(19):
        yy = top - 10 * n * mm
        c.line(x, yy, x + (4 if n % 5 else 6) * mm, yy)
        c.drawString(x + 8 * mm, yy - 1 * mm, str(n))
    c.setFont("Helvetica", 8)
    c.drawString(45 * mm, 140 * mm, "Print this at Actual size. Then open Help > Correct the print size")
    c.drawString(45 * mm, 135 * mm, "and enter the two measurements in millimetres.")
    c.showPage()
    c.save()
