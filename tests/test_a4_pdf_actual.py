"""Physical PDF geometry at the application boundary; no printer or Bluetooth needed."""
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4, landscape, A3
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

import converter
from printer_driver import F11Actual as f11_actual
import printer_driver
from printer_service import DEFAULTS, PrinterService
import test_app


def a4_pdf(pagesize=A4, x=40, y=70, width=100, height=50, pages=1):
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer,pagesize=pagesize,invariant=1)
    for _ in range(pages):
        pdf.rect(x*mm,y*mm,width*mm,height*mm,fill=1,stroke=0)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


class A4PDFTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # These tests cover the keep-on-page layout; test_actual_robust.py covers the default top layout.
        self.settings = converter.Settings(size='actual',mode='threshold',sharpen=False,layout='page',scale_marks=False)

    def render(self, data, page=1):
        source = self.root/'source.pdf'
        source.write_bytes(data)
        return converter.render_actual_pdf(source,page,self.root)

    def test_preserves_rectangle_dimensions_and_original_position(self):
        image = self.render(a4_pdf())
        mono,meta = converter.prepare_actual_pdf(image,self.settings)
        box = f11_actual.ink_box(mono)
        expected = (40,177,140,227)  # PDF coordinates start at bottom; bitmap starts at top.
        for pixel,millimetres in zip(box,expected):
            self.assertAlmostEqual(pixel*25.4/203,millimetres,delta=0.2)
        self.assertEqual(mono.size,f11_actual.PAGE_SIZE)
        self.assertEqual(meta['size_contract'],f11_actual.CONTRACT)
        self.assertTrue(meta['preserve_pdf_positions'])
        self.assertEqual(meta['correction'],[1,1])

    def test_old_corrections_crop_margin_rotation_and_position_cannot_change_pdf_geometry(self):
        image = self.render(a4_pdf())
        base,_ = converter.prepare_actual_pdf(image,self.settings)
        for changes in ({'across':0.95,'along':0.8},{'crop':True,'margin':25},
                        {'position':'top','rotation':90,'orientation':'landscape'}):
            mono,meta = converter.prepare_actual_pdf(image,replace(self.settings,**changes))
            self.assertEqual(mono.tobytes(),base.tobytes(),changes)
            self.assertTrue(meta['actual_size'])

    def test_landscape_and_pdf_rotation_preserve_native_dimensions(self):
        reader = PdfReader(io.BytesIO(a4_pdf()));writer = PdfWriter()
        writer.add_page(reader.pages[0].rotate(90));out = io.BytesIO();writer.write(out)
        for data in (a4_pdf(landscape(A4),x=50,y=40),out.getvalue()):
            image = self.render(data)
            mono,meta = converter.prepare_actual_pdf(image,self.settings)
            self.assertEqual(meta['orientation'],'landscape')
            self.assertEqual(mono.size,f11_actual.PAGE_SIZE[::-1])
            driver = f11_actual.driver_raster(mono.transpose(Image.Transpose.ROTATE_90))
            self.assertEqual(driver.size,f11_actual.RASTER_SIZE)

    def test_non_a4_and_cropped_page_are_rejected_without_shrinking(self):
        with self.assertRaisesRegex(converter.ConversionError,'A4 PDF'):
            self.render(a4_pdf(A3))
        reader = PdfReader(io.BytesIO(a4_pdf()));writer=PdfWriter()
        page = reader.pages[0];page.cropbox.upper_right=(500,700);writer.add_page(page)
        out=io.BytesIO();writer.write(out)
        with self.assertRaisesRegex(converter.ConversionError,'cropped page'):
            self.render(out.getvalue())

    def test_edge_ink_is_rejected_but_a_blank_a4_is_valid(self):
        for x,y in ((130,70),(40,245),(40,0)):
            with self.assertRaisesRegex(converter.ConversionError,'outside the F11 print area'):
                converter.prepare_actual_pdf(self.render(a4_pdf(x=x,y=y)),self.settings)
        image = self.render(a4_pdf(width=0,height=0))
        mono,meta = converter.prepare_actual_pdf(image,self.settings)
        self.assertEqual(meta['black_pixels'],0)
        self.assertTrue(meta['warnings'])

    def test_repeated_exports_have_identical_geometry_and_no_second_pdf_render(self):
        image = self.render(a4_pdf())
        hashes=[]
        with patch('printer_driver.render_prepared_pdf',side_effect=AssertionError('second render')):
            for n in range(2):
                folder=self.root/str(n)
                meta=converter.export_result(image,self.settings,folder)
                hashes.append(meta['preview_sha256'])
        self.assertEqual(hashes[0],hashes[1])
        self.assertEqual((self.root/'0/thermal.pdf').read_bytes(),(self.root/'1/thermal.pdf').read_bytes())
        rerendered=self.render((self.root/'0/thermal.pdf').read_bytes())
        original_box=f11_actual.ink_box(image)
        for a,b in zip(f11_actual.ink_box(rerendered),original_box):
            self.assertLessEqual(abs(a-b),1)

    def test_requested_page_and_detail_comparison(self):
        image=self.render(a4_pdf(pages=2),page=2)
        with self.assertRaisesRegex(converter.ConversionError,'whole PDF page'):
            converter.export_result(image,replace(self.settings,page=2),self.root/'out',{'x':50,'y':50})

    def test_cache_cannot_reuse_a_job_from_a_different_size_contract(self):
        legacy=(b'same image',{'dpi':203},b'pdf')
        actual=(b'same image',{'dpi':203,'size_contract':f11_actual.CONTRACT},b'pdf')
        self.assertNotEqual(PrinterService.job_key(legacy,DEFAULTS),PrinterService.job_key(actual,DEFAULTS))


