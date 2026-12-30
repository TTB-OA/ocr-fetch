"""Partial-page PDF OCR and OCR tuning, exercised without Tesseract/Poppler."""

import string
from pathlib import Path

import pytest

from ocr_fetch import converters

GOOD_PAGE = "The quick brown fox jumps over the lazy dog near the riverbank today."


class _FakePage:
    def __init__(self, text: str):
        self._text = text

    def extract_text(self) -> str:
        return self._text


def _fake_reader(page_texts: list[str]):
    class _Reader:
        def __init__(self, _stream):
            self.pages = [_FakePage(t) for t in page_texts]
    return _Reader


@pytest.fixture
def pdf_path(tmp_path: Path) -> str:
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4 placeholder")
    return str(path)


def test_only_bad_pages_are_ocrd(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([GOOD_PAGE, "", GOOD_PAGE, "\x00" * 400]))
    requested: list[list[int] | None] = []

    def fake_ocr(_path, pages=None):
        requested.append(pages)
        return {p: f"ocr page {p} with enough readable words to pass" for p in pages or []}

    monkeypatch.setattr(converters, "_ocr_pdf_pages", fake_ocr)
    content, method = converters.convert_pdf_to_markdown(pdf_path)

    assert requested == [[2, 4]]
    assert method == "pytesseract_ocr_pdf_partial"
    assert content.split("\n")[0] == GOOD_PAGE
    assert "ocr page 2" in content and "ocr page 4" in content


def test_all_pages_ocrd_reports_full_method(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader(["", ""]))
    monkeypatch.setattr(converters, "_ocr_pdf_pages", lambda _p, pages=None: {p: "scanned text" for p in pages or []})
    _, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pytesseract_ocr_pdf"


def test_good_pages_skip_ocr(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([GOOD_PAGE]))

    def fail_ocr(*_args, **_kwargs):
        raise AssertionError("OCR should not run")

    monkeypatch.setattr(converters, "_ocr_pdf_pages", fail_ocr)
    _, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pypdf_text"


@pytest.mark.parametrize(
    ("pages", "size", "expected"),
    [
        ([1, 2, 3, 4, 5], 2, [[1, 2], [3, 4], [5]]),
        ([1, 2, 5, 6, 9], 8, [[1, 2], [5, 6], [9]]),
        ([], 4, []),
    ],
)
def test_page_render_batches(pages, size, expected):
    assert list(converters._page_render_batches(pages, size)) == expected


def test_ocr_settings_from_env(monkeypatch):
    monkeypatch.setattr(converters, "_OCR_SETTINGS", None)
    monkeypatch.setenv("PDF_OCR_DPI", "10")
    monkeypatch.setenv("PDF_OCR_RENDER_BATCH", "not-a-number")
    monkeypatch.setenv("PDF_OCR_WORKERS", "1")
    settings = converters._ocr_settings()
    assert settings == {"dpi": 72, "render_batch": 8, "workers": 1}


def _no_ocr(*_args, **_kwargs):
    raise AssertionError("OCR should not run")


def test_embedded_text_splits_into_pages(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader(["", GOOD_PAGE, "", "Last page.", ""]))
    monkeypatch.setattr(converters, "_ocr_pdf_pages", _no_ocr)
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pypdf_text"
    assert content == f"\n\f{GOOD_PAGE}\n\f\n\fLast page.\n\f"
    assert [p.strip() for p in content.split("\f")] == ["", GOOD_PAGE, "", "Last page.", ""]


def test_form_feeds_inside_a_page_are_not_page_breaks(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([f"{GOOD_PAGE}\fmore", GOOD_PAGE]))
    monkeypatch.setattr(converters, "_ocr_pdf_pages", _no_ocr)
    content, _ = converters.convert_pdf_to_markdown(pdf_path)
    assert content.split("\f") == [f"{GOOD_PAGE} more\n", GOOD_PAGE]


def test_page_separator_does_not_affect_quality_check(monkeypatch, pdf_path):
    pages = [f"word{i} abcdefgh"[:12] for i in range(40)]
    # Guard: with the separators included, this document would fail the check.
    assert not converters._is_text_quality_good(converters.PDF_PAGE_SEPARATOR.join(pages))
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader(pages))
    monkeypatch.setattr(converters, "_ocr_pdf_pages", _no_ocr)
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pypdf_text"
    assert len(content.split("\f")) == 40


