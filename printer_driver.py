"""Use the official Rongta filter, with explicit A4 and F11 media settings."""
import hashlib
import io
import math
import os
from pathlib import Path
import re
import signal
import shutil
import struct
import subprocess
import time
import zlib

from PIL import Image, ImageDraw
from bluetooth_link import Cancelled, PrinterError

ROOT = Path(__file__).resolve().parent
MAX_JOB = 16 * 1024 * 1024
DRIVER_URL = "https://file.globalso.com/file_manage/4365/20260717/a4-portable-printer-driver-linux.zip"
DRIVER_SHA256 = "abb7cf47f218754ac509c83962ad453328cd52d6f950c00fdcab2148347c96ab"
# The vendor driver ends every job with a 19 mm forward feed. That can leave an A4
# sheet in the rollers, depending on paper and how far it was pulled in. Feeding
# further is harmless for a loose sheet, so use one generous length for all paper.
EJECT_FEED_MM = 60
PACKET_PREFIX = bytes.fromhex("a31e1c00")
CRC_SEED = 0x76953521
FEED_COMMAND = 8


class F11Actual:
    """One inverse of the pinned F11 driver's geometry, independent of ruler corrections.

    The vendor byte-aligns input, fits width to width-79 (max 1664), scales height,
    then adds a 24-row lead plus centred blank rows. Retain the PDF's coordinates.
    Kept in this existing module so older strict-manifest Pi updaters can install it.
    """
    DPI = 203
    PAGE_SIZE = (math.ceil(210*203/25.4),math.ceil(297*203/25.4))
    RASTER_SIZE = (1680,2374)
    ZOOM_SIZE = (1601,2262)
    TOP = 68
    PRINTABLE_BOX = (0,68,1601,2330)
    CONTRACT = 'f11-a4-pdf-actual-v1'
    FILTER_SHA256 = {
        'b1478ad5f96d0830eccf26cf99cedf5be532ade7ea933a870483cc2e83615c6b',  # x86_64
        'df33688859989ee59278b08fa900ac2f1c2cd6a0f21b3078f921790b480d0393',  # Pi aarch64
    }
    PPD_SHA256 = '95ad090043b5c54c317fc56eca43f5a3acfddcaaa049bf663a41032844ce2f2f'

    @staticmethod
    def ink_box(image):
        return image.convert('L').point(lambda p:255 if p<245 else 0).getbbox()

    @classmethod
    def check_printable(cls,image):
        box = cls.ink_box(image)
        if box and any((box[0]<cls.PRINTABLE_BOX[0],box[1]<cls.PRINTABLE_BOX[1],
                        box[2]>cls.PRINTABLE_BOX[2],box[3]>cls.PRINTABLE_BOX[3])):
            raise PrinterError('Some content is outside the F11 print area at actual size. '
                               'Move it further inside the A4 page in the original PDF. '
                               'The page has not been shrunk or printed.')

    @classmethod
    def driver_raster(cls,image):
        if image.size != cls.PAGE_SIZE:
            raise PrinterError('The actual-size A4 preview has unexpected dimensions. Open the PDF again.')
        cls.check_printable(image)
        sx,sy = cls.ZOOM_SIZE[0]/cls.RASTER_SIZE[0],cls.ZOOM_SIZE[1]/cls.RASTER_SIZE[1]
        return image.convert('L').transform(cls.RASTER_SIZE,Image.Transform.AFFINE,
            (sx,0,0,0,sy,cls.TOP),resample=Image.Resampling.BICUBIC,fillcolor=255)

    @classmethod
    def write_raster(cls,image,path,cancel):
        """One uncompressed CUPS v1 page, without DPI inference, fitting or tiling.

        Stable wire format from OpenPrinting cups/raster.h: four 64-byte strings,
        41 big-endian integers, then 8-bit DeviceGray rows. Both vendor ABIs read it.
        """
        if image.mode!='L' or image.size!=cls.RASTER_SIZE:
            raise PrinterError('Unexpected F11 raster dimensions.')
        values = [0]*41
        values[5:7] = [cls.DPI,cls.DPI]      # HWResolution
        values[7:11] = [0,0,595,842]         # ImagingBoundingBox, points
        values[21] = 1                      # NumCopies
        values[24:26] = [595,842]            # PageSize, points
        values[29:31] = list(cls.RASTER_SIZE)
        values[32:35] = [8,8,cls.RASTER_SIZE[0]]
        values[35:37] = [0,0]               # Chunked, DeviceGray
        values[38] = 8                      # cupsRowCount, PPD default
        with Path(path).open('wb') as stream:
            stream.write(b'RaSt'+struct.pack('>64s64s64s64s41I',b'',b'',b'',b'',*values))
            for top in range(0,image.height,64):
                if cancel.is_set():
                    raise Cancelled('Print preparation cancelled. No data was sent.')
                stream.write(image.crop((0,top,image.width,min(top+64,image.height))).tobytes())

    @classmethod
    def profile(cls,driver):
        sha = hashlib.sha256(Path(driver['filter']).read_bytes()).hexdigest()
        ppd_sha = hashlib.sha256(Path(driver['ppd']).read_bytes()).hexdigest()
        if sha not in cls.FILTER_SHA256 or ppd_sha!=cls.PPD_SHA256:
            raise PrinterError('Actual-size PDF printing needs the checked Rongta F11 driver. '
                               'Run the installer again. No data was sent.')
        return {'contract':cls.CONTRACT,'filter_sha256':sha,'ppd_sha256':ppd_sha,
                'raster_pixels':list(cls.RASTER_SIZE),'vendor_zoom_pixels':list(cls.ZOOM_SIZE),
                'vendor_top_rows':cls.TOP,'printable_box_pixels':list(cls.PRINTABLE_BOX)}


