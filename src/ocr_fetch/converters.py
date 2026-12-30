"""Per-format converters producing ``(content, method_name)`` tuples.

Each converter returns a marker string from :mod:`ocr_fetch.errors` instead of
raising, so a caller can distinguish a failure from empty-but-valid output.
"""

import bisect
import difflib
import os
import re
import shutil
import warnings
import xml.etree.ElementTree as StdET
from collections import defaultdict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

import defusedxml.ElementTree as DefusedET
import docx2txt
import html2text
import pandas as pd
import pypandoc
import pypdf
import pytesseract
from markitdown import MarkItDown
from pdf2image import convert_from_path, pdfinfo_from_path
from PIL import Image, ImageOps

from .errors import conversion_error
from .logging_utils import logger

# Suppress ffmpeg warnings from markitdown since we're not processing video files
warnings.filterwarnings("ignore", message=".*ffmpeg.*")

_markitdown = MarkItDown(enable_plugins=True)


# ---------------------------------------------------------------------------
# OCR tuning
# ---------------------------------------------------------------------------
# OCR dominates the wall-clock cost of parsing a scanned PDF: every page is
# rasterized by Poppler and then read by Tesseract, both of which cost roughly a
# second per page. The right trade-off depends on the machine, so these knobs
# are environment-tunable:
#
# - PDF_OCR_DPI: rasterization resolution. 300 is Tesseract's recommended
#   sweet spot; 200 is roughly twice as fast and usually still accurate on
#   typewritten text.
# - PDF_OCR_RENDER_BATCH: pages rendered per Poppler invocation. Each call
#   re-parses the PDF and spawns a process, so batching removes per-page
#   overhead; the batch is what bounds peak memory.
# - PDF_OCR_WORKERS: pages OCR'd concurrently. Tesseract runs as a subprocess,
#   so threads here genuinely overlap work.
#
# Resolved on first use rather than at import, because host applications
# typically load their .env after importing this package.

