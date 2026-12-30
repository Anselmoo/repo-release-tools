"""Tests for ``publish.extract``: names and texts inside archives, notebooks and metadata."""

from __future__ import annotations

import base64
import bz2
import gzip
import io
import json
import lzma
import struct
import tarfile
import zipfile
import zlib
from collections.abc import Callable

import pytest

from repo_release_tools.publish import extract as module
from repo_release_tools.publish.extract import extract

WORD = "internal.example"


def _zip(
    files: dict[str, bytes], *, comment: str = "", method: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        archive.comment = comment.encode()
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _tar(files: dict[str, bytes], *, owner: str = "", link: str = "") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname = len(content), owner
            archive.addfile(info, io.BytesIO(content))
        if link:
            info = tarfile.TarInfo("link")
            info.type, info.linkname = tarfile.SYMTYPE, link
            archive.addfile(info)
    return buffer.getvalue()


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I4s", len(data), kind) + data + b"crc!"


def _png(*chunks: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks) + _chunk(b"IDAT", WORD.encode())


def _segment(marker: int, data: bytes) -> bytes:
    return struct.pack(">BBH", 0xFF, marker, len(data) + 2) + data


def _texts(path: str, content: bytes) -> dict[str, str]:
    return {part.name: part.text for part in extract(path, content) if part.text}


def _names(path: str, content: bytes) -> list[str]:
    return [part.name for part in extract(path, content) if not part.text]


@pytest.mark.parametrize("content", [b"", b"plain text", b"\0\1\2", b"\x89PNG", b"\xff\xd8\xff"])
def test_other_content_has_no_parts(content: bytes) -> None:
    assert extract("f", content) == []


# --- archives --------------------------------------------------------------


def test_zip_names_texts_and_comments() -> None:
    content = _zip({"a/METADATA": WORD.encode(), "b.bin": b"\0", "dir/": b""}, comment="hello")
    assert _names("a.whl", content) == ["a/METADATA", "b.bin", "dir/"]
    assert _texts("a.whl", content) == {"<metadata>": "hello", "a/METADATA": WORD}


def test_a_zip_member_that_cannot_be_read_still_shows_its_name() -> None:
    packed = _zip({"a.txt": b"text", "b.txt": b"text"}, method=zipfile.ZIP_BZIP2)
    assert _names("x", packed) == ["a.txt", "b.txt"]
    assert _texts("x", packed) == {}


@pytest.mark.parametrize("pack", [gzip.compress, bz2.compress, lzma.compress])
def test_compressed_tar(pack: Callable[[bytes], bytes]) -> None:
    content = pack(_tar({"p/PKG-INFO": WORD.encode()}, owner="ann", link="/home/ann"))
    assert _names("p.tar.gz", content) == ["p/PKG-INFO", "link"]
    assert _texts("p.tar.gz", content) == {"p/PKG-INFO": WORD, "<metadata>": "ann\n/home/ann"}


def test_plain_tar() -> None:
    assert _texts("p.tar", _tar({"a": b"text"})) == {"a": "text"}


@pytest.mark.parametrize("pack", [gzip.compress, bz2.compress, lzma.compress])
def test_a_compressed_file_may_have_several_streams_and_padding(
    pack: Callable[[bytes], bytes],
) -> None:
    content = pack(b"one\n") + pack(b"two\n") + b"\0" * 8
    assert _texts("log.txt.gz", content) == {"log.txt": "one\ntwo\n"}


def test_archives_inside_archives() -> None:
    content = _zip({"in.tar.gz": gzip.compress(_tar({"deep.txt": WORD.encode()}))})
    assert _texts("out.zip", content) == {"in.tar.gz!/deep.txt": WORD}


def test_the_depth_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_DEPTH", 1)
    content = _zip({"1.zip": _zip({"2.zip": _zip({"3": b"text"})})})
    assert _names("0.zip", content) == ["1.zip", "1.zip!/2.zip"]


def test_the_unpacked_size_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_BYTES", 10)
    zeros = b"0" * 1000
    assert _texts("a.zip", _zip({"a": b"12345", "b": zeros, "c": b"c"})) == {"a": "12345"}
    assert _texts("a.tar", _tar({"a": b"12345", "b": zeros})) == {"a": "12345"}
    for pack in (gzip.compress, bz2.compress, lzma.compress):
        assert extract("a.gz", pack(zeros)) == []
    # An inner archive that is too large also ends the outer one.
    nested = _zip({"in.gz": gzip.compress(zeros)[:9], "in.zip": _zip({"x": zeros}), "z": b"z"})
    assert "z" not in _texts("a.zip", nested)


def test_the_number_of_members_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_MEMBERS", 2)
    assert _names("a.zip", _zip(dict.fromkeys("abc", b"\0"))) == ["a", "b"]


@pytest.mark.parametrize(
    "content",
    [
        b"PK\x03\x04broken",
        gzip.compress(b"x")[:4] + b"broken",
        b"BZhbroken",
        b"\xfd7zXZ\x00broken",
        b"\0" * 257 + b"ustar" + b"\xff" * 300,
    ],
)
def test_broken_archives_are_skipped(content: bytes) -> None:
    assert extract("a", content) == []


# --- notebooks -------------------------------------------------------------


def _notebook(*cells: object, **metadata: object) -> bytes:
    return json.dumps({"cells": cells, "metadata": metadata, "nbformat": 4}).encode()


def test_notebook_cells_and_outputs() -> None:
    image = base64.b64encode(_png(_chunk(b"tEXt", b"Author\0Ann"))).decode()
    cell = {
        "cell_type": "code",
        "source": ["host = 'internal", ".example'\n"],
        "attachments": {"a.png": {"image/png": "not base64"}},
        "outputs": [
            {"data": {"image/png": [image], "image/svg+xml": "<svg>ü</svg>"}, "name": "stdout"}
        ],
    }
    texts = _texts("n.ipynb", _notebook(cell, {"source": "x"}, authors=[{"name": "Ann"}]))
    assert texts["<metadata>"] == "Ann"
    assert texts["cell 1"] == f"host = '{WORD}'\n"
    assert "<svg>ü</svg>" in texts["cell 1 output"]
    assert image not in texts["cell 1 output"]
    assert texts["cell 1 image 1!/<metadata>"] == "Author: Ann"
    assert texts["cell 2"] == "x"


@pytest.mark.parametrize("content", [b"[]", b"no json", b'{"worksheets": []}', b'{"cells": [1]}'])
def test_other_notebooks_are_skipped(content: bytes) -> None:
    assert extract("n.ipynb", content) == []


# --- metadata --------------------------------------------------------------


def test_png_text_chunks() -> None:
    content = _png(
        _chunk(b"tEXt", b"Author\0Ann"),
        _chunk(b"zTXt", b"Comment\0\0" + zlib.compress(b"packed")),
        _chunk(b"iTXt", b"Title\0\0\0de\0\0" + "Grüße".encode()),
        _chunk(b"iTXt", b"XMP\0\1\0\0\0" + zlib.compress(b"<xmp>")),
        _chunk(b"eXIf", b"II*\0\1Camera Owner\0\1"),
    )
    assert _texts("a.png", content)["<metadata>"].splitlines() == [
        "Author: Ann",
        "Comment: packed",
        "Title: Grüße",
        "XMP: <xmp>",
        "Camera Owner",
    ]


def test_jpeg_segments_before_the_image_data() -> None:
    image = _segment(0xDA, b"") + _segment(0xFE, b"in the image data")
    content = b"\xff\xd8" + b"".join(
        [
            _segment(0xE1, b"Exif\0\0" + "Ann Müller".encode() + b"\0"),
            _segment(0xE1, b"\0\1" + "Windows".encode("utf-16-le")),
            _segment(0xDB, b"quantization table"),
            _segment(0xFE, b"a comment"),
        ]
    )
    expected = ["Exif", "Ann Müller", "Windows", "a comment"]
    assert _texts("a.jpg", content + image)["<metadata>"].splitlines() == expected
    assert _texts("a.jpg", content)["<metadata>"].splitlines() == expected


def test_pdf_information() -> None:
    xmp = b"<x:xmpmeta><dc:creator>Bob</dc:creator></x:xmpmeta>"
    hidden = zlib.compress(b"<< /Producer (in an object stream) >>")
    content = (
        b"%PDF-1.7\n<< /Author (Ann \\(A\\) \\101\\n\\\nx) /Title <FEFF00DC> /Subject <414> >>\n"
        b"/Keywords (\xef\xbb\xbfa (b) c)\n"
        b"stream\n" + xmp + b"endstream\nstream\r\n" + hidden + b"\nendstream\n"
        b"(page text)"
    )
    assert _texts("a.pdf", content)["<metadata>"].splitlines() == [
        "Ann (A) A",
        "x",
        "Ü",
        "A@",
        "a (b) c",
        xmp.decode(),
        "in an object stream",
    ]


def test_the_text_chunks_of_an_image_share_one_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_BYTES", 10)
    chunk = _chunk(b"zTXt", b"k\0\0" + zlib.compress(b"12345678"))
    # What was read before the limit is kept.
    assert _texts("a.png", _png(chunk, chunk, chunk)) == {"<metadata>": "k: 12345678"}


def test_the_streams_of_a_pdf_share_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_BYTES", 20)
    stream = b"stream\n%s\nendstream\n"
    first = stream % zlib.compress(b"/Author (Jo)")
    second = stream % zlib.compress(b"/Title (not reached)")
    assert _texts("a.pdf", b"%PDF-1.7\n" + first + second) == {"<metadata>": "Jo"}


def test_compressed_streams_count_as_members(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_MEMBERS", 3)
    assert _texts("a.gz", gzip.compress(b"x") * 3) == {"a": "xxx"}
    assert _texts("a.gz", gzip.compress(b"x") * 4) == {}
