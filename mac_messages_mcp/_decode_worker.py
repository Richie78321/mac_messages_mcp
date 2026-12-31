# Copyright (c) 2023 Carter Lasalle
"""Decoder for untrusted attachment files. Runs as its own locked-down process.

``decoder.py`` starts this file as a script, under a macOS sandbox profile that
denies file access, the network, and starting other programs. The attachment
arrives on stdin, the request is ``argv[1]`` as JSON, and one JSON object goes
to stdout. Nothing else crosses the boundary, so a decoder bug triggered by a
file somebody texted cannot reach the Messages database or anything else the
server's Full Disk Access covers.

This file must stay self-contained: it is run by path with ``python -I``, so it
cannot import the rest of the package. It may use the standard library and the
decoding libraries (pypdfium2, Pillow, pillow-heif).
"""

from __future__ import annotations

import base64
import io
import json
import re
import sys
import zipfile
from typing import Any
from xml.etree import ElementTree

# Largest attachment the worker will read from stdin.
MAX_INPUT_BYTES = 64 * 1024 * 1024

# A page with fewer visible characters than this is treated as a scan and is
# returned as an image, since its text layer says nothing useful.
_TEXTLESS_PAGE_CHARS = 40

# Largest single XML part read out of an Office file, and the most text kept.
_MAX_ZIP_MEMBER_BYTES = 30 * 1024 * 1024
_MAX_EXTRACTED_CHARS = 5_000_000

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ufffe\uffff]")
_TRAILING_SPACE_RE = re.compile(r"[ \t]+\n")
_BLANK_RUN_RE = re.compile(r"\n{3,}")

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class DecodeError(Exception):
    """A failure the caller should report, as ``code`` plus optional detail."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _tidy(text: str) -> str:
    """Normalize line endings and drop control characters and blank runs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS_RE.sub("", text)
    text = _TRAILING_SPACE_RE.sub("\n", text)
    return _BLANK_RUN_RE.sub("\n\n", text).strip()