def packet(command, payload, acknowledge=True):
    """Build one F11 RT packet (format matches the vendor vectors in the tests)."""
    body = bytes([0x11 if acknowledge else 0x10, 5, command]) + struct.pack("<H", len(payload)) + payload
    return PACKET_PREFIX + struct.pack("<H", len(body)) + body + struct.pack("<I", zlib.crc32(body, CRC_SEED))


def packets(stream):
    """Split a driver job into (start, end, command, payload); raise ValueError if malformed."""
    found, offset = [], 0
    while offset < len(stream):
        if stream[offset:offset + 4] != PACKET_PREFIX or offset + 11 > len(stream):
            raise ValueError("unexpected packet header")
        outer, = struct.unpack_from("<H", stream, offset + 4)
        size, = struct.unpack_from("<H", stream, offset + 9)
        end = offset + 11 + size
        if outer != size + 5 or end + 4 > len(stream):
            raise ValueError("unexpected packet length")
        if struct.unpack_from("<I", stream, end)[0] != zlib.crc32(stream[offset + 6:end], CRC_SEED):
            raise ValueError("packet checksum mismatch")
        found.append((offset, end + 4, stream[offset + 8], stream[offset + 11:end]))
        offset = end + 4
    return found


def ensure_eject_feed(data, millimetres=EJECT_FEED_MM):
    """Make the job finish with a forward feed of at least `millimetres`.

    Lengthens the driver's own final feed, or appends one if the job has none.
    A job that cannot be parsed is left exactly as the driver produced it.
    """
    try:
        found = packets(data)
    except ValueError as exc:
        return data, {"eject_feed": "unchanged", "reason": str(exc)}
    start, _, command, payload = found[-1]
    if command == FEED_COMMAND and len(payload) == 3 and payload[0] == 1:
        driver_mm, = struct.unpack_from("<H", payload, 1)
        if driver_mm >= millimetres:
            return data, {"eject_feed": "driver", "feed_mm": driver_mm}
        feed = packet(FEED_COMMAND, bytes([1]) + struct.pack("<H", millimetres))
        return data[:start] + feed, {"eject_feed": "lengthened", "driver_feed_mm": driver_mm, "feed_mm": millimetres}
    feed = packet(FEED_COMMAND, bytes([1]) + struct.pack("<H", millimetres))
    return data + feed, {"eject_feed": "appended", "feed_mm": millimetres}