def test_ocr_keeps_blank_pages_in_place(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader(["", "", GOOD_PAGE, "\x00" * 400]))
    # Trailing form feeds mimic Tesseract's page separator.
    monkeypatch.setattr(converters, "_ocr_pdf_pages", lambda _p, _pages=None: {1: "one\n\f", 2: "\f", 4: "four\n\f"})
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pytesseract_ocr_pdf_partial"
    assert [p.strip() for p in content.split("\f")] == ["one", "", GOOD_PAGE, "four"]


@pytest.mark.parametrize(
    ("page_count", "expected"),
    [
        (4, ["one", "", "three", ""]),
        (1, ["one", "", "three"]),  # count unavailable: fall back to the last OCR'd page
    ],
)
def test_unreadable_pdf_keeps_unrendered_pages_blank(monkeypatch, pdf_path, page_count, expected):
    class _BrokenPage:
        def extract_text(self):
            raise ValueError("EI stream not found")

    class _Reader:
        def __init__(self, _stream):
            self.pages = [_BrokenPage()]

    monkeypatch.setattr(converters.pypdf, "PdfReader", _Reader)
    monkeypatch.setattr(converters, "_pdf_page_count", lambda _p: page_count)
    monkeypatch.setattr(converters, "_ocr_pdf_pages", lambda _p, _pages=None: {1: "one", 3: "three"})
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pytesseract_ocr_pdf"
    assert [p.strip() for p in content.split("\f")] == expected


REPETITIVE_TABLE = "\n".join(
    f"{number} regional director (compliance) appropriate TTB officer flavored whisky exceeds 2\u00bd% by volume"
    for number in [
        "Amend", "removing", "replacing", "section", "introductory", "concluding", "heading",
        "definition", "bottled", "straight", "blended", "distilled",
    ] * 4
)
# Glyph codes pypdf emits when a font has no usable character mapping.
GLYPH_CODES = "Privacy Act Information\n" + "/g58/g72/g3/g83/g85/g82/g89/g76/g71/g72" * 60
STAMP = "CONFIDENTIAL COPY " * 40


def test_readable_repetitive_page_keeps_embedded_text(monkeypatch, pdf_path):
    # Guard: repetition alone makes this page fail the strict check.
    assert not converters._is_text_quality_good(REPETITIVE_TABLE)
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([REPETITIVE_TABLE]))
    monkeypatch.setattr(converters, "_ocr_pdf_pages", _no_ocr)
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert method == "pypdf_text"
    assert content == REPETITIVE_TABLE


@pytest.mark.parametrize("garbage", [GLYPH_CODES, STAMP], ids=["glyph-codes", "stamp"])
def test_unreadable_repetitive_page_is_still_ocrd(garbage):
    assert not converters._is_text_quality_good(garbage, allow_repetition=True)


def _remap_letters(text: str, alphabet: str) -> str:
    return text.translate(str.maketrans(string.ascii_letters, alphabet + alphabet.upper()))


@pytest.mark.parametrize("offset", range(1, 26))
def test_repetitive_page_with_shifted_letters_is_still_ocrd(offset):
    letters = string.ascii_lowercase
    shifted = _remap_letters(REPETITIVE_TABLE, letters[offset:] + letters[:offset])
    assert not converters._is_text_quality_good(shifted, allow_repetition=True)


def test_repetitive_page_with_scrambled_letters_is_still_ocrd():
    scrambled = _remap_letters(REPETITIVE_TABLE, "qwertyuiopasdfghjklzxcvbnm")
    assert not converters._is_text_quality_good(scrambled, allow_repetition=True)


def test_scanned_page_in_repetitive_document_is_still_ocrd(monkeypatch, pdf_path):
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([REPETITIVE_TABLE, "", REPETITIVE_TABLE]))
    requested: list[list[int] | None] = []

    def fake_ocr(_path, pages=None):
        requested.append(pages)
        return {p: "scanned text" for p in pages or []}

    monkeypatch.setattr(converters, "_ocr_pdf_pages", fake_ocr)
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    assert requested == [[2]]
    assert method == "pytesseract_ocr_pdf_partial"
    assert [p.strip() for p in content.split("\f")] == [REPETITIVE_TABLE, "scanned text", REPETITIVE_TABLE]


