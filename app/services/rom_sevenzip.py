"""Read only a bounded 7z directory in a resource-limited child process.

7z SignatureHeader offsets/CRCs: ip7z/7zip DOC/7zFormat.txt.
Only inline names, bounded stream descriptions and Store/LZMA/LZMA2 headers are read.
The seekable reader exposes only the measured prefix and header window.
"""
import json
from pathlib import Path, PurePosixPath
import struct
import subprocess
import sys
import zlib

WINDOW = 65536
MAX_HEADER = 65536
MAX_ARCHIVE = 64 * 1024**3
MAX_ENTRIES = 4096


def header_window(prefix):
    if len(prefix) < 32 or prefix[:6] != b"7z\xbc\xaf\x27\x1c" or prefix[6] != 0:
        raise ValueError('7z_signature')
    if zlib.crc32(prefix[12:32]) != struct.unpack_from('<I', prefix, 8)[0]:
        raise ValueError('7z_start_header_crc')
    offset, size, checksum = struct.unpack_from('<QQI', prefix, 12)
    end = 32 + offset + size
    if not 0 < size <= MAX_HEADER or end > MAX_ARCHIVE:
        raise ValueError('7z_header_budget')
    return max(32, 32 + offset - WINDOW), end, 32 + offset, checksum


def directory(prefix, window, start, end, position, checksum):
    """No network and no payload extraction; unavailable is a truthful fallback."""
    fallback = {'kind':'7z_archive','memberExtensions':None,
                'memberInspectionRequired':True,'payloadVerified':False,
                'directoryInspection':'unavailable'}
    header = window[position-start:]
    if len(window) != end-start or zlib.crc32(header) != checksum:
        return fallback
    # A seekable callback refuses every hole: absent payload bytes are never
    # fabricated as zeroes or fetched implicitly by the directory decoder.
    try:
        import base64
        root = str(Path(__file__).resolve().parents[2])
        code = 'import sys;sys.path.insert(0,sys.argv[1]);from app.services.rom_sevenzip import _child;_child()'
        request = json.dumps({'prefix':base64.b64encode(prefix).decode(),
            'window':base64.b64encode(window).decode(),'start':start,'end':end}).encode()
        proc = subprocess.run([sys.executable,'-I','-B','-c',code,root],
            env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8'}, cwd='/tmp',
            input=request, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=4, check=False)
        if proc.returncode != 0 or len(proc.stdout) > 100 * 1024:
            return fallback
        result = json.loads(proc.stdout)
        if result.get('kind') not in {'7z_directory','unsafe_archive_directory'}:
            return fallback
        return result
    except (OSError, ValueError, subprocess.SubprocessError):
        return fallback


class Reader:
    def __init__(self,data):self.data=data;self.pos=0
    def read(self,size):
        if size<0 or size>len(self.data)-self.pos:raise ValueError('truncated header')
        value=self.data[self.pos:self.pos+size];self.pos+=size;return value
    def byte(self):return self.read(1)[0]
    def uint(self):
        first=self.byte();mask=128;value=0
        for i in range(8):
            if not first&mask:return value|((first&(mask-1))<<(8*i))
            value|=self.byte()<<(8*i);mask>>=1
        return value
    def expect(self,value):
        if self.byte()!=value:raise ValueError('unsupported header layout')
    def done(self):
        if self.pos!=len(self.data):raise ValueError('incomplete header')


def _count(value,maximum=MAX_ENTRIES):
    if not 0<=value<=maximum:raise ValueError('count budget')
    return value