def stable_f11_controls(data, config):
    """The pinned filter can misread copied control strings without a terminating NUL.

    Fix darkness and final eject to their intended values;
    never rewrite image packets, or accept an otherwise unexpected job.
    """
    try:
        found = packets(data)
    except ValueError as exc:
        raise PrinterError('The F11 driver produced invalid data. No data was sent.') from exc
    if ([p[2] for p in found[:4]] != [17,7,4,11] or sum(p[2]==4 for p in found)!=1
            or [p[2] for p in found[-2:]] != [12,8] or sum(p[2]==8 for p in found)!=1):
        raise PrinterError('Unexpected F11 driver controls. No data was sent.')
    start,end,_,payload = found[2]
    if (found[0][3] != bytes([2 if config['media']==103 else 0]) or found[1][3] != bytes([16])
            or len(payload)!=3 or payload[:2]!=bytes([3,config['density']])):
        raise PrinterError('The F11 driver settings differ from the approved settings. No data was sent.')
    expected = bytes([3,config['density'],8])
    data = data[:start]+packet(4,expected)+data[end:]
    feed_start,feed_end,_,feed = found[-1]
    if len(feed)!=3 or feed[0]!=1:
        raise PrinterError('Unexpected F11 paper feed command. No data was sent.')
    expected_feed = bytes([1])+struct.pack('<H',EJECT_FEED_MM)
    return data[:feed_start]+packet(8,expected_feed)+data[feed_end:], {
        'darkness_payload_hex':expected.hex(),'vendor_darkness_payload_hex':payload.hex(),
        'feed_payload_hex':expected_feed.hex(),'vendor_feed_payload_hex':feed.hex(),
        'normalised':payload!=expected or feed!=expected_feed}