_OCR_SETTINGS: dict[str, int] | None = None


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """Read a positive integer tuning value from the environment."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %d.", name, raw, default)
        return default


def _ocr_settings() -> dict[str, int]:
    """Resolve (and remember) the OCR tuning values."""
    global _OCR_SETTINGS
    if _OCR_SETTINGS is None:
        settings = {
            'dpi': _env_int('PDF_OCR_DPI', 300, minimum=72),
            'render_batch': _env_int('PDF_OCR_RENDER_BATCH', 8),
            'workers': _env_int('PDF_OCR_WORKERS', min(4, os.cpu_count() or 1)),
        }
        if settings['workers'] > 1:
            # Tesseract's internal OpenMP parallelism fights the page-level
            # thread pool for cores; one thread per process is faster here.
            os.environ.setdefault('OMP_THREAD_LIMIT', '1')
        _OCR_SETTINGS = settings
    return _OCR_SETTINGS


# The quality check is a heuristic; scanning megabytes of text to reach the
# same verdict as the first few pages would cost more than it is worth.
TEXT_QUALITY_SAMPLE_CHARS = 20_000

# Repetitive pages need at least this many distinct words to skip OCR.
REPETITIVE_MIN_DISTINCT_WORDS = 20

# The 50 letter pairs used to tell English from text whose letters were remapped
# by a broken font. Measured over distinct words on 161 repetitive pages, real text
# scored 0.42 or more and shifted or scrambled copies 0.26 or less.
COMMON_LETTER_PAIRS = frozenset(
    "th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se "
    "ha as ou io le ve co me de hi ri ro ic ne ea ra ce li ch ll be ma si om ur".split()
)
MIN_COMMON_PAIR_SHARE = 0.33

# An OCR line is added to a page's embedded text when fewer than this share of its
# words are already there together, in one passage. Matching is approximate so
# misread copies are dropped.
OCR_LINE_KNOWN_WORD_SHARE = 0.6
OCR_WORD_SIMILARITY = 0.75

# Text with remapped letters shares almost no words with the OCR text. Below this
# share, embedded text must also pass the letter-pair test to be kept; OCR can miss
# most of a slide whose embedded text is fine.
EMBEDDED_MIN_OCR_AGREEMENT = 0.4

# Placed between PDF pages. The newline keeps line-based consumers working; the
# form feed lets callers recover pages with ``content.split("\f")``.
PDF_PAGE_SEPARATOR = "\n\f"


# ---------------------------------------------------------------------------
# Text quality & preprocessing helpers
# ---------------------------------------------------------------------------

def _common_letter_pair_share(text: str) -> float:
    """Share of letter pairs in ``text`` that are common in English.

    Distinct words only, so one term repeated down a table can't decide the result.
    """
    distinct_runs = {run.lower() for run in re.findall(r"[A-Za-z]{3,}", text)}
    pairs = [run[i:i + 2] for run in distinct_runs for i in range(len(run) - 1)]
    return sum(pair in COMMON_LETTER_PAIRS for pair in pairs) / len(pairs) if pairs else 0.0


def _is_readable_despite_repetition(words: list[str], sample: str) -> bool:
    """True if repetitive text is made of real words rather than font garbage.

    Tables and legal lists repeat the same terms, while text with a broken font
    mapping comes out as glyph codes (``/g58/g72``) or as words with the wrong
    letters. Text with few distinct words, such as a stamp over a scan, is not
    accepted.
    """
    if len({w.lower() for w in words}) < REPETITIVE_MIN_DISTINCT_WORDS:
        return False
    letter_runs = re.findall(r"[A-Za-z]+", sample)
    if not letter_runs:
        return False
    mean_length = sum(map(len, letter_runs)) / len(letter_runs)
    return mean_length >= 3.5 and _common_letter_pair_share(sample) >= MIN_COMMON_PAIR_SHARE


def _is_text_quality_good(text: str, *, allow_repetition: bool = False) -> bool:
    """Heuristic check to avoid trusting low-quality extracted PDF text.

    ``allow_repetition`` accepts repetitive text that still reads as real words.
    """
    if not text:
        return False

    stripped = text.strip()
    if len(stripped) < 25:
        return False

    sample = stripped[:TEXT_QUALITY_SAMPLE_CHARS]

    total = len(sample)
    printable = 0
    alnum = 0
    for c in sample:
        if c.isprintable():
            printable += 1
        if c.isalnum():
            alnum += 1

    words = re.findall(r"[A-Za-z0-9]{3,}", sample)
    unique_words = len({w.lower() for w in words})

    printable_ratio = printable / total
    alnum_ratio = alnum / total
    unique_ratio = unique_words / len(words) if words else 0.0

    if printable_ratio < 0.9 or alnum_ratio < 0.3:
        return False
    return unique_ratio >= 0.2 or (allow_repetition and _is_readable_despite_repetition(words, sample))


def _words(text: str) -> list[str]:
    """Lowercase alphabetic words of 3 or more letters."""
    return re.findall(r"[^\W\d_]{3,}", text.lower())


def _numbers(text: str) -> list[str]:
    """Numbers with their inner punctuation, such as ``0.51`` or ``12/31/24``."""
    return re.findall(r"\d+(?:[.,/:-]\d+)*", text)


def _known_word_share(words: list[str], known: set[str]) -> float:
    """Share of ``words`` found in ``known``, allowing for OCR misreads."""
    candidates = sorted(known)
    found = sum(
        word in known or bool(difflib.get_close_matches(word, candidates, 1, OCR_WORD_SIMILARITY))
        for word in words
    )
    return found / len(words)


def _best_passage_share(words: list[str], positions: dict[str, list[int]]) -> float:
    """Largest share of ``words`` found close together on a page.

    ``positions`` maps each word of the page to where it occurs. Words must fall
    within a run slightly longer than the line, so words scattered over a form
    don't count as a copy of the line.
    """
    size = len(words) + 2
    found_at = []
    for word in words:
        if word in positions:
            found_at.append(positions[word])
            continue
        close = difflib.get_close_matches(word, positions, max(1, len(positions)), OCR_WORD_SIMILARITY)
        found_at.append(sorted(place for match in close for place in positions[match]))

    def found_from(start: int) -> int:
        count = 0
        for places in found_at:
            index = bisect.bisect_left(places, start)
            count += index < len(places) and places[index] < start + size
        return count

    starts = {place for places in found_at for place in places}
    return max(map(found_from, starts), default=0) / len(words)


def _is_embedded_text_readable(page_text: str, ocr_text: str) -> bool:
    """True if a page sent to OCR has embedded text that should still be kept.

    Slides with short lines or non-breaking spaces fail the quality check only
    because those characters count as unprintable. Such pages often hold
    screenshots too, so they are still OCR'd and the two texts combined.
    """
    if not _is_text_quality_good(re.sub(r"\s", " ", page_text), allow_repetition=True):
        return False
    words = _words(page_text)
    if not words:
        return False
    return (
        _known_word_share(words, set(_words(ocr_text))) >= EMBEDDED_MIN_OCR_AGREEMENT
        or _common_letter_pair_share(page_text) >= MIN_COMMON_PAIR_SHARE
    )


def _add_missing_ocr_lines(page_text: str, ocr_text: str) -> str:
    """Append the OCR lines that hold text the embedded text lacks, such as screenshots.

    A line is also kept for a number the embedded text lacks. Numbers must match
    exactly, since one digit is the difference between two values.
    """
    positions: dict[str, list[int]] = defaultdict(list)
    for place, word in enumerate(_words(page_text)):
        positions[word].append(place)
    known_numbers = set(_numbers(page_text))
    missing = []
    for line in ocr_text.splitlines():
        words = _words(line)
        has_new_words = bool(words) and _best_passage_share(words, positions) < OCR_LINE_KNOWN_WORD_SHARE
        if has_new_words or not known_numbers.issuperset(_numbers(line)):
            missing.append(line.strip())
    if not missing:
        return page_text
    return page_text.rstrip() + "\n\n" + "\n".join(missing)


def _merge_page_text(page_text: str, ocr_text: str) -> str:
    """Final text of a page that was OCR'd."""
    if not ocr_text.strip():
        return page_text
    if _is_embedded_text_readable(page_text, ocr_text):
        return _add_missing_ocr_lines(page_text, ocr_text)
    return ocr_text


