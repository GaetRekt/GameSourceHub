"""Bounded catalogue validation, cached across restarts by full filesystem identity."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import tempfile
from app.services.catalog_audit import iter_catalog_items


def fingerprint(path: Path):
    s=path.stat()
    return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns]


def count(path: Path, *, cache_root: Path) -> int | None:
    try:
        before=fingerprint(path)
        cache=cache_root/(hashlib.sha256(str(path.resolve()).encode()).hexdigest()+'.json')
        try:
            if cache.stat().st_size<2048:
                cached=json.loads(cache.read_text())
                n=cached.get('count')
                if cached.get('version')==1 and cached.get('fingerprint')==before and isinstance(n,int) and not isinstance(n,bool) and n>=0:
                    return n
        except (OSError,ValueError,TypeError,AttributeError):pass
        try:
            header,rows=iter_catalog_items(path,validate_tail=True)
            if header.get('schema')!='gamesourcehub-manifest-v1':return None
            n=sum(1 for _ in rows)
        except ValueError:
            # Legacy compact layouts remain supported, but never load huge files.
            if before[2]>8*1024*1024:return None
            raw=json.loads(path.read_text())
            if not isinstance(raw,dict) or raw.get('schema')!='gamesourcehub-manifest-v1' or not isinstance(raw.get('items'),list):return None
            n=len(raw['items'])
        if fingerprint(path)!=before:return None
        try:
            cache_root.mkdir(parents=True,exist_ok=True)
            fd,name=tempfile.mkstemp(prefix='count-',dir=cache_root)
            try:
                with os.fdopen(fd,'w') as stream:
                    json.dump({'version':1,'fingerprint':before,'count':n},stream)
                    stream.flush();os.fsync(stream.fileno())
                os.replace(name,cache)
            finally:Path(name).unlink(missing_ok=True)
        except OSError:pass  # A cache write failure must not invalidate good data.
        return n
    except (OSError,ValueError,TypeError):return None


def probe(path: Path) -> dict:
    """Bounded metadata/presence check, never an integrity or exact-count claim."""
    from app.services.catalog_audit import _find_items_array
    try:
        offset,header=_find_items_array(path)
        def presence(stream):
            while True:
                raw=stream.read(4096)
                if not raw:return None
                text=raw.lstrip()
                if text:return 0 if text[:1]==b']' else 1 if text[:1]==b'{' else None
        with path.open('rb') as stream:
            stream.seek(offset);items=presence(stream)
            games=None
            if header.get('schema')=='gamesourcehub-index-v1':
                stream.seek(offset);marker=b'\n  "games": ';buffer=b''
                while True:
                    chunk=stream.read(1024*1024)
                    if not chunk:break
                    buffer+=chunk;idx=buffer.find(marker)
                    if idx>=0:
                        stream.seek(stream.tell()-len(buffer)+idx+len(marker))
                        opening=stream.read(1)
                        while opening and opening.isspace():opening=stream.read(1)
                        if opening==b'[':games=presence(stream)
                        break
                    buffer=buffer[-len(marker):]
        return {**header,'_itemsPresence':items,'_gamesPresence':games}
    except (OSError,ValueError,TypeError):
        try:
            if path.stat().st_size<=8*1024*1024:
                raw=json.loads(path.read_text())
                if isinstance(raw,dict):
                    return {**{k:v for k,v in raw.items() if k not in {'items','games'}},
                        '_itemsPresence':int(bool(raw['items'])) if isinstance(raw.get('items'),list) else None,
                        '_gamesPresence':int(bool(raw['games'])) if isinstance(raw.get('games'),list) else None}
        except (OSError,ValueError):pass
        return {}


def note_header_only_change(path: Path, old_stamp: str, *, cache_root: Path) -> bool:
    """Advance a validated count only for a writer proving rows unchanged."""
    cache=cache_root/(hashlib.sha256(str(path.resolve()).encode()).hexdigest()+'.json')
    try:
        if cache.stat().st_size>=2048:return False
        cached=json.loads(cache.read_text());before=cached.get('fingerprint')
        if cached.get('version')!=1 or not isinstance(before,list) or len(before)!=5 or f'{before[3]}:{before[2]}'!=old_stamp:return False
        n=cached.get('count')
        if not isinstance(n,int) or isinstance(n,bool) or n<0:return False
        cached['fingerprint']=fingerprint(path)
        fd,name=tempfile.mkstemp(prefix='count-',dir=cache_root)
        try:
            with os.fdopen(fd,'w') as stream:
                json.dump(cached,stream);stream.flush();os.fsync(stream.fileno())
            os.replace(name,cache)
        finally:Path(name).unlink(missing_ok=True)
        return True
    except (OSError,ValueError,TypeError,AttributeError):return False