def _limit_cpu(seconds: int) -> None:
    """Have the kernel stop this process if a file makes a decoder spin."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 2))
    except (ImportError, ValueError, OSError):
        pass


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def _encode_jpeg(image: Any, max_bytes: int) -> tuple[bytes, tuple[int, int]]:
    """Encode ``image`` as a JPEG of at most ``max_bytes``, shrinking as needed."""
    from PIL import Image

    if image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        flattened = Image.new("RGB", rgba.size, (255, 255, 255))
        flattened.paste(rgba, mask=rgba.getchannel("A"))
        image = flattened
    elif image.mode not in {"RGB", "L"}:
        image = image.convert("RGB")

    quality = 85
    while True:
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
        data = buffer.getvalue()
        if len(data) <= max_bytes:
            return data, image.size
        if quality > 55:
            quality -= 10
            continue
        width, height = image.size
        if max(width, height) <= 200:
            raise DecodeError("too_large", "cannot fit the image under the size limit")
        image = image.resize(
            (max(1, width * 3 // 4), max(1, height * 3 // 4)),
            Image.LANCZOS,
        )


def _decode_image(data: bytes, request: dict[str, Any]) -> dict[str, Any]:
    """Decode any image Pillow can read (HEIC included) into a bounded JPEG."""
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise DecodeError("missing_dependency", "pillow") from exc
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass

    max_edge = max(64, int(request.get("max_edge", 2048)))
    max_bytes = max(1024, int(request.get("max_bytes", 1_500_000)))
    try:
        with Image.open(io.BytesIO(data)) as source:
            original_size = source.size
            image = ImageOps.exif_transpose(source) or source
            image.thumbnail((max_edge, max_edge), Image.LANCZOS)
            encoded, size = _encode_jpeg(image, max_bytes)
    except DecodeError:
        raise
    except Exception as exc:
        raise DecodeError("unreadable", type(exc).__name__) from exc

    return {
        "ok": True,
        "kind": "image",
        "format": "jpeg",
        "data": base64.b64encode(encoded).decode("ascii"),
        "width": size[0],
        "height": size[1],
        "original_width": original_size[0],
        "original_height": original_size[1],
    }


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def _wanted_pages(ranges: Any, page_count: int) -> list[int]:
    """Expand ``[[start, end_or_null], ...]`` into sorted 1-based page numbers."""
    if not ranges:
        return list(range(1, page_count + 1))
    wanted: set[int] = set()
    for start, end in ranges:
        last = page_count if end is None else min(int(end), page_count)
        wanted.update(range(max(1, int(start)), last + 1))
    return sorted(wanted)


def _render_page(page: Any, max_edge: int, max_bytes: int) -> dict[str, Any]:
    """Rasterize one PDF page to a bounded JPEG."""
    width, height = page.get_size()
    longest = max(width, height, 1.0)
    scale = min(max(max_edge / longest, 0.05), 4.0)
    image = page.render(scale=scale).to_pil()
    encoded, size = _encode_jpeg(image, max_bytes)
    return {
        "format": "jpeg",
        "data": base64.b64encode(encoded).decode("ascii"),
        "width": size[0],
        "height": size[1],
    }


def _decode_pdf(data: bytes, request: dict[str, Any]) -> dict[str, Any]:
    """Extract page text, and render pages that need to be seen, from a PDF.

    Pages are delivered in order until the text or image budget runs out;
    ``next_page`` then names the first page that was not delivered, so the
    caller can ask for the rest.
    """
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise DecodeError("missing_dependency", "pypdfium2") from exc

    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:
        if "password" in str(exc).lower():
            raise DecodeError("encrypted") from exc
        raise DecodeError("unreadable", type(exc).__name__) from exc

    has_forms = False
    try:
        # Filled-in form fields are only drawn once the form layer is set up,
        # and that has to happen before any page is loaded.
        if pdf.get_formtype():
            has_forms = True
            pdf.init_forms()
    except Exception:
        pass

    page_count = len(pdf)
    max_chars = max(1, int(request.get("max_chars", 40_000)))
    render = request.get("render", "auto")
    max_images = max(0, int(request.get("max_images", 4)))
    max_image_bytes = max(1024, int(request.get("max_image_bytes", 700_000)))
    image_budget = max(0, int(request.get("image_budget", 2_500_000)))
    max_edge = max(64, int(request.get("max_edge", 1568)))

    pages: list[dict[str, Any]] = []
    chars_used = 0
    image_bytes_used = 0
    image_count = 0
    next_page: int | None = None
    stop_reason: str | None = None

    for number in _wanted_pages(request.get("ranges"), page_count):
        if chars_used >= max_chars:
            next_page, stop_reason = number, "text_limit"
            break
        try:
            page = pdf[number - 1]
            text = _tidy(page.get_textpage().get_text_range())
        except Exception:
            pages.append({"page": number, "text": "", "error": "unreadable"})
            continue

        visible = sum(1 for ch in text if not ch.isspace())
        wants_image = render == "all" or (
            render == "auto" and visible < _TEXTLESS_PAGE_CHARS
        )
        entry: dict[str, Any] = {"page": number}
        if wants_image:
            if image_count >= max_images or image_bytes_used >= image_budget:
                next_page, stop_reason = number, "image_limit"
                break
            try:
                rendered = _render_page(
                    page,
                    max_edge,
                    min(max_image_bytes, image_budget - image_bytes_used),
                )
            except DecodeError:
                next_page, stop_reason = number, "image_limit"
                break
            except Exception:
                entry["image_error"] = "render_failed"
            else:
                entry["image"] = rendered
                image_count += 1
                image_bytes_used += len(rendered["data"]) * 3 // 4

        remaining = max_chars - chars_used
        if len(text) > remaining:
            entry["text"] = text[:remaining]
            entry["truncated"] = True
            entry["total_chars"] = len(text)
        else:
            entry["text"] = text
        chars_used += len(entry["text"])
        pages.append(entry)

    return {
        "ok": True,
        "kind": "pdf",
        "page_count": page_count,
        "has_forms": has_forms,
        "pages": pages,
        "next_page": next_page,
        "stop_reason": stop_reason,
    }


# ---------------------------------------------------------------------------
# Office documents (docx, xlsx, pptx): zip archives of XML
# ---------------------------------------------------------------------------


def _zip_member(archive: zipfile.ZipFile, name: str) -> bytes:
    """Read one archive member, refusing anything that inflates past the cap."""
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise DecodeError("unreadable", f"missing {name}") from exc
    if info.file_size > _MAX_ZIP_MEMBER_BYTES:
        raise DecodeError("too_large", name)
    with archive.open(info) as handle:
        data = handle.read(_MAX_ZIP_MEMBER_BYTES + 1)
    if len(data) > _MAX_ZIP_MEMBER_BYTES:
        raise DecodeError("too_large", name)
    return data


def _zip_xml(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(_zip_member(archive, name))
    except ElementTree.ParseError as exc:
        raise DecodeError("unreadable", f"bad xml in {name}") from exc


def _relationships(archive: zipfile.ZipFile, rels_name: str) -> dict[str, str]:
    """Map relationship ids to their targets for one ``.rels`` part."""
    try:
        root = _zip_xml(archive, rels_name)
    except DecodeError:
        return {}
    return {
        rel.get("Id", ""): rel.get("Target", "")
        for rel in root.iter(f"{_REL}Relationship")
    }


def _resolve_target(base_dir: str, target: str) -> str:
    """Resolve a relationship target against the directory of its source part."""
    if target.startswith("/"):
        return target.lstrip("/")
    parts = [part for part in base_dir.split("/") if part]
    for piece in target.split("/"):
        if piece == "..":
            if parts:
                parts.pop()
        elif piece and piece != ".":
            parts.append(piece)
    return "/".join(parts)


def _docx_paragraph(paragraph: ElementTree.Element) -> str:
    pieces: list[str] = []
    for node in paragraph.iter():
        if node.tag == f"{_W}t":
            pieces.append(node.text or "")
        elif node.tag == f"{_W}tab":
            pieces.append("\t")
        elif node.tag in {f"{_W}br", f"{_W}cr"}:
            pieces.append("\n")
    return "".join(pieces)


def _docx_blocks(parent: ElementTree.Element, lines: list[str]) -> None:
    """Collect paragraphs and table rows in document order."""
    for child in parent:
        if child.tag == f"{_W}p":
            lines.append(_docx_paragraph(child))
        elif child.tag == f"{_W}tbl":
            for row in child.iter(f"{_W}tr"):
                cells = [
                    " ".join(_docx_paragraph(p) for p in cell.iter(f"{_W}p")).strip()
                    for cell in row.findall(f"{_W}tc")
                ]
                lines.append(" | ".join(cells))
        else:
            _docx_blocks(child, lines)


def _docx_text(archive: zipfile.ZipFile) -> str:
    root = _zip_xml(archive, "word/document.xml")
    lines: list[str] = []
    _docx_blocks(root, lines)
    return "\n".join(lines)


def _column_index(cell_ref: str) -> int:
    """Turn the letters of a cell reference such as ``AB12`` into 0-based 27."""
    index = 0
    for ch in cell_ref:
        if not ch.isalpha():
            break
        index = index * 26 + (ord(ch.upper()) - ord("A") + 1)
    return index - 1


def _xlsx_text(archive: zipfile.ZipFile) -> str:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = _zip_xml(archive, "xl/sharedStrings.xml")
        shared = [
            "".join(node.text or "" for node in item.iter(f"{_S}t"))
            for item in root.findall(f"{_S}si")
        ]

    workbook = _zip_xml(archive, "xl/workbook.xml")
    rels = _relationships(archive, "xl/_rels/workbook.xml.rels")
    out: list[str] = []
    total = 0
    for sheet in workbook.iter(f"{_S}sheet"):
        target = rels.get(sheet.get(f"{_R}id", ""))
        if not target:
            continue
        name = _resolve_target("xl", target)
        if name not in archive.namelist():
            continue
        out.append(f"--- Sheet: {sheet.get('name', '')} ---")
        for row in _zip_xml(archive, name).iter(f"{_S}row"):
            values: list[str] = []
            for cell in row.findall(f"{_S}c"):
                column = _column_index(cell.get("r", ""))
                kind = cell.get("t", "")
                if kind == "inlineStr":
                    value = "".join(n.text or "" for n in cell.iter(f"{_S}t"))
                else:
                    node = cell.find(f"{_S}v")
                    value = node.text or "" if node is not None else ""
                    if kind == "s" and value.isdigit() and int(value) < len(shared):
                        value = shared[int(value)]
                    elif kind == "b":
                        value = "TRUE" if value == "1" else "FALSE"
                if 0 <= column < 200:
                    values.extend([""] * (column - len(values)))
                values.append(value.replace("\t", " ").replace("\n", " "))
            line = "\t".join(values).rstrip("\t")
            if line:
                out.append(line)
                total += len(line)
            if total > _MAX_EXTRACTED_CHARS:
                return "\n".join(out)
        out.append("")
    return "\n".join(out)


def _pptx_slide_names(archive: zipfile.ZipFile) -> list[str]:
    """Slide part names in presentation order, falling back to file order."""
    names: list[str] = []
    try:
        presentation = _zip_xml(archive, "ppt/presentation.xml")
        rels = _relationships(archive, "ppt/_rels/presentation.xml.rels")
        for slide in presentation.iter(f"{_P}sldId"):
            target = rels.get(slide.get(f"{_R}id", ""))
            if target:
                names.append(_resolve_target("ppt", target))
    except DecodeError:
        names = []
    available = set(archive.namelist())
    names = [name for name in names if name in available]
    if names:
        return names

    def number(name: str) -> int:
        digits = re.sub(r"\D", "", name.rsplit("/", 1)[-1])
        return int(digits) if digits else 0

    return sorted(
        (n for n in available if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
        key=number,
    )


def _pptx_text(archive: zipfile.ZipFile) -> str:
    out: list[str] = []
    for index, name in enumerate(_pptx_slide_names(archive), start=1):
        out.append(f"--- Slide {index} ---")
        for paragraph in _zip_xml(archive, name).iter(f"{_A}p"):
            line = "".join(node.text or "" for node in paragraph.iter(f"{_A}t"))
            if line.strip():
                out.append(line)
        out.append("")
    return "\n".join(out)


_OFFICE_READERS = {"docx": _docx_text, "xlsx": _xlsx_text, "pptx": _pptx_text}


def _decode_office(data: bytes, request: dict[str, Any]) -> dict[str, Any]:
    """Pull the readable text out of a Word, Excel, or PowerPoint file."""
    reader = _OFFICE_READERS.get(str(request.get("format")))
    if reader is None:
        raise DecodeError("unsupported")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            text = _tidy(reader(archive))
    except DecodeError:
        raise
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        # RuntimeError covers password-protected members.
        code = "encrypted" if "password" in str(exc).lower() else "unreadable"
        raise DecodeError(code, type(exc).__name__) from exc

    offset = max(0, int(request.get("offset", 0)))
    max_chars = max(1, int(request.get("max_chars", 40_000)))
    return {
        "ok": True,
        "kind": "office",
        "text": text[offset : offset + max_chars],
        "offset": offset,
        "total_chars": len(text),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_HANDLERS = {
    "image": _decode_image,
    "pdf": _decode_pdf,
    "office": _decode_office,
}


def main(argv: list[str]) -> int:
    """Decode stdin as described by ``argv[1]`` and print one JSON result."""
    try:
        request = json.loads(argv[1])
        kind = request.get("kind")
        if kind == "ping":
            result: dict[str, Any] = {"ok": True, "kind": "ping"}
        else:
            handler = _HANDLERS.get(kind)
            if handler is None:
                raise DecodeError("unsupported")
            _limit_cpu(int(request.get("cpu_seconds", 20)))
            data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            if len(data) > MAX_INPUT_BYTES:
                raise DecodeError("too_large", "file exceeds the decoder limit")
            result = handler(data, request)
    except DecodeError as exc:
        result = {"ok": False, "error": exc.code, "detail": exc.detail}
    except MemoryError:
        result = {"ok": False, "error": "too_large", "detail": "out of memory"}
    except Exception as exc:
        result = {"ok": False, "error": "unreadable", "detail": type(exc).__name__}

    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