class F11Job:
    """Read back the exact bytes that will be sent, independently of the vendor filter.

    Packet framing and CRCs come from `packets`. Command 14 carries the Huffman tree as
    preorder + inorder node lists; each command 13 packet is one raster row:
    sequence, inner length, mode 17, row stride, four zero bytes, padding bits, code bits.
    Every row is a whole packet; there is no page-length or scaling command, so the
    printed length along the paper is (rows x the printer's physical feed per row).
    """
    DPI = 203

    @staticmethod
    def tree(data):
        count = len(data)//4
        if count < 1 or len(data) % 4:
            raise ValueError('invalid Huffman table')
        pre = struct.unpack('<'+'H'*count,data[:count*2])
        mid = struct.unpack('<'+'H'*count,data[count*2:])
        # Iterative rebuild (no recursion limit): node -> (left, right); leaves are ints < 256.
        children = {}
        stack = [(0,count,0,count,None,None)]
        root = None
        while stack:
            p0,p1,m0,m1,parent,side = stack.pop()
            value = pre[p0]
            if p1-p0 == 1:
                if value > 255:
                    raise ValueError('invalid Huffman leaf')
                node = ('leaf',value)
            else:
                cut = mid.index(value,m0,m1)
                left = cut-m0
                node = ('node',value)
                children[node] = [None,None]
                stack.append((p0+1,p0+1+left,m0,cut,node,0))
                stack.append((p0+1+left,p1,cut+1,m1,node,1))
            if parent is None:
                root = node
            else:
                children[parent][side] = node
        return root,children

    @classmethod
    def decode(cls,data):
        """Return every row as (sequence, stride, bytes) and the control packets."""
        try:
            found = packets(data)
        except ValueError as exc:
            raise PrinterError('The prepared printer data could not be read back. No data was sent.') from exc
        rows, controls, table, root = [], [], {}, None
        for start,end,command,payload in found:
            if command == 14:
                root,children = cls.tree(payload)
                table = {}
            elif command == 13:
                if root is None or len(payload) < 12:
                    raise PrinterError('The prepared printer data has an image row without its code table. No data was sent.')
                seq,inner,mode,stride = struct.unpack_from('<HHBH',payload)
                if inner != len(payload)-4 or mode != 17 or payload[7:11] != bytes(4) or not stride:
                    raise PrinterError('The prepared printer data has an unexpected image row. No data was sent.')
                bits, padding = payload[12:], payload[11]
                if padding > 7:   # the vendor's first packet is empty: padding but no code bits
                    raise PrinterError('The prepared printer data has an unexpected image row. No data was sent.')
                out, node = bytearray(), root
                for index,byte in enumerate(bits):
                    usable = 8-padding if index == len(bits)-1 else 8
                    key = (node,byte,usable)
                    step = table.get(key)
                    if step is None:
                        produced, current = bytearray(), node
                        for bit in range(usable):
                            current = children[current][(byte >> (7-bit)) & 1]
                            if current[0] == 'leaf':
                                produced.append(current[1]); current = root
                        step = table[key] = (bytes(produced),current)
                    out += step[0]; node = step[1]
                if node != root:
                    raise PrinterError('The prepared printer data ends part-way through an image code. No data was sent.')
                rows.append((seq,stride,bytes(out),end-start))
            else:
                controls.append((command,payload))
        return rows,controls

    @classmethod
    def geometry(cls,data):
        """Ink extent commanded by the final job, in head dots (x) and paper rows (y)."""
        rows,controls = cls.decode(data)
        if not rows:
            raise PrinterError('The prepared printer data has no image rows. No data was sent.')
        sequences = [r[0] for r in rows]
        if sequences != list(range(len(rows))):
            raise PrinterError('The prepared printer data has missing or repeated image rows. No data was sent.')
        stride = max(r[1] for r in rows)
        if any(r[1] != stride for r in rows):
            raise PrinterError('The prepared printer data changes row width. No data was sent.')
        # The pinned vendor filter sends an empty first packet and a first coded row a few bytes
        # short (content dependent, sometimes with a few stray bits at its left end). That is
        # inside its blank lead rows, above the printable area. Short rows anywhere else, or
        # over-long rows, are not accepted. Short rows are reported and excluded from geometry.
        short = [[r[0],len(r[2]),sum(bin(b).count('1') for b in r[2])] for r in rows if len(r[2]) != stride]
        if any(len(r[2]) > stride for r in rows) or any(seq >= F11Actual.TOP for seq,_,_ in short):
            raise PrinterError('The prepared printer data has an incomplete image row. No data was sent.')
        left = top = None; right = bottom = -1
        for seq,_,line,_ in rows:
            if len(line) != stride or not any(line):
                continue
            first = next(i for i,b in enumerate(line) if b)
            last = len(line)-1-next(i for i,b in enumerate(reversed(line)) if b)
            x0 = first*8 + (8-line[first].bit_length())   # MSB is the leftmost dot
            x1 = last*8 + 8 - ((line[last] & -line[last]).bit_length()-1)
            left = x0 if left is None else min(left,x0); right = max(right,x1)
            top = seq if top is None else top; bottom = seq+1
        box = None if left is None else [left,top,right,bottom]
        to_mm = lambda dots: round(dots*25.4/cls.DPI,2)
        return {'head_dots':stride*8,'rows':len(rows),'ink_box_dots':box,
                'ink_dots':None if box is None else [box[2]-box[0],box[3]-box[1]],
                'nominal_mm_at_203dpi':None if box is None else [to_mm(box[2]-box[0]),to_mm(box[3]-box[1])],
                'axes':['across the print head','along the paper'],
                'incomplete_lead_rows':short,
                'image_bytes':sum(r[3] for r in rows),
                'controls':[[c,p.hex()] for c,p in controls if c != 14]}