def _preprocess_image_for_ocr(image: Image.Image) -> Image.Image:
    """Apply lightweight preprocessing to improve OCR quality."""
    # Pages rendered by Poppler in grayscale mode are already 'L'; skip the copy.
    grayscale = image if image.mode == 'L' else image.convert('L')
    try:
        normalized = ImageOps.autocontrast(grayscale)
    except Exception:
        if grayscale is not image:
            grayscale.close()
        raise
    if normalized is not grayscale and grayscale is not image:
        grayscale.close()
    result = normalized.point(lambda px: 255 if px > 180 else 0)  # type: ignore[operator]
    if result is not normalized and normalized is not image:
        normalized.close()
    return result


def _ocr_image(image: Image.Image) -> str:
    """Preprocess and OCR one already-rendered page image."""
    prepared = _preprocess_image_for_ocr(image)
    try:
        return pytesseract.image_to_string(prepared)
    finally:
        if prepared is not image:
            prepared.close()


def _page_render_batches(pages: list[int], batch_size: int) -> Iterator[list[int]]:
    """Group sorted page numbers into contiguous runs of at most *batch_size*."""
    batch: list[int] = []
    for page in pages:
        if batch and (page != batch[-1] + 1 or len(batch) >= batch_size):
            yield batch
            batch = []
        batch.append(page)
    if batch:
        yield batch


def _join_pdf_pages(page_texts: list[str]) -> str:
    """Join pages so that splitting on form feed yields exactly one entry per page.

    Form feeds already inside a page (pypdf emits them for some math glyphs, and
    Tesseract may append one) are replaced so they can't pass for page breaks.
    """
    return PDF_PAGE_SEPARATOR.join(page_text.replace("\f", " ") for page_text in page_texts)


def _pdf_page_count(file_path: str) -> int:
    """Page count from Poppler, falling back to a single page when unknown."""
    try:
        total_pages = int(pdfinfo_from_path(file_path).get('Pages', 0))
    except Exception as e:
        logger.debug("Could not read page count for %s: %s", file_path, e)
        total_pages = 0
    return total_pages if total_pages > 0 else 1


