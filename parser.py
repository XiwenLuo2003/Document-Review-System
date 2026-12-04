"""Text extraction with real OCR for scanned pages and images."""
import io
from pathlib import Path
import zipfile

import pymupdf as fitz
from docx import Document
from PIL import Image

_ocr = None

def ocr_image(data):
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    results, _ = _ocr(data)
    results = results or []
    lines = []
    for box, text, score in results:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        lines.append({"text": str(text), "score": float(score), "bbox": [min(xs), min(ys), max(xs), max(ys)]})
    return lines

def extract(data, suffix):
    """Return page dicts. Preview data is kept separate from persisted metadata."""
    suffix = suffix.lower()
    if suffix == ".pdf":
        doc = fitz.open(stream=data, filetype="pdf")
        if doc.page_count > 100:
            raise ValueError("PAGE_LIMIT")
        pages = []
        for idx, page in enumerate(doc):
            if page.rect.width * page.rect.height > 15_000_000:
                raise ValueError("PAGE_DIMENSION_LIMIT")
            native = page.get_text("text").strip()
            pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            preview = pix.tobytes("png")
            if len(native) >= 10:
                pages.append({"page_no": idx + 1, "width": pix.width, "height": pix.height,
                              "text": native, "confidence": None, "bbox": None,
                              "engine": None, "version": None, "preview": preview})
            else:
                lines = ocr_image(preview)
                pages.append({"page_no": idx + 1, "width": pix.width, "height": pix.height,
                              "text": "\n".join(x["text"] for x in lines),
                              "confidence": sum(x["score"] for x in lines) / len(lines) if lines else 0,
                              "bbox": None, "lines": lines,
                              "engine": "RapidOCR", "version": "1.4", "preview": preview})
        return pages
    if suffix == ".docx":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 100 * 1024 * 1024:
                raise ValueError("DOCX_EXPANSION_LIMIT")
        doc = Document(io.BytesIO(data))
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                paragraphs.append(" | ".join(cell.text for cell in row.cells))
        text = "\n".join(paragraphs)
        return [{"page_no": 1, "width": 0, "height": 0, "text": text,
                 "confidence": None, "bbox": None, "engine": None, "version": None, "preview": None}]
    if suffix in (".png", ".jpg", ".jpeg"):
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > 40_000_000:
            raise ValueError("IMAGE_LIMIT")
        output = io.BytesIO()
        img.convert("RGB").save(output, "PNG")
        preview = output.getvalue()
        lines = ocr_image(preview)
        return [{"page_no": 1, "width": img.width, "height": img.height,
                 "text": "\n".join(x["text"] for x in lines),
                 "confidence": sum(x["score"] for x in lines) / len(lines) if lines else 0,
                 "bbox": None, "lines": lines,
                 "engine": "RapidOCR", "version": "1.4", "preview": preview}]
    raise ValueError("UNSUPPORTED_FORMAT")

def verify_file(name, data):
    suffix = Path(name).suffix.lower()
    if not data or len(data) > 25 * 1024 * 1024:
        raise ValueError("FILE_SIZE")
    if suffix == ".pdf" and data[:4] == b"%PDF":
        return suffix, "application/pdf"
    if suffix == ".docx" and data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError("INVALID_FORMAT")
        except zipfile.BadZipFile:
            raise ValueError("INVALID_FORMAT")
        return suffix, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if suffix == ".png" and data[:8] == b"\x89PNG\r\n\x1a\n":
        return suffix, "image/png"
    if suffix in (".jpg", ".jpeg") and data[:3] == b"\xff\xd8\xff":
        return suffix, "image/jpeg"
    raise ValueError("INVALID_FORMAT")