# Slide text whose non-breaking spaces and short lines fail the printable check.
SLIDE = "Naming\n\u2013 Must\u00a0be\u00a0N&A\u00a0if\u00a0artificial\n\u2013 If\u00a0WONF\u00a0is\u00a0used,\u00a0natural\nmust\u00a0be\nincluded"


def test_slide_keeps_embedded_text_and_gains_screenshot_text(monkeypatch, pdf_path):
    # Guard: this page is sent to OCR.
    assert not converters._is_text_quality_good(SLIDE, allow_repetition=True)
    monkeypatch.setattr(converters.pypdf, "PdfReader", _fake_reader([SLIDE, SLIDE]))
    ocr = "e Naming\n- If WOMF is used, naturai\nmust be\nincluded\n\nVolume (GAL): 0.51\nEligible Alcohol (%): 5\n| =\n\f"
    monkeypatch.setattr(converters, "_ocr_pdf_pages", lambda _p, pages=None: {p: ocr for p in pages or []})
    content, method = converters.convert_pdf_to_markdown(pdf_path)
    combined = SLIDE + "\n\nVolume (GAL): 0.51\nEligible Alcohol (%): 5"
    assert content == converters.PDF_PAGE_SEPARATOR.join([combined, combined])
    assert method == "pytesseract_ocr_pdf"


def test_slide_without_extra_ocr_text_is_unchanged():
    assert converters._merge_page_text(SLIDE, "Naming\nMust be N&A if artificial") == SLIDE
    assert converters._merge_page_text(SLIDE, " \n") == SLIDE


@pytest.mark.parametrize("garbage", ["\x00" * 400, "\ufffd\x01 " * 80, GLYPH_CODES, ""])
def test_unreadable_page_is_replaced_by_ocr(garbage):
    assert converters._merge_page_text(garbage, "scanned text") == "scanned text"


SLIDE_OCR = "Naming\nMust be N&A if artificial\nIf WOMF is used, naturai\nmust be\nincluded\n"


@pytest.mark.parametrize("line", ["0.51", "12/31/24", "$4.50", "Naming: 80", "2021 2022 2023"])
def test_new_numbers_in_screenshots_are_kept(line):
    slide = SLIDE + "\nin\u00a02024"
    assert converters._merge_page_text(slide, SLIDE_OCR + "in 2024\n" + line) == f"{slide}\n\n{line}"


def test_form_line_is_kept_when_its_words_are_only_scattered_on_the_page():
    lines = [
        "Report losses of spirits", "On hand first of month", "Transferred in bond", "Processing plant number",
        "Received from dealers and users", "Withdrawn for fuel", "Operations manager signature",
        "Total gallons shipped", "Monthly total",
    ]
    form = "\n".join(lines).replace(" ", "\u00a0")
    title = "Monthly Report of Processing Operations"
    ocr = "\n".join([title, *lines])
    assert converters._merge_page_text(form, ocr) == f"{form}\n\n{title}"


def test_misread_line_is_dropped_when_a_better_match_is_elsewhere():
    # "hond" is as close to "bond" and "hold" as to "hand", the word it misreads.
    slide = f"{SLIDE}\nHand\u00a0first\n{GOOD_PAGE}\nBond hold"
    assert converters._merge_page_text(slide, f"{SLIDE_OCR}Hond farst\n{GOOD_PAGE}\nBond hold") == slide


def test_slide_with_remapped_letters_is_replaced_by_ocr():
    letters = string.ascii_lowercase
    for offset in range(1, 26):
        garbled = _remap_letters(SLIDE, letters[offset:] + letters[:offset])
        assert converters._merge_page_text(garbled, SLIDE_OCR) == SLIDE_OCR


def test_slide_that_ocr_barely_read_keeps_embedded_text():
    assert converters._merge_page_text(SLIDE, "6 Bureau\n") == f"{SLIDE}\n\n6 Bureau"


@pytest.mark.parametrize("line_break", ["\u2028", "\u2029", "\x85"])
def test_unusual_line_breaks_do_not_discard_embedded_text(line_break):
    slide = SLIDE.replace("\n", line_break)
    assert converters._merge_page_text(slide, SLIDE_OCR) == slide
