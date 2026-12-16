"""Report ingestion: digital PDFs, scanned PDFs, and report images.

Pipeline::

    PDF with text layer  ->  PyMuPDF text extraction
    Scanned PDF page     ->  Tesseract OCR (page rendered at 200 DPI)
    Mixed PDF page       ->  text layer + OCR merged (table is image-only)
    Image file (JPG/PNG) ->  Tesseract OCR directly

OCR is best-effort: when the Tesseract binary or ``pytesseract`` is missing,
ingestion notes it and continues with whatever text was extractable, so a
missing OCR install can never break PDF uploads.
"""
from pathlib import Path
import shutil

import fitz  # PyMuPDF

from app.utils.paths import project_root

UPLOAD_DIR = project_root() / "data" / "sample_reports"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
PDF_SUFFIXES = {".pdf"}
ALLOWED_SUFFIXES = PDF_SUFFIXES | IMAGE_SUFFIXES


def tesseract_available() -> bool:
    """True when both the Python binding and the Tesseract binary exist."""
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def _merge_ocr_passes(passes: list[str]) -> str:
    """Merge OCR passes line-wise, keeping first occurrence of each line.

    Different page-segmentation modes drop different table columns on
    fax scans (PSM 3 loses whole value columns; PSM 6 keeps them but
    loses some rows PSM 3 catches; a 2x upscale recovers faint rows).
    Union of unique lines preserves every row any pass read, in the
    primary pass's order, without tripling the text sent to extraction.
    """
    seen: set[str] = set()
    merged: list[str] = []
    for text in passes:
        for line in text.splitlines():
            key = " ".join(line.split()).lower()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(line)
    return "\n".join(merged)


def ocr_pil_image(image) -> str | None:
    """OCR a PIL image with complementary segmentation passes.

    Returns the merged text, or None when OCR is unavailable. PSM 6
    (uniform block) is primary because it preserves table rows; PSM 3
    (auto) and a 2x-upscaled PSM 6 pass recover rows the primary drops.
    """
    if not tesseract_available():
        return None
    import pytesseract
    from PIL import Image

    gray = image.convert("L")
    passes: list[str] = []
    try:
        passes.append(
            pytesseract.image_to_string(gray, config="--psm 6") or ""
        )
    except Exception:
        return None
    for variant, config in (
        (gray, "--psm 3"),
        (
            gray.resize((gray.width * 2, gray.height * 2), Image.LANCZOS),
            "--psm 6",
        ),
    ):
        try:
            passes.append(
                pytesseract.image_to_string(variant, config=config) or ""
            )
        except Exception:
            continue
    return _merge_ocr_passes(passes)


def extract_text_ocr(page) -> str | None:
    """OCR a single PyMuPDF page, rendered at 200 DPI."""
    try:
        pix = page.get_pixmap(dpi=200)
    except Exception:
        return None
    import io

    from PIL import Image

    try:
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        return ocr_pil_image(img)
    except Exception:
        return None


def save_upload(filename: str, file_obj) -> Path:
    """Persist an uploaded PDF or image, returning its final path.

    Raises ValueError for unsupported file types.
    """
    safe_name = Path(filename).name  # strip any directory components
    suffix = Path(safe_name).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise ValueError(
            f"Unsupported file type {suffix or '(none)'} — "
            "upload a PDF or a JPG/PNG image."
        )
    dest = UPLOAD_DIR / safe_name
    counter = 1
    while dest.exists():
        dest = UPLOAD_DIR / f"{dest.stem}_{counter}{dest.suffix}"
        counter += 1
    with open(dest, "wb") as out:
        out.write(file_obj.read())
    return dest


def _biomarker_name_hits(text: str) -> int:
    """How many distinct spec test names/aliases appear in *text*.

    Used to detect mixed PDFs whose text layer holds only headers while the
    results table is a scanned image: such pages mention almost no tests.
    """
    from app.utils.spec import get_biomarkers

    low = text.lower()
    hits = 0
    for bm in get_biomarkers():
        for name in [bm["standard_name"], *bm["common_aliases"]]:
            if name and len(name) > 3 and name.lower() in low:
                hits += 1
                break
    return hits


def ingest(path: Path) -> dict:
    """Full ingestion of one uploaded file.

    Returns a dict with ``text``, ``pages``, ``notes`` (user-facing caveats),
    ``ocr_used`` (bool), and ``source_type``
    ("pdf" | "scanned_pdf" | "mixed_pdf" | "image").

    Per page: a text layer that actually contains results is used as-is.
    Pages with no text layer are OCR'd. Mixed pages — some text (headers)
    but the results table present only as an image — are OCR'd too and the
    OCR text is merged with the text layer, so the table is never silently
    skipped just because the page had *some* text.
    """
    path = Path(path)
    notes: list[str] = []
    pages_text: list[str] = []
    ocr_used = False
    mixed = False

    if path.suffix.lower() in IMAGE_SUFFIXES:
        text = _ocr_image_file(path)
        if text and text.strip():
            ocr_used = True
            pages_text.append(text)
        else:
            notes.append(
                "Image OCR produced no text — the image may be unreadable"
                + ("" if tesseract_available() else " (Tesseract not installed)")
                + "."
            )
        return {
            "text": "\n".join(pages_text),
            "pages": 1,
            "notes": notes,
            "ocr_used": ocr_used,
            "source_type": "image",
        }

    with fitz.open(path) as doc:
        page_count = len(doc)
        for i, page in enumerate(doc, start=1):
            text = page.get_text() or ""
            # OCR when there is no text layer, or when the page carries
            # images but its text layer mentions almost no tests — the
            # results table is then image-only (mixed PDF) and trusting the
            # text layer would silently drop every result on the page.
            result_poor = _biomarker_name_hits(text) < 3
            if not text.strip() or (result_poor and page.get_images()):
                ocr_text = extract_text_ocr(page) or ""
                if ocr_text.strip():
                    ocr_used = True
                    if text.strip():
                        mixed = True
                        text = text.rstrip() + "\n" + ocr_text
                    else:
                        text = ocr_text
                elif not text.strip():
                    notes.append(
                        f"Page {i}: no extractable text"
                        + ("" if tesseract_available() else " and OCR unavailable")
                        + "."
                    )
            pages_text.append(text)
    return {
        "text": "\n".join(pages_text),
        "pages": page_count,
        "notes": notes,
        "ocr_used": ocr_used,
        "source_type": (
            "mixed_pdf" if mixed else "scanned_pdf" if ocr_used else "pdf"
        ),
    }


def extract_text(path: Path) -> tuple[str, int, list[str]]:
    """Legacy 3-tuple wrapper (kept for the eval runner)."""
    ingested = ingest(path)
    return ingested["text"], ingested["pages"], ingested["notes"]


def _ocr_image_file(path: Path) -> str | None:
    from PIL import Image

    try:
        with Image.open(path) as img:
            return ocr_pil_image(img)
    except Exception:
        return None
