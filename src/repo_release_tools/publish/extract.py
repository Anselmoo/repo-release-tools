"""Find readable text inside archives, images, PDF files and notebooks. No I/O.

The content rules read one line at a time. A name in the author field of a photo or in a file
of a wheel would pass them unseen. :func:`extract` turns such content into named texts.

It only ever adds findings. An archive or an image still counts as not checked, so a person
has to look at a new one, whatever was read here. Data that is broken, encrypted or too large
ends the search quietly for that reason.
"""

from __future__ import annotations

import base64
import bz2
import io
import json
import lzma
import re
import struct
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import PurePosixPath
from typing import NamedTuple, Protocol

MAX_BYTES = 64 * 1024 * 1024
"""Unpacked bytes that are read for one file of the repository."""
MAX_DEPTH = 4
"""Archives inside archives that are opened."""
MAX_MEMBERS = 20_000
"""Archive members that are read for one file of the repository."""
_XZ_MEMORY = 128 * 1024 * 1024

_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_ERRORS = (
    AttributeError,
    EOFError,
    IndexError,
    KeyError,
    NotImplementedError,
    OSError,
    RecursionError,
    RuntimeError,
    TypeError,
    ValueError,
    lzma.LZMAError,
    struct.error,
    tarfile.TarError,
    zipfile.BadZipFile,
    zlib.error,
)

_UTF8_RUN_RE = re.compile(rb"(?:[\t\x20-\x7e]|[\xc3-\xf4][\x80-\xbf]{1,3}){4,}")
_UTF16_RUN_RE = re.compile(rb"(?:[\x20-\x7e]\x00){4,}")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)endstream", re.DOTALL)
_PDF_FIELD_RE = re.compile(
    rb"/(?:Title|Author|Subject|Keywords|Creator|Producer|Company|Manager)\s*"
    rb"(\((?:\\.|[^\\()]|\((?:\\.|[^\\()])*\))*\)|<[0-9A-Fa-f\s]*>)",
    re.DOTALL,
)
_PDF_ESCAPE_RE = re.compile(rb"\\([0-7]{1,3}|\r\n|.)", re.DOTALL)
_XMP_RE = re.compile(rb"<x:xmpmeta.*?</x:xmpmeta>", re.DOTALL)


class Part(NamedTuple):
    """One text found inside a file.

    Attributes:
        name: Where it was found, relative to the file, such as ``pkg/METADATA``.
        text: The text.
    """

    name: str
    text: str


type _Unpack = Callable[[bytes], bytes]
"""Inflate zlib data within the limits of the whole file, or raise ``ValueError``."""


class _Decompressor(Protocol):
    """The part of the standard decompressors that is used."""

    @property
    def unused_data(self) -> bytes:
        """Data after the end of the compressed stream."""

    def decompress(self, data: bytes, max_length: int, /) -> bytes:
        """Return at most *max_length* bytes."""


_COMPRESSED: tuple[tuple[bytes, Callable[[], _Decompressor]], ...] = (
    (b"\x1f\x8b", lambda: zlib.decompressobj(wbits=31)),
    (b"BZh", bz2.BZ2Decompressor),
    (b"\xfd7zXZ\x00", lambda: lzma.LZMADecompressor(memlimit=_XZ_MEMORY)),
)


def decode(content: bytes) -> str | None:
    """Return *content* as text, or ``None`` when it is binary or not UTF-8."""
    if b"\0" in content:
        return None
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _strings(data: bytes) -> list[str]:
    """Return the readable runs of binary *data*, in UTF-8 and in UTF-16."""
    return [
        *(run.decode("utf-8", "replace") for run in _UTF8_RUN_RE.findall(data)),
        *(run.decode("utf-16-le") for run in _UTF16_RUN_RE.findall(data)),
    ]


def _is_image(media_type: str) -> bool:
    """Return whether a notebook keeps content of *media_type* as Base64."""
    return media_type.startswith(("image/", "application/pdf")) and media_type != "image/svg+xml"


def _json_strings(value: object) -> Iterator[str]:
    """Yield every string in *value*; a list of strings is one text, as notebooks store it.

    Images are left out, because Base64 is no text.
    """
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if not _is_image(key):
                yield from _json_strings(item)
    elif isinstance(value, list):
        if all(isinstance(item, str) for item in value):
            yield "".join(value)
        else:
            for item in value:
                yield from _json_strings(item)


def _images(value: object) -> Iterator[bytes]:
    """Yield the binary data that a notebook cell keeps as Base64 under a media type."""
    if isinstance(value, dict):
        for key, item in value.items():
            if _is_image(key):
                with suppress(TypeError, ValueError):
                    yield base64.b64decode("".join(item))
            else:
                yield from _images(item)
    elif isinstance(value, list):
        for item in value:
            yield from _images(item)


