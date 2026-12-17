"""What the privacy check holds a document for, and what it lets through."""

from __future__ import annotations

import shutil

import fitz
import pytest
from connector.canvas import privacy_check
from connector.canvas.privacy_check import check_pdf, scan_text, unreadable_result
from connector.config import settings


def _kinds(text: str, *, list_size: int = 15) -> dict[str, int]:
    return {f.kind: f.count for f in scan_text([(1, text)], list_size=list_size)}


def _pdf(*pages: str, image_page: bool = False) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    if image_page:
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 100), False)
        pix.set_rect(pix.irect, (255, 255, 255))
        page.insert_image(fitz.Rect(72, 72, 272, 172), pixmap=pix)
    return doc.tobytes()


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "SSN: 123-45-6789",
    "Social Security Number 123456789",
    "Student 3: 078-05-1121 (made up)",
])
def test_social_security_numbers(text: str) -> None:
    assert _kinds(text) == {"ssn": 1}


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "Call 510-885-3000 for help.",
    "ISBN 978-0-13-468599-1",
    "Section 000-12-3456 and 900-12-3456 are not issued numbers.",
    "Course CHEM-111-01",
])
def test_numbers_that_are_not_social_security_numbers(text: str) -> None:
    assert "ssn" not in _kinds(text)


@pytest.mark.unit
def test_card_numbers_need_a_valid_check_digit() -> None:
    assert _kinds("Card 4111 1111 1111 1111") == {"card": 1}
    assert _kinds("Card 4111111111111112") == {}
    assert _kinds("Amex 3782 822463 10005") == {"card": 1}
    assert _kinds("ISBN 9780134685991") == {}


@pytest.mark.unit
def test_dates_of_birth_need_their_label() -> None:
    assert _kinds("Date of birth: 04/12/2003") == {"dob": 1}
    assert _kinds("DOB 2003-04-12") == {"dob": 1}
    assert _kinds("Born on March 4, 1850, Darwin wrote") == {}
    assert _kinds("Due 04/12/2027") == {}


@pytest.mark.unit
def test_student_id_numbers_need_their_label() -> None:
    assert _kinds("Student ID: 01234567") == {"student_id": 1}
    assert _kinds("EMPLID 7654321") == {"student_id": 1}
    assert _kinds("Student ID: ________") == {}
    assert _kinds("Room 1234567 is booked") == {}


@pytest.mark.unit
def test_contact_lists_count_different_entries() -> None:
    roster = " ".join(f"student{n}@example.edu" for n in range(15))
    assert _kinds(roster) == {"email_list": 15}
    syllabus = "Instructor: prof@example.edu, TA: ta@example.edu, ta@example.edu"
    assert _kinds(syllabus) == {}
    phones = " ".join(f"(510) 555-{n:04d}" for n in range(15))
    assert _kinds(phones) == {"phone_list": 15}
    assert _kinds(phones, list_size=20) == {}


@pytest.mark.unit
def test_findings_name_their_pages() -> None:
    findings = scan_text([(1, "Reading list"), (4, "SSN 123-45-6789"), (6, "SSN 123-45-6780")],
                         list_size=15)
    assert [(f.kind, f.count, f.pages) for f in findings] == [("ssn", 2, [4, 6])]


@pytest.mark.unit
def test_a_clean_pdf_goes_through() -> None:
    result = check_pdf(_pdf("Week 3: the water cycle", "Evaporation and condensation"))
    assert not result.hold
    assert result.pages == 2 and result.unchecked_pages == []


@pytest.mark.unit
def test_a_pdf_with_a_social_security_number_is_held_and_keeps_no_value() -> None:
    result = check_pdf(_pdf("Roster", "Jane Doe  SSN 123-45-6789"))
    assert result.hold
    saved = result.to_dict()
    assert saved["findings"] == [
        {"kind": "ssn", "label": "Social Security number", "count": 1, "pages": [2]},
    ]
    assert "123-45-6789" not in repr(saved)


@pytest.mark.unit
def test_a_scan_without_ocr_is_unchecked_and_held_only_when_asked(monkeypatch) -> None:
    monkeypatch.setattr(settings, "privacy_check_ocr_pages", 0)
    pdf = _pdf("Cover page text here", image_page=True)
    result = check_pdf(pdf)
    assert result.unchecked_pages == [2] and not result.hold
    monkeypatch.setattr(settings, "privacy_check_hold_unchecked", True)
    held = check_pdf(pdf)
    assert held.hold and held.findings[0].kind == "unchecked"


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="needs Tesseract")
def test_a_scanned_page_is_read_with_ocr(monkeypatch) -> None:
    monkeypatch.setattr(settings, "privacy_check_ocr_pages", 5)
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 120), "Student ID: 01234567", fontsize=24)
    image = page.get_pixmap(dpi=150)
    scan = fitz.open()
    scan.new_page().insert_image(fitz.Rect(0, 0, 612, 792), pixmap=image)
    result = check_pdf(scan.tobytes())
    assert result.ocr_pages == [1]
    assert [f.kind for f in result.findings] == ["student_id"]


@pytest.mark.unit
def test_ocr_stops_at_the_page_limit(monkeypatch) -> None:
    monkeypatch.setattr(settings, "privacy_check_ocr_pages", 1)
    monkeypatch.setattr(privacy_check.shutil, "which", lambda _name: "/usr/bin/tesseract")
    monkeypatch.setattr(privacy_check, "_ocr", lambda page, tesseract: "nothing here")
    result = check_pdf(_three_scans())
    assert result.ocr_pages == [1] and result.unchecked_pages == [2, 3]


def _three_scans() -> bytes:
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 50, 50), False)
    for _ in range(3):
        doc.new_page().insert_image(fitz.Rect(72, 72, 122, 122), pixmap=pix)
    return doc.tobytes()


@pytest.mark.unit
def test_a_short_page_without_images_is_read_as_text() -> None:
    result = check_pdf(_pdf("SSN 123-45-6789"))
    assert result.unchecked_pages == [] and [f.kind for f in result.findings] == ["ssn"]


@pytest.mark.unit
def test_a_document_the_check_failed_on_is_held() -> None:
    result = unreadable_result(3)
    assert result.hold and result.unchecked_pages == [1, 2, 3]