def _ocr_pdf_pages(file_path: str, page_numbers: list[int] | None = None) -> dict[int, str]:
    """OCR selected pages of a PDF and return ``{page_number: text}``.

    Pages are rendered in contiguous batches because every ``convert_from_path``
    call spawns Poppler and re-parses the file. The pages of a batch are OCR'd
    concurrently since Tesseract runs out-of-process.

    Args:
        page_numbers: 1-based pages to OCR. ``None`` means the whole document.
    """
    if shutil.which('tesseract') is None:
        raise RuntimeError("Missing required system dependency for OCR: tesseract")
    if shutil.which('pdftoppm') is None and shutil.which('pdftocairo') is None:
        raise RuntimeError("Missing required Poppler tools for OCR: pdftoppm/pdftocairo")

    if page_numbers is None:
        pages = list(range(1, _pdf_page_count(file_path) + 1))
    else:
        pages = sorted({p for p in page_numbers if p > 0})

    if not pages:
        return {}

    settings = _ocr_settings()
    dpi, render_batch, workers = settings['dpi'], settings['render_batch'], settings['workers']

    results: dict[int, str] = {}
    for batch in _page_render_batches(pages, render_batch):
        images = convert_from_path(
            file_path,
            dpi=dpi,
            first_page=batch[0],
            last_page=batch[-1],
            grayscale=True,
            thread_count=min(len(batch), workers),
        )
        if not images:
            continue

        try:
            if len(images) == 1 or workers == 1:
                texts = [_ocr_image(image) for image in images]
            else:
                with ThreadPoolExecutor(max_workers=min(len(images), workers)) as pool:
                    texts = list(pool.map(_ocr_image, images))
        finally:
            for image in images:
                image.close()

        for offset, page_text in enumerate(texts):
            results[batch[0] + offset] = page_text

    return results


def _read_text_with_fallback_encodings(file_path: str, encodings: list[str]) -> str:
    """Read text using fallback encodings."""
    for encoding in encodings:
        try:
            with open(file_path, 'r', encoding=encoding) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
        return f.read()


# Control bytes that legitimately appear in text (tab, LF, VT, FF, CR, BS, ESC).
_TEXT_CONTROL_BYTES = frozenset(b'\t\n\x0b\x0c\r\x08\x1b')


def looks_like_text(file_path: str, sample_size: int = 8192) -> bool:
    """Sniff the head of a file for binary content (NUL bytes / control-byte density).

    Mirrors git's heuristic: any NUL in the sample means binary. Raises OSError if
    the file cannot be read.
    """
    with open(file_path, 'rb') as f:
        sample = f.read(sample_size)
    if not sample:
        return True
    if b'\x00' in sample:
        return False
    control = sum(1 for b in sample if b < 0x20 and b not in _TEXT_CONTROL_BYTES)
    return control / len(sample) < 0.05


# ---------------------------------------------------------------------------
# Converter wrapper – eliminates boilerplate in simple converters
# ---------------------------------------------------------------------------

def _run_converter(
    method_name: str,
    file_path: str,
    fn: Callable[[], str],
) -> tuple[str, str]:
    """Run *fn* and return ``(content, method_name)`` with uniform error handling."""
    try:
        result = fn()
        logger.info("Converted via %s: %s", method_name, file_path)
        return result, method_name
    except Exception as e:
        error_tag = f"{method_name}_error"
        return conversion_error(str(e), file_path=file_path, method=error_tag), error_tag


# ---------------------------------------------------------------------------
# Individual converters – each returns (content, method_name)
# ---------------------------------------------------------------------------