def _bits(r,count):
    raw=r.read((count+7)//8)
    return [bool(raw[i//8]&(128>>(i%8))) for i in range(count)]


def _digests(r,count):
    all_defined=r.byte()
    if all_defined not in (0,1):raise ValueError('digest flags')
    defined=[True]*count if all_defined else _bits(r,count)
    return [struct.unpack('<I',r.read(4))[0] if flag else None for flag in defined]


def _folder(r):
    count=_count(r.uint(),16)
    if not count:raise ValueError('empty coder')
    coders=[];inputs=outputs=0
    for _ in range(count):
        flags=r.byte();length=flags&15
        if not length or flags&192:raise ValueError('unsupported coder flags')
        method=r.read(length)
        incoming,outgoing=(r.uint(),r.uint()) if flags&16 else (1,1)
        if not 1<=incoming<=64 or not 1<=outgoing<=64:raise ValueError('coder streams')
        props=r.read(_count(r.uint(),1024)) if flags&32 else b''
        coders.append((method,props,incoming,outgoing));inputs+=incoming;outputs+=outgoing
    if inputs>64 or outputs>64:raise ValueError('coder streams')
    bound_in=set();bound_out=set()
    for _ in range(outputs-1):
        a,b=r.uint(),r.uint()
        if a>=inputs or b>=outputs or a in bound_in or b in bound_out:raise ValueError('binding')
        bound_in.add(a);bound_out.add(b)
    packed=inputs-(outputs-1)
    if not 1<=packed<=64:raise ValueError('packed count')
    indices=[r.uint() for _ in range(packed)] if packed>1 else list(set(range(inputs))-bound_in)
    if len(set(indices))!=packed or any(i>=inputs or i in bound_in for i in indices):raise ValueError('packed indices')
    final=list(set(range(outputs))-bound_out)
    if len(final)!=1:raise ValueError('final output')
    return {'coders':coders,'outputs':outputs,'final':final[0],'packed':packed,'crc':None}


def _streams(r):
    pack_pos=0;pack_sizes=[];pack_crc=[];folders=[];sizes=None;seen=set()
    while True:
        nid=r.byte()
        if nid==0:break
        if nid in seen:raise ValueError('duplicate stream section')
        seen.add(nid)
        if nid==6:
            pack_pos=r.uint();number=_count(r.uint());r.expect(9)
            pack_sizes=[r.uint() for _ in range(number)];pack_crc=[None]*number
            nid=r.byte()
            if nid==10:pack_crc=_digests(r,number);nid=r.byte()
            if nid!=0:raise ValueError('pack layout')
        elif nid==7:
            r.expect(11);number=_count(r.uint());r.expect(0)
            folders=[_folder(r) for _ in range(number)];r.expect(12)
            for f in folders:
                unpack=[r.uint() for _ in range(f['outputs'])];f['size']=unpack[f['final']]
            nid=r.byte()
            if nid==10:
                crc=_digests(r,number)
                for f,c in zip(folders,crc):f['crc']=c
                nid=r.byte()
            if nid!=0:raise ValueError('unpack layout')
        elif nid==8:
            if not folders:raise ValueError('substreams without folders')
            counts=[1]*len(folders);nid=r.byte()
            if nid==13:counts=[_count(r.uint()) for _ in folders];nid=r.byte()
            _count(sum(counts));sizes=[]
            if nid==9:
                for f,n in zip(folders,counts):
                    values=[r.uint() for _ in range(max(0,n-1))]
                    if sum(values)>f['size']:raise ValueError('substream size')
                    sizes.extend(values+([f['size']-sum(values)] if n else []))
                nid=r.byte()
            else:
                if any(n>1 for n in counts):raise ValueError('missing substream sizes')
                sizes=[f['size'] for f,n in zip(folders,counts) if n]
            if nid==10:
                _digests(r,sum(n for f,n in zip(folders,counts) if not(n==1 and f['crc'] is not None)))
                nid=r.byte()
            if nid!=0:raise ValueError('substream layout')
        else:raise ValueError('unsupported streams')
    if sum(f['packed'] for f in folders)!=len(pack_sizes):raise ValueError('pack mapping')
    if sizes is None:sizes=[f['size'] for f in folders]
    return {'packPos':pack_pos,'packSizes':pack_sizes,'packCrc':pack_crc,'folders':folders,'sizes':sizes}


def _files(r,sizes):
    number=_count(r.uint());props={}
    while True:
        nid=r.byte()
        if nid==0:break
        if nid in props:raise ValueError('duplicate property')
        props[nid]=r.read(r.uint())
    if number and 17 not in props:raise ValueError('missing names')
    names=[]
    if 17 in props:
        names_reader=Reader(props[17]);names_reader.expect(0)
        names=names_reader.read(len(names_reader.data)-1).decode('utf-16-le','strict').split('\0')
        if len(names)!=number+1 or names.pop()!='':raise ValueError('name count')
    empty=_bits(Reader(props[14]),number) if 14 in props else [False]*number
    empty_files=_bits(Reader(props[15]),sum(empty)) if 15 in props else [False]*sum(empty)
    anti=_bits(Reader(props[16]),sum(empty)) if 16 in props else []
    if any(anti):return {'kind':'unsafe_archive_directory','payloadVerified':False}
    attrs=[None]*number
    if 21 in props:
        ar=Reader(props[21]);defined=ar.byte()
        if defined not in (0,1):raise ValueError('attribute flags')
        flags=[True]*number if defined else _bits(ar,number);ar.expect(0)
        attrs=[struct.unpack('<I',ar.read(4))[0] if flag else None for flag in flags];ar.done()
    if len(sizes)!=number-sum(empty):raise ValueError('file/stream mismatch')
    files=[];extensions=set();seen=set();stream=empty_index=0
    for index,name in enumerate(names):
        is_dir=False;amount=0
        if empty[index]:is_dir=not empty_files[empty_index];empty_index+=1
        else:amount=sizes[stream];stream+=1
        attr=attrs[index];kind=((attr>>16)&0o170000) if attr is not None and attr&0x8000 else 0
        if (not name or len(name)>1024 or '\\' in name or ':' in name or name.startswith('/')
            or any(ord(c)<32 or ord(c)==127 for c in name)
            or any(p in {'','.','..'} for p in name.rstrip('/').split('/'))
            or name.rstrip('/').casefold() in seen
            or kind not in {0,0o100000,0o40000} or attr is not None and attr&0x400
            or not 0<=amount<=MAX_ARCHIVE):
            return {'kind':'unsafe_archive_directory','payloadVerified':False}
        seen.add(name.rstrip('/').casefold())
        if not is_dir:
            ext=PurePosixPath(name).suffix.casefold()
            if len(ext)>32:raise ValueError('extension budget')
            extensions.add(ext)
            if len(extensions)>128:raise ValueError('extension budget')
            files.append({'name':name,'size':amount})
    return {'kind':'7z_directory','memberCount':len(files),'memberExtensions':sorted(extensions),
        'members':files[:64],'membersTruncated':len(files)>64,'memberInspectionRequired':True,
        'payloadVerified':False,'directoryInspection':'metadata_only'}


def _header(body):
    r=Reader(body);r.expect(1);sizes=[];result=None;nid=r.byte()
    if nid==2:
        while True:
            key=r.byte()
            if key==0:break
            r.read(r.uint())
        nid=r.byte()
    if nid==4:sizes=_streams(r)['sizes'];nid=r.byte()
    if nid==5:result=_files(r,sizes);nid=r.byte()
    if nid!=0 or result is None:raise ValueError('unsupported header')
    r.done();return result


def _decode(request):
    import base64,lzma
    prefix=base64.b64decode(request['prefix'],validate=True)
    window=base64.b64decode(request['window'],validate=True)
    start=request['start'];end=request['end']
    expected_start,expected_end,pos,crc=header_window(prefix)
    if (start,end)!=(expected_start,expected_end) or len(prefix)>4096 or len(window)!=end-start:
        raise ValueError('metadata budget')
    body=window[pos-start:]
    if zlib.crc32(body)!=crc:raise ValueError('next header CRC')
    if body[:1]==b'\x17':
        r=Reader(body[1:]);streams=_streams(r);r.done()
        if len(streams['folders'])!=1 or len(streams['packSizes'])!=1:raise ValueError('complex header')
        f=streams['folders'][0]
        if len(f['coders'])!=1 or f['size']>1024**2 or f['size']<1:raise ValueError('decoded header budget')
        method,props,incoming,outgoing=f['coders'][0]
        if incoming!=1 or outgoing!=1:raise ValueError('complex header coder')
        position=32+streams['packPos'];size=streams['packSizes'][0]
        if size>MAX_HEADER or position+size>pos:raise ValueError('packed header budget')
        if start<=position and position+size<=end:packed=window[position-start:position-start+size]
        elif 0<=position and position+size<=len(prefix):packed=prefix[position:position+size]
        else:raise ValueError('encoded header outside measured window')
        if streams['packCrc'][0] is not None and zlib.crc32(packed)!=streams['packCrc'][0]:raise ValueError('packed CRC')
        if method==b'\x00' and not props:decoded=packed
        else:
            if method==b'\x03\x01\x01' and len(props)==5 and props[0]<225:
                prop=props[0];dictionary=struct.unpack('<I',props[1:])[0]
                filters=[{'id':lzma.FILTER_LZMA1,'dict_size':max(4096,dictionary),
                    'lc':prop%9,'lp':prop//9%5,'pb':prop//45}]
            elif method==b'\x21' and len(props)==1 and props[0]<40:
                dictionary=(2|(props[0]&1))<<((props[0]//2)+11)
                filters=[{'id':lzma.FILTER_LZMA2,'dict_size':dictionary}]
            else:raise ValueError('unsupported or encrypted header method')
            if dictionary>16*1024**2:raise ValueError('dictionary budget')
            decoder=lzma.LZMADecompressor(format=lzma.FORMAT_RAW,filters=filters)
            decoded=decoder.decompress(packed,max_length=f['size']+1)
        if len(decoded)!=f['size']:raise ValueError('decoded header size')
        if f['crc'] is not None and zlib.crc32(decoded)!=f['crc']:raise ValueError('decoded CRC')
        body=decoded
    return _header(body)


def _child():
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(192*1024**2,192*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU,(2,2))
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    request=json.loads(sys.stdin.buffer.read(200*1024))
    print(json.dumps(_decode(request),ensure_ascii=True))