def ppd_information(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise PrinterError("The F11 PPD is missing or invalid. Run the updated installer.")
    text = path.read_text(encoding="latin1")
    if not re.search(r'^\*ModelName:\s*"F11"', text, re.M):
        raise PrinterError("This driver definition is not for a Rongta F11.")
    if not re.search(r'^\*cupsFilter:\s*"application/vnd.cups-raster\s+\d+\s+rastertoRtPortable"', text, re.M):
        raise PrinterError("Unexpected F11 filter definition. Run the updated installer.")
    pages = {}
    for code, w, h in re.findall(r'^\*PaperDimension\s+(\w+)(?:/[^:]*)?:\s*"([\d.]+)\s+([\d.]+)"', text, re.M):
        pages[code] = [float(w), float(h)]
    for code, expected in {"A4": (595,842), "USA4": (612,792)}.items():
        if code not in pages or any(abs(a-b) > 1 for a,b in zip(pages[code],expected)):
            raise PrinterError("The F11 paper definitions differ from the checked driver. Printing is disabled to avoid incorrect sizing.")
    options = {}
    for name in ("PrintMode", "MediaTracking", "Darkness", "Resolution"):
        options[name] = re.findall(r'^\*' + name + r'\s+([\w]+)(?:/[^:]*)?\s*:', text, re.M)
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "pages": pages, "options": options}


def find_driver():
    ppds = [ROOT / "drivers/F11.ppd", Path('/usr/share/cups/model/RongtaLable/F11.ppd'),
            Path('/usr/share/ppd/rongta/F11.ppd')]
    source = Path.home() / "rongta-driver"
    if source.exists():
        ppds.extend(list(source.glob('**/F11.ppd'))[:20])
    ppd = next((p for p in ppds if p.is_file()), None)
    binaries = [ROOT / "drivers/rastertoRtPortable", Path('/usr/lib/cups/filter/rastertoRtPortable'),
                Path('/usr/libexec/cups/filter/rastertoRtPortable')]
    binary = next((p for p in binaries if p.is_file() and os.access(p, os.X_OK)), None)
    converter = shutil.which("cupsfilter")
    status = {"ready": False, "ppd": str(ppd) if ppd else None, "filter": str(binary) if binary else None,
              "cupsfilter": converter, "message": "Run the updated installer to add the F11 printing dependencies."}
    if not all((ppd, binary, converter)):
        return status
    try:
        info = ppd_information(ppd)
        status.update(ready=True, information=info, message="Official F11 driver found. Native resolution: 203 DPI.")
    except PrinterError as exc:
        status["message"] = str(exc)
    return status


def test_page():
    page = Image.new("L", (1678,2374),255)
    d = ImageDraw.Draw(page)
    # Small marks near the top of one full A4 sheet; no undocumented partial feeds.
    d.text((95,85), "THERMAL PREP / RONGTA F11 TEST / 203 DPI", fill=0, stroke_width=0)
    d.rectangle((95,130,235,270), fill=0)
    d.rectangle((270,130,410,270), outline=0, width=3)
    for n in range(1,5):
        d.line((460,140+n*25,1050,140+n*25),fill=0,width=n)
        d.text((1080,130+n*25),str(n)+" pixel line",fill=0)
    for x in range(600):
        d.line((95+x,330,95+x,430),fill=round(x/599*255))
    d.text((95,470),"Look for a black square, an outline, four lines and a grey ramp.",fill=0)
    mono = page.convert("1",dither=Image.Dither.FLOYDSTEINBERG)
    out=io.BytesIO();mono.save(out,format="PNG",dpi=(203,203))
    return out.getvalue(), {"dpi":203,"settings":{"paper":"a4"},"orientation":"portrait","black_pixels":mono.histogram()[0]}