def convert_pdf_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert a PDF to text, falling back to OCR for scanned documents.

    OCR is only applied to the pages whose embedded text is unreadable, so a
    mostly machine-readable PDF with a few scanned inserts keeps its good text
    and only the bad pages are rasterized. A page that fails only over its line
    breaks or non-breaking spaces keeps its embedded text, followed by any OCR
    lines that text lacks.

    Pages are separated by ``"\\n\\f"``; ``content.split("\\f")`` gives one entry
    per page, blank pages included.
    """
    try:
        with open(file_path, 'rb') as f:
            reader = pypdf.PdfReader(f)
            try:
                page_texts = [page.extract_text() or "" for page in reader.pages]
            except Exception as e:
                if "EI stream not found" in str(e):
                    logger.warning("EI stream not found in %s, switching to OCR.", file_path)
                    page_texts = []
                else:
                    raise

        text = _join_pdf_pages(page_texts)

        # Judge the text without page separators: form feeds are non-printable
        # and would push documents with sparse pages below the threshold.
        # Repetition is only excused page by page below: passing the whole
        # document here would leave its scanned pages blank.
        if _is_text_quality_good("\n".join(page_texts)):
            logger.info("Extracted text from text-based PDF: %s", file_path)
            return text, 'pypdf_text'

        # Page count is unknown when extraction failed, so OCR the whole document.
        pages_needing_ocr: list[int] | None
        if page_texts:
            pages_needing_ocr = [
                index + 1
                for index, page_text in enumerate(page_texts)
                if not _is_text_quality_good(page_text, allow_repetition=True)
            ]
            if not pages_needing_ocr:
                logger.info("PDF text is good page-by-page, skipping OCR: %s", file_path)
                return text, 'pypdf_text'
        else:
            pages_needing_ocr = None

        logger.info(
            "Extracted text quality is low. Performing OCR fallback on %s page(s): %s",
            len(pages_needing_ocr) if pages_needing_ocr is not None else "all", file_path,
        )
        try:
            ocr_pages = _ocr_pdf_pages(file_path, pages_needing_ocr)
        except Exception as ocr_error:
            if text.strip():
                logger.warning("OCR fallback unavailable for %s, returning low-quality text: %s", file_path, ocr_error)
                return text, 'pypdf_text_low_quality'
            raise

        if any(page_text.strip() for page_text in ocr_pages.values()):
            if page_texts:
                merged = [
                    _merge_page_text(page_text, ocr_pages.get(index + 1, ""))
                    for index, page_text in enumerate(page_texts)
                ]
            else:
                # Pages that could not be rendered stay as blanks so later pages
                # keep their position.
                total_pages = max(_pdf_page_count(file_path), *ocr_pages)
                merged = [ocr_pages.get(page, "") for page in range(1, total_pages + 1)]

            partial = bool(page_texts) and len(ocr_pages) < len(page_texts)
            method = 'pytesseract_ocr_pdf_partial' if partial else 'pytesseract_ocr_pdf'
            logger.info("OCR succeeded on scanned PDF (%s): %s", method, file_path)
            return _join_pdf_pages(merged), method

        logger.warning("OCR returned empty output for %s; returning extracted text fallback.", file_path)
        return text, 'pypdf_text_low_quality'

    except Exception as e:
        return conversion_error(f"Could not process PDF: {e}", file_path=file_path, method='pdf_error'), 'pdf_error'


def convert_html_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert an HTML file to Markdown."""
    def _inner() -> str:
        html_content = _read_text_with_fallback_encodings(file_path, ['utf-8', 'utf-8-sig', 'cp1252'])
        h = html2text.HTML2Text()
        h.ignore_links = False
        return h.handle(html_content)
    return _run_converter('html2text', file_path, _inner)


def convert_docx_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert a DOCX file to Markdown."""
    return _run_converter('markitdown_docx', file_path, lambda: _markitdown.convert(file_path).text_content)


def convert_doc_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert a .doc file to Markdown using multiple fallback methods."""
    if not os.path.exists(file_path):
        return conversion_error("DOC file does not exist", file_path=file_path, method='doc_error'), 'doc_error'

    if os.path.getsize(file_path) == 0:
        return conversion_error("DOC file is empty", file_path=file_path, method='doc_empty'), 'doc_empty'

    # Try markitdown first
    try:
        result = _markitdown.convert(file_path)
        if result and hasattr(result, 'text_content') and result.text_content.strip():
            logger.info("Converted DOC via markitdown: %s", file_path)
            return result.text_content, 'markitdown_doc'
    except Exception as e:
        logger.warning("Markitdown failed for DOC %s: %s", file_path, e)

    # Fallback 1: pypandoc
    try:
        markdown = pypandoc.convert_file(file_path, 'markdown')
        if markdown and markdown.strip():
            logger.info("Converted DOC via pypandoc: %s", file_path)
            return markdown, 'pypandoc_doc'
    except Exception as e:
        logger.warning("Pypandoc failed for DOC %s: %s", file_path, e)

    # Fallback 2: docx2txt
    try:
        text = docx2txt.process(file_path)
        if text and text.strip():
            logger.info("Extracted DOC text via docx2txt: %s", file_path)
            return text, 'docx2txt_doc'
    except Exception as e:
        logger.warning("Docx2txt failed for DOC %s: %s", file_path, e)

    # Fallback 3: binary text extraction
    try:
        with open(file_path, 'rb') as f:
            content = f.read()
        for encoding in ['utf-8', 'latin-1', 'cp1252', 'ascii']:
            try:
                decoded = content.decode(encoding, errors='ignore')
                text_content = re.sub(r'[^\x20-\x7E\n\r\t]', '', decoded)
                text_content = re.sub(r'\s+', ' ', text_content).strip()
                if len(text_content) > 50:
                    logger.info("Extracted DOC text via binary fallback (%s): %s", encoding, file_path)
                    return text_content, 'binary_text_doc'
            except Exception:
                continue
    except Exception as e:
        logger.warning("Binary fallback failed for DOC %s: %s", file_path, e)

    file_size = os.path.getsize(file_path)
    logger.error("All conversion methods failed for DOC %s (size: %d bytes)", file_path, file_size)
    return (
        conversion_error(
            f"DOC file conversion failed: {os.path.basename(file_path)} - {file_size} bytes",
            file_path=file_path,
            method='doc_failed',
        ),
        'doc_failed',
    )


