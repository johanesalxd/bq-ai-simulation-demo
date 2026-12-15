"""Minimal deterministic PDF 1.4 writer (stdlib-only, Helvetica/WinAnsi)."""

from __future__ import annotations

from collections.abc import Sequence


def _pdf_escape(text: str) -> str:
    clean = text.encode("latin-1", errors="replace").decode("latin-1")
    return clean.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_stream(title: str, lines: Sequence[str]) -> bytes:
    ops = ["BT", "/F1 15 Tf", "54 756 Td", f"({_pdf_escape(title)}) Tj", "/F1 10 Tf", "0 -24 Td"]
    for line in lines:
        ops.append(f"({_pdf_escape(line)}) Tj")
        ops.append("0 -15 Td")
    ops.append("ET")
    return ("\n".join(ops) + "\n").encode("latin-1")


def build_pdf_bytes(doc_id: str, pages: Sequence[tuple[str, Sequence[str]]]) -> bytes:
    """Return deterministic PDF 1.4 bytes with accurate xref offsets and fixed /ID."""
    if not pages:
        raise ValueError("PDF requires at least one page")

    # Object numbering: 1=Catalog, 2=Pages, 3=Font, then pairs (Page, Content)
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # placeholder for /Pages
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    kid_refs: list[str] = []
    for title, lines in pages:
        page_num = len(objs) + 1
        stream_num = page_num + 1
        kid_refs.append(f"{page_num} 0 R")
        stream = _page_stream(title, lines)
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {stream_num} 0 R >>".encode("ascii")
        )
        objs.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream"
        )
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kid_refs)}] /Count {len(pages)} >>".encode("ascii")

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    hex_id = doc_id.encode("ascii", errors="ignore").hex().ljust(32, "0")[:32]
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /ID [<{hex_id}><{hex_id}>] >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)