def run_stage(args, output, log, cancel, env=None, stdin=None, timeout=90):
    with Path(output).open("wb") as out, Path(log).open("ab") as err:
        try:
            process = subprocess.Popen(args, stdout=out, stderr=err, stdin=stdin or subprocess.DEVNULL,
                                       env=env, start_new_session=True)
        except OSError as exc:
            raise PrinterError(f"Could not start {Path(args[0]).name}: {exc.strerror}. Rerun the installer on the Pi to repair the driver and dependencies. No data was sent.") from exc
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancel.wait(.1):
                    raise Cancelled("Print preparation cancelled. No data was sent.")
                if time.monotonic() > deadline:
                    raise PrinterError("The printer driver took too long. No data was sent.")
                if Path(output).stat().st_size > MAX_JOB or Path(log).stat().st_size > 2*1024*1024:
                    raise PrinterError("The driver produced unusually large output. No data was sent.")
            if process.returncode:
                raise PrinterError(f"{Path(args[0]).name} failed (exit {process.returncode}). Download diagnostics for its error log; rerun the installer if dependencies are missing. No data was sent.")
            if Path(output).stat().st_size > MAX_JOB or Path(log).stat().st_size > 2*1024*1024:
                raise PrinterError("The driver produced unusually large output. No data was sent.")
            if cancel.is_set():
                raise Cancelled("Print preparation cancelled. No data was sent.")
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def prepare_job(png_bytes, metadata, config, directory, cancel, update):
    if metadata.get("dpi") != 203:
        raise PrinterError("The F11 uses 203 DPI. Change the preview resolution to 203 DPI and update it before printing.")
    if not metadata.get("black_pixels"):
        raise PrinterError("This preview is blank. Adjust it before printing.")
    driver = find_driver()
    if not driver["ready"]:
        raise PrinterError(driver["message"])
    paper = metadata["settings"]["paper"]
    page_code = {"a4":"A4", "letter":"USA4"}.get(paper)
    if not page_code:
        raise PrinterError("Unsupported paper size.")
    options = {"PageSize":page_code,"Resolution":"203dpi","MediaTracking":str(config["media"]),
               "Darkness":str(config["density"]),"PrintMode":str(config["print_mode"]),"PrintSpeed":"16"}
    for key in ("MediaTracking","Darkness","PrintMode","Resolution"):
        if options[key] not in driver["information"]["options"][key]:
            raise PrinterError(f"The installed driver does not support the selected {key} option.")
    directory = Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    input_file, raster, binary = (directory/n for n in ("feed.png","page.raster","job.bin"))
    actual_pdf = metadata.get('size_contract') == F11Actual.CONTRACT
    geometry = F11Actual.profile(driver) if actual_pdf else None
    with Image.open(io.BytesIO(png_bytes)) as image:
        if image.width > image.height:
            image = image.transpose(Image.Transpose.ROTATE_90)
        approved_box = F11Actual.ink_box(image)
        if actual_pdf:
            image = F11Actual.driver_raster(image)
            F11Actual.write_raster(image,raster,cancel)
        image.save(input_file,dpi=(203,203))
    options_string = " ".join(f"{key}={value}" for key,value in options.items())
    command = [driver["cupsfilter"],"-i","image/png","-p",driver["ppd"],"-m","application/vnd.cups-raster"]
    for key,value in options.items():
        command.extend(["-o",f"{key}={value}"])
    command.extend(["-o","print-scaling=fit","-o","orientation-requested=3",str(input_file)])
    log = directory/"driver.log"
    update("Preparing the page with the F11 driver. Nothing has been sent yet.")
    env = {**os.environ,"PPD":driver["ppd"],"LC_ALL":"C"}
    if not actual_pdf:
        run_stage(command,raster,log,cancel,env=env)
    with raster.open('rb') as stream:
        if stream.read(4) not in (b'RaSt',b'tSaR',b'RaS2',b'2SaR',b'RaS3',b'3SaR'):
            raise PrinterError("CUPS did not produce a recognised raster file. No data was sent.")
    with raster.open("rb") as stream:
        run_stage([driver["filter"],"1","thermal-prep","Prepared page","1",options_string],binary,log,cancel,env=env,stdin=stream)
    # Refuse tiled output before any Bluetooth transfer.
    grids = re.findall(r"xpages = (\d+)x.*?ypages = (\d+)x", log.read_text(errors="replace"))
    if not actual_pdf and (not grids or any(grid != ("1", "1") for grid in grids)):
        raise PrinterError("CUPS did not confirm one page. Nothing was sent. Check driver.log.")
    data = binary.read_bytes()
    if not 20 <= len(data) <= MAX_JOB or not data.startswith(bytes.fromhex("a31e1c")):
        raise PrinterError("The driver output does not match the F11 packet header observed in our earlier tests. No data was sent.")
    (directory/'vendor-job.bin').write_bytes(data)
    data,controls = stable_f11_controls(data,config)
    data, eject = ensure_eject_feed(data)
    binary.write_bytes(data)  # Diagnostics retain the exact bytes returned for transmission.
    diagnostics = {"driver":driver,"options":options,"bytes":len(data),"eject":eject,
                   "preview_sha256":hashlib.sha256(png_bytes).hexdigest(),
                   "job_sha256":hashlib.sha256(data).hexdigest(),"header_hex":data[:64].hex(),
                   "landscape_rotated_for_feed":metadata.get("orientation")=="landscape",'controls':controls}
    if actual_pdf:
        diagnostics['geometry'] = geometry
        diagnostics['raster_sha256'] = hashlib.sha256(raster.read_bytes()).hexdigest()
    diagnostics['commanded'] = commanded_geometry(data, approved_box, actual_pdf)
    return data, diagnostics