def convert_pptx_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert a .pptx file to text."""
    return _run_converter('markitdown_pptx', file_path, lambda: _markitdown.convert(file_path).text_content)


def convert_image_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert an image file (JPG, PNG, etc.) to text using OCR."""
    def _inner() -> str:
        with Image.open(file_path) as image:
            return _ocr_image(image)
    return _run_converter('pytesseract_ocr', file_path, _inner)


def convert_xml_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert an XML file to a formatted Markdown code block."""
    try:
        tree = DefusedET.parse(file_path)
        StdET.indent(tree, space="  ")
        root = tree.getroot()
        xml_str: str = StdET.tostring(root, encoding='unicode')  # type: ignore[arg-type]
        content = f"```xml\n{xml_str}\n```"
        logger.info("Converted XML to Markdown: %s", file_path)
        return content, 'xml_formatted'
    except DefusedET.ParseError:
        logger.warning("Could not parse XML %s, falling back to plain text.", file_path)
        return convert_txt_to_markdown(file_path)
    except Exception as e:
        return conversion_error(f"Could not process XML: {e}", file_path=file_path, method='xml_error'), 'xml_error'


def convert_spreadsheet_to_markdown(file_path: str) -> tuple[str, str]:
    """Convert a spreadsheet file (CSV, XLS, XLSX) to a Markdown table."""
    def _inner() -> str:
        file_ext = os.path.splitext(file_path)[1].lower()
        if file_ext == '.csv':
            csv_read_error = None
            for encoding in ('utf-8', 'utf-8-sig', 'cp1252', 'latin-1'):
                try:
                    df = pd.read_csv(file_path, encoding=encoding, sep=None, engine='python')
                    break
                except Exception as e:
                    csv_read_error = e
            else:
                raise csv_read_error or RuntimeError("Unable to read CSV")
        elif file_ext == '.xls':
            try:
                df = pd.read_excel(file_path, engine='xlrd')
            except Exception as xlrd_error:
                try:
                    df = pd.read_excel(file_path, engine='openpyxl')
                except Exception:
                    try:
                        with open(file_path, 'rb') as f:
                            head = f.read(4096).lower()
                        if b"<html" in head or b"<!doctype" in head or b"<table" in head:
                            logger.warning("Spreadsheet appears to be HTML; using HTML converter: %s", file_path)
                            content, _ = convert_html_to_markdown(file_path)
                            return content
                    except Exception:
                        pass
                    raise xlrd_error
        elif file_ext == '.xlsx':
            df = pd.read_excel(file_path, engine='openpyxl')
        else:
            return ""
        return df.to_markdown(index=False)
    return _run_converter('pandas_markdown', file_path, _inner)


def convert_txt_to_markdown(file_path: str) -> tuple[str, str]:
    """Read a plain text file and return its content."""
    return _run_converter(
        'plaintext', file_path,
        lambda: _read_text_with_fallback_encodings(file_path, ['utf-8', 'utf-8-sig', 'cp1252', 'latin-1']),
    )