class A4HTTPTests(unittest.TestCase):
    setUp=test_app.HTTPTests.setUp
    tearDown=test_app.HTTPTests.tearDown
    request=test_app.HTTPTests.request

    def test_real_upload_convert_ignores_browser_corrections_and_preserves_positions(self):
        status,_,body=self.request('POST','/api/upload',a4_pdf(),self.headers|{'X-Filename':'rectangle.pdf'})
        self.assertEqual(status,200,body);job=json.loads(body)
        hashes=[]
        for correction in ({'across':1,'along':1},{'across':0.9529,'along':0.88}):
            settings={'size':'actual','mode':'threshold',**correction}
            status,_,body=self.request('POST','/api/convert',json.dumps({'id':job['id'],'settings':settings}),self.headers)
            self.assertEqual(status,200,body);result=json.loads(body)
            self.assertEqual(result['size_contract'],f11_actual.CONTRACT)
            hashes.append(result['preview_sha256'])
        self.assertEqual(hashes[0],hashes[1])

    def test_api_rejects_edge_ink_and_does_not_return_printable_result(self):
        _,_,body=self.request('POST','/api/upload',a4_pdf(x=130),self.headers)
        job=json.loads(body)
        status,_,body=self.request('POST','/api/convert',json.dumps({'id':job['id'],'settings':{'size':'actual','layout':'page'}}),self.headers)
        self.assertEqual(status,400,body)
        self.assertIn('has not been shrunk',json.loads(body)['error'])


class RasterTests(unittest.TestCase):
    def test_driver_control_variation_is_normalised_without_touching_image_packets(self):
        prefix=printer_driver.packet(17,b'\x00')+printer_driver.packet(7,b'\x10')
        image=printer_driver.packet(11,b'')+printer_driver.packet(13,b'image')+printer_driver.packet(12,b'')
        jobs=[]
        for varying,feed_mm in ((8,19),(15,192),(0,65535)):
            import struct
            data=prefix+printer_driver.packet(4,bytes([3,8,varying]))+image+printer_driver.packet(8,b'\x01'+struct.pack('<H',feed_mm))
            checked,info=printer_driver.stable_f11_controls(data,DEFAULTS)
            self.assertIn(image,checked)
            self.assertEqual(printer_driver.packets(checked)[-1][3],b'\x01\x3c\x00')
            jobs.append(checked)
        self.assertEqual(jobs[0],jobs[1]);self.assertEqual(jobs[1],jobs[2])
        for bad in (b'bad',prefix+printer_driver.packet(4,b'\x03\x0f\x08')+image):
            with self.assertRaises(printer_driver.PrinterError):
                printer_driver.stable_f11_controls(bad,DEFAULTS)

    def test_unknown_driver_and_bad_page_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'filter';path.write_bytes(b'unknown')
            with self.assertRaisesRegex(printer_driver.PrinterError,'checked Rongta'):
                f11_actual.profile({'filter':str(path),'ppd':str(path)})
        with self.assertRaises(printer_driver.PrinterError):
            f11_actual.driver_raster(Image.new('1',(100,100),1))

    def test_raster_roundtrips_through_real_cups_reader_with_exact_pixels(self):
        # Uses the stable CUPS reader, not a parser mirroring our writer.
        import ctypes as c
        import ctypes.util
        library=ctypes.util.find_library('cups')
        if not library:self.skipTest('CUPS runtime not installed')
        cups=c.CDLL(library)
        cups.cupsRasterOpen.argtypes=[c.c_int,c.c_int];cups.cupsRasterOpen.restype=c.c_void_p
        cups.cupsRasterReadHeader2.argtypes=[c.c_void_p,c.c_void_p]
        cups.cupsRasterReadPixels.argtypes=[c.c_void_p,c.c_void_p,c.c_uint]
        cups.cupsRasterClose.argtypes=[c.c_void_p]
        import struct
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'page.raster';image=Image.new('L',f11_actual.RASTER_SIZE,255)
            image.paste(0,(100,200,400,600))
            f11_actual.write_raster(image,path,threading.Event())
            with path.open('rb') as stream:
                raster=cups.cupsRasterOpen(stream.fileno(),0)
                try:
                    header=c.create_string_buffer(1796)
                    self.assertEqual(cups.cupsRasterReadHeader2(raster,header),1)
                    self.assertEqual(struct.unpack_from('=II',header.raw,276),(203,203))
                    self.assertEqual(struct.unpack_from('=II',header.raw,372),f11_actual.RASTER_SIZE)
                    pixels=c.create_string_buffer(image.width*image.height)
                    self.assertEqual(cups.cupsRasterReadPixels(raster,pixels,len(pixels)),len(pixels))
                    self.assertEqual(pixels.raw,image.tobytes())
                    self.assertEqual(cups.cupsRasterReadHeader2(raster,header),0)
                finally:cups.cupsRasterClose(raster)

    def test_cancellation_prevents_finishing_raster(self):
        from bluetooth_link import Cancelled
        cancel=threading.Event();cancel.set()
        with tempfile.TemporaryDirectory() as directory,self.assertRaises(Cancelled):
            f11_actual.write_raster(Image.new('L',f11_actual.RASTER_SIZE,255),Path(directory)/'page.raster',cancel)