def _png_texts(data: bytes, unpack: _Unpack) -> Iterator[str]:
    """Yield the text chunks and the EXIF strings of a PNG file."""
    position = 8
    while position + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[position : position + 8])
        chunk = data[position + 8 : position + 8 + size]
        position += size + 12
        if kind == b"eXIf":
            yield from _strings(chunk)
        elif kind == b"tEXt":
            yield chunk.replace(b"\0", b": ", 1).decode("latin-1")
        elif kind == b"zTXt":
            key, _, packed = chunk.partition(b"\0")
            text = unpack(packed[1:])
            yield f"{key.decode('latin-1')}: {text.decode('latin-1')}"
        elif kind == b"iTXt":
            key, _, rest = chunk.partition(b"\0")
            _, _, body = rest[2:].partition(b"\0")
            _, _, text = body.partition(b"\0")
            if rest[:1] == b"\1":
                text = unpack(text)
            yield f"{key.decode('latin-1')}: {text.decode('utf-8', 'replace')}"


def _jpeg_texts(data: bytes, _unpack: _Unpack) -> Iterator[str]:
    """Yield the readable strings of the comment and application segments of a JPEG file."""
    position = 2
    while position + 4 <= len(data) and data[position] == 0xFF:
        marker, size = struct.unpack(">BH", data[position + 1 : position + 4])
        if marker == 0xDA:  # The image data starts here.
            return
        if marker == 0xFE or 0xE0 <= marker <= 0xEF:
            yield from _strings(data[position + 4 : position + 2 + size])
        position += 2 + size


def _pdf_string(raw: bytes) -> str:
    """Decode a literal ``(...)`` or hexadecimal ``<...>`` string of a PDF file."""

    def unescape(match: re.Match[bytes]) -> bytes:
        code = match[1]
        if code[:1].isdigit():
            return bytes([int(code, 8) & 0xFF])
        named = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
        return b"" if code in (b"\n", b"\r", b"\r\n") else named.get(code, code)

    if raw.startswith(b"("):
        value = _PDF_ESCAPE_RE.sub(unescape, raw[1:-1])
    else:
        digits = b"".join(raw[1:-1].split()).decode("ascii")
        value = bytes.fromhex(digits + "0" * (len(digits) % 2))
    if value.startswith((b"\xfe\xff", b"\xff\xfe")):
        return value.decode("utf-16", "replace")
    return value.removeprefix(b"\xef\xbb\xbf").decode("utf-8", "replace")


def _pdf_texts(data: bytes, unpack: _Unpack) -> Iterator[str]:
    """Yield the document information and the XMP metadata of a PDF file, not its pages."""
    sources = [data]
    for packed in _PDF_STREAM_RE.findall(data):
        try:
            sources.append(unpack(packed))
        except zlib.error:
            continue
        except ValueError:  # Too large. What was unpacked so far is still searched.
            break
    for source in sources:
        yield from (_pdf_string(raw) for raw in _PDF_FIELD_RE.findall(source))
        yield from (packet.decode("utf-8", "replace") for packet in _XMP_RE.findall(source))


_METADATA: tuple[tuple[bytes, Callable[[bytes, _Unpack], Iterator[str]]], ...] = (
    (b"\x89PNG\r\n\x1a\n", _png_texts),
    (b"\xff\xd8\xff", _jpeg_texts),
    (b"%PDF-", _pdf_texts),
)


