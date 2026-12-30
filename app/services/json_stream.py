"""Entries of a top-level JSON object read one at a time (0.1.424, own module in 0.1.425).

Used for the IGDB game cache (``identity_providers``) and its platform map
(``execution_context``, run in a child process that should not import the whole identity chain).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class ObjectStream:
    """Entries of a top-level JSON object read one at a time (0.1.424).

    ``ascii`` tells, once the file is read, whether its whole text was ASCII. A value that ends
    exactly at the end of the buffer is re-read with more text: a number cut by a chunk boundary
    would otherwise parse as a shorter one.
    """

    def __init__(self, path: Path, chunk: int = 1 << 20):
        self.path = path
        self.chunk = chunk
        self.ascii = True

    def __iter__(self):
        decoder = json.JSONDecoder()
        with self.path.open("r", encoding="utf-8") as handle:
            buf, pos, eof = "", 0, False

            def fill() -> bool:
                nonlocal buf, pos, eof
                data = handle.read(self.chunk)
                if not data:
                    eof = True
                    return False
                self.ascii = self.ascii and data.isascii()
                buf, pos = buf[pos:] + data, 0
                return True

            def skip() -> None:
                nonlocal pos
                while True:
                    while pos < len(buf) and buf[pos] in " \t\r\n":
                        pos += 1
                    if pos < len(buf) or not fill():
                        return

            def expect(char: str) -> None:
                nonlocal pos
                skip()
                if pos >= len(buf) or buf[pos] != char:
                    raise ValueError(f"JSON object: {char!r} expected")
                pos += 1

            def value() -> Any:
                nonlocal pos
                while True:
                    try:
                        parsed, end = decoder.raw_decode(buf, pos)
                    except json.JSONDecodeError:
                        if eof or not fill():
                            raise
                        continue
                    if end >= len(buf) and not eof and fill():
                        continue
                    pos = end
                    return parsed

            expect("{")
            skip()
            if pos < len(buf) and buf[pos] == "}":
                return
            while True:
                skip()
                key = value()
                if not isinstance(key, str):
                    raise ValueError("JSON object: string key expected")
                expect(":")
                skip()
                yield key, value()
                skip()
                if pos < len(buf) and buf[pos] == ",":
                    pos += 1
                    continue
                expect("}")
                return
