#!/usr/bin/env python3
"""Offline integration: real PDF -> app -> official driver -> independent RT/Huffman decode.

Never connects to Bluetooth or prints. Optional ARM execution uses an external QEMU/sysroot.
"""
import argparse
import io
import json
import shutil
from pathlib import Path
import struct
import sys
import threading
from unittest.mock import patch
import zlib

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageOps
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
import converter
from printer_driver import F11Actual as f11_actual
import printer_driver
from printer_service import DEFAULTS


def packets(stream):
    offset=0
    while offset < len(stream):
        assert stream[offset:offset+4]==bytes.fromhex('a31e1c00')
        outer,=struct.unpack_from('<H',stream,offset+4)
        size,=struct.unpack_from('<H',stream,offset+9)
        end=offset+11+size
        assert outer==size+5 and end+4<=len(stream)
        assert struct.unpack_from('<I',stream,end)[0]==zlib.crc32(stream[offset+6:end],0x76953521)
        yield stream[offset+8],stream[offset+11:end]
        offset=end+4
    assert offset==len(stream)


def tree(data):
    count=len(data)//4
    pre=struct.unpack('<'+'H'*count,data[:count*2])
    middle=struct.unpack('<'+'H'*count,data[count*2:])
    def build(p,m):
        value=p[0];cut=m.index(value)
        return value if len(p)==1 else (build(p[1:cut+1],m[:cut]),build(p[cut+1:],m[cut+1:]))
    return build(pre,middle)


def decoded_geometry(stream):
    rows=[];root=None
    for command,data in packets(stream):
        if command==14:root=tree(data)
        if command==13:
            seq,inner,mode,stride=struct.unpack_from('<HHBH',data)
            assert inner==len(data)-4 and mode==17 and data[7:11]==bytes(4)
            bits=data[12:];node=root;out=bytearray()
            for i in range(len(bits)*8-data[11]):
                node=node[(bits[i//8]>>(7-i%8))&1]
                if isinstance(node,int):out.append(node);node=root
            assert node==root
            rows.append((seq,stride,bytes(out)))
    # The pinned vendor produces an empty packet and a short first blank raster row.
    # Do not invent that missing byte. Measure only complete subsequent rows, at
    # their original row coordinates. Row zero is outside the printable ink area.
    assert rows[0][0]==0 and rows[0][2]==b''
    assert rows[1][0]==1 and len(rows[1][2])==rows[1][1]-1
    valid=rows[2:]
    assert len(valid)==f11_actual.RASTER_SIZE[1]-1
    assert all(seq==i+2 and len(data)==stride==201 for i,(seq,stride,data) in enumerate(valid))
    image=ImageOps.invert(Image.frombytes('1',(1608,len(valid)),b''.join(x[2] for x in valid)).convert('L'))
    box=f11_actual.ink_box(image)
    return (box[0],box[1]+1,box[2],box[3]+1),image


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--vendor-dir',type=Path,required=True,help='Extracted Rongta_Portable_Printer_Linux_Driver directory')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--qemu',type=Path)
    p.add_argument('--sysroot',type=Path)
    p.add_argument('--repeats',type=int,default=10)
    args=p.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    variants=['debian12_x64']+(['aarch64'] if args.qemu else [])
    reports=[];original_run=printer_driver.run_stage
    for architecture in variants:
        arch_dir=args.output/architecture;arch_dir.mkdir(exist_ok=True)
        binary=arch_dir/'rastertoRtPortable'
        shutil.copyfile(args.vendor_dir/'filter'/architecture/'rastertoRtPortable',binary)
        binary.chmod(0o755)
        ppd=args.vendor_dir/'ppd/F11.ppd'
        driver={'ready':True,'filter':str(binary),'ppd':str(ppd),'cupsfilter':'unused-for-actual-pdf',
                'information':printer_driver.ppd_information(ppd)}
        def stage(command,*a,**kw):
            if architecture=='aarch64':
                command=[str(args.qemu),'-L',str(args.sysroot),'-E',
                         'LD_LIBRARY_PATH='+str(args.sysroot/'usr/lib/aarch64-linux-gnu'),*command]
            return original_run(command,*a,**kw)
        cases=[('portrait',A4,40,70,8,101),
               *[(f'portrait-repeat-{i}',A4,40,70,8,101) for i in range(1,args.repeats)],
               ('moved',A4,70,140,8,101),('landscape',landscape(A4),50,40,8,101),
               ('light-folded',A4,40,70,1,103),('dark',A4,40,70,15,101)]
        hashes={}
        for name,paper,x,y,density,media in cases:
            folder=args.output/architecture/name;folder.mkdir(parents=True,exist_ok=True)
            source=folder/'source.pdf';pdf=canvas.Canvas(str(source),pagesize=paper,invariant=1)
            pdf.rect(x*mm,y*mm,100*mm,50*mm,fill=1,stroke=0);pdf.showPage();pdf.save()
            original=converter.render_actual_pdf(source,1,folder)
            settings=converter.Settings(size='actual',mode='threshold',sharpen=False,across=0.9,along=0.8,layout='page',scale_marks=False)
            meta=converter.export_result(original,settings,folder)
            png=(folder/'thermal.png').read_bytes()
            approved=Image.open(io.BytesIO(png))
            if approved.width>approved.height:approved=approved.transpose(Image.Transpose.ROTATE_90)
            expected=f11_actual.ink_box(approved)
            with patch('printer_driver.find_driver',return_value=driver),patch('printer_driver.run_stage',side_effect=stage):
                data,info=printer_driver.prepare_job(png,meta,DEFAULTS|{'density':density,'media':media},folder/'driver',threading.Event(),lambda _:None)
            assert (folder/'driver/job.bin').read_bytes()==data
            actual,decoded=decoded_geometry(data)
            assert all(abs(a-b)<=2 for a,b in zip(actual,expected)),(architecture,name,actual,expected)
            if name.startswith('portrait-repeat'):assert info['job_sha256']==hashes['portrait']
            hashes[name]=info['job_sha256'];decoded.save(folder/'decoded-valid-rows.png')
            row={'architecture':architecture,'case':name,'expected_bbox':expected,'decoded_bbox':actual,
                 'size_mm':[round((actual[2]-actual[0])*25.4/203,4),round((actual[3]-actual[1])*25.4/203,4)],
                 'job_sha256':info['job_sha256'],'filter_sha256':info['geometry']['filter_sha256']}
            reports.append(row);print(json.dumps(row),flush=True)
            (args.output/'results.json').write_text(json.dumps({'passed':len(reports),'cases':reports,
                'limitation':'First blank raster row is not decoded; no physical printing or Bluetooth tested.'},indent=2)+'\n')
    print(f'PASS: {len(reports)} real driver jobs, geometry within two dots, repeated jobs identical within each architecture.',flush=True)


if __name__=='__main__':main()