class _Extractor:
    """Walk through one file and everything packed in it, within fixed limits."""

    def __init__(self) -> None:
        """Start with nothing read."""
        self.parts: list[Part] = []
        self._bytes_left = MAX_BYTES
        self._members_left = MAX_MEMBERS

    @property
    def _limit(self) -> int:
        """Bytes to read at most: one more than allowed, so that :meth:`_take` notices."""
        return max(self._bytes_left, 0) + 1

    def _take(self, size: int) -> None:
        """Count *size* unpacked bytes.

        Raises:
            ValueError: Beyond the limit.
        """
        self._bytes_left -= size
        if self._bytes_left < 0:
            raise ValueError("the unpacked content is too large")

    def _unpack(self, data: bytes) -> bytes:
        """Inflate zlib *data* and count it.

        Raises:
            ValueError: Beyond the limit.
        """
        content = zlib.decompressobj().decompress(data, self._limit)
        self._take(len(content))
        return content

    def _count(self) -> None:
        """Count one archive member or compressed stream.

        Raises:
            ValueError: Beyond the limit.
        """
        self._members_left -= 1
        if self._members_left < 0:
            raise ValueError("the archive has too many members")

    def _member(self, name: str) -> None:
        """Count one archive member and keep its name; raises as :meth:`_count` does."""
        self._count()
        self.parts.append(Part(name, ""))

    def _inner(self, name: str, data: bytes, depth: int) -> None:
        """Keep the text of an inner file and look into it."""
        text = decode(data)
        if text:
            self.parts.append(Part(name, text))
        if depth < MAX_DEPTH:
            self.walk(name, data, depth + 1)

    def _zip(self, prefix: str, data: bytes, depth: int) -> None:
        """Read the members and the comments of a ZIP file."""
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            comments = [archive.comment, *(info.comment for info in infos)]
            self._metadata(prefix, [raw.decode("utf-8", "replace") for raw in comments])
            for info in infos:
                name = prefix + info.filename
                self._member(name)
                if info.is_dir() or info.compress_type not in _ZIP_METHODS or info.flag_bits & 1:
                    continue
                with archive.open(info) as stream:
                    content = stream.read(self._limit)
                self._take(len(content))
                self._inner(name, content, depth)

    def _tar(self, prefix: str, data: bytes, depth: int) -> None:
        """Read the members of a tar file and who owned them."""
        owners: dict[str, None] = {}
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                name = prefix + member.name
                self._member(name)
                values = (member.uname, member.gname, member.linkname)
                owners.update(dict.fromkeys([*values, *member.pax_headers.values()]))
                if member.isreg() and (stream := archive.extractfile(member)):
                    content = stream.read(self._limit)
                    self._take(len(content))
                    self._inner(name, content, depth)
        self._metadata(prefix, list(owners))

    def _compressed(
        self, prefix: str, name: str, data: bytes, new: Callable[[], _Decompressor], depth: int
    ) -> None:
        """Unpack a gzip, bzip2 or xz file, whose streams may follow each other."""
        chunks: list[bytes] = []
        while data:
            self._count()
            decompressor = new()
            try:
                chunk = decompressor.decompress(data, self._limit)
            except _ERRORS:
                if not chunks:
                    raise
                break  # Padding after the last stream.
            self._take(len(chunk))
            chunks.append(chunk)
            data = decompressor.unused_data
        content = b"".join(chunks)
        if content[257:262] == b"ustar":
            self._tar(prefix, content, depth)
        else:
            self._inner(prefix + (PurePosixPath(name).stem or "content"), content, depth)

    def _notebook(self, prefix: str, data: bytes, depth: int) -> None:
        """Read the cells of a Jupyter notebook as the text a person sees."""
        document = json.loads(data)
        cells = document.pop("cells")
        self._metadata(prefix, list(_json_strings(document)))
        for number, cell in enumerate(cells, 1):
            name = f"{prefix}cell {number}"
            self.parts.append(Part(name, "\n".join(_json_strings(cell.pop("source", "")))))
            self.parts.append(Part(f"{name} output", "\n".join(_json_strings(cell))))
            for index, image in enumerate(_images(cell), 1):
                self._take(len(image))
                self._inner(f"{name} image {index}", image, depth)

    def _metadata(self, prefix: str, texts: list[str]) -> None:
        """Keep *texts* as one part, a line for each."""
        text = "\n".join(filter(None, texts))
        if text:
            self.parts.append(Part(f"{prefix}<metadata>", text))

    def walk(self, name: str, data: bytes, depth: int) -> None:
        """Look into *data*, the content of *name*. Broken content ends the search in it."""
        prefix = f"{name}!/" if depth else ""
        try:
            if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
                self._zip(prefix, data, depth)
            elif data[257:262] == b"ustar":
                self._tar(prefix, data, depth)
            elif name.lower().endswith(".ipynb"):
                self._notebook(prefix, data, depth)
            for magic, new in _COMPRESSED:
                if data.startswith(magic):
                    self._compressed(prefix, name, data, new, depth)
            for magic, read in _METADATA:
                if data.startswith(magic):
                    texts: list[str] = []
                    try:
                        texts.extend(read(data, self._unpack))
                    finally:  # Broken or too large: search what came before.
                        self._metadata(prefix, texts)
        except _ERRORS:
            return


def extract(path: str, content: bytes) -> list[Part]:
    """Return the names and texts found inside the file *path*.

    Read are ZIP files such as wheels and office documents, tar, gzip, bzip2 and xz files,
    the cells and outputs of notebooks, and the metadata of PNG, JPEG and PDF files.

    Args:
        path: Repo-relative path; only its suffix counts.
        content: Content of the file.

    Returns:
        The parts in the order they were found; empty for any other file. An archive
        member gives one part with an empty text for its name, then one for its text.
    """
    extractor = _Extractor()
    extractor.walk(path, content, 0)
    return extractor.parts