COMMAND_TOLERANCE_DOTS = 2


def commanded_geometry(data, approved_box, actual_pdf):
    """What the final bytes tell the printer to print, read back from those bytes.

    At Actual size the read-back ink must match the approved preview within two dots on
    every edge, or nothing is sent. Other modes are fitted by the driver, so the result is
    recorded for the problem report but does not block printing.
    """
    try:
        found = F11Job.geometry(data)
    except PrinterError as exc:
        if actual_pdf:
            raise
        return {'error':str(exc)}
    found['tolerance_dots'] = COMMAND_TOLERANCE_DOTS
    found['approved_box_dots'] = list(approved_box) if approved_box else None
    box = found['ink_box_dots']
    if approved_box is None or box is None:
        found['matches_preview'] = approved_box is None and box is None
    else:
        found['edge_differences_dots'] = [b-a for a,b in zip(approved_box,box)]
        found['matches_preview'] = all(abs(d) <= COMMAND_TOLERANCE_DOTS for d in found['edge_differences_dots'])
    if actual_pdf and not found['matches_preview']:
        raise PrinterError('The printer data does not match the approved actual-size preview '
                           f'(read back {box}, expected {list(approved_box) if approved_box else None} dots). '
                           'Nothing was sent. Save a problem report.')
    return found


def render_prepared_pdf(pdf_bytes, directory, cancel, update):
    """Mirror scripts/test-print.sh: exported page -> 203 DPI PNG -> 1-bit."""
    directory = Path(directory)
    source = directory / "prepared.pdf"
    source.write_bytes(pdf_bytes)
    update("Rendering the prepared PDF at 203 DPI for the Rongta F11…")
    run_stage(["pdftoppm", "-f", "1", "-l", "1", "-singlefile",
               "-r", "203", "-png", str(source), str(directory / "page")],
              directory / "pdf-render.stdout", directory / "pdf-render.log",
              cancel, timeout=60)
    with Image.open(directory / "page.png") as image:
        mono = image.convert("1")
    output = directory / "prepared.png"
    mono.save(output, dpi=(203, 203))
    return output.read_bytes(), {
        "dpi": 203, "settings": {"paper": "a4"},
        "orientation": "landscape" if mono.width > mono.height else "portrait",
        "black_pixels": mono.histogram()[0],
    }
