"""Look for personal information in a PDF before it is sent to Iris.

Iris does not screen documents: every page it gets goes to its AI provider.
This check runs on the connector first. A document that looks like it holds
student records waits for an instructor's decision (``awaiting_approval``)
and nothing of it is sent until they approve.

Each page's text is read, and a page that is an image with little or no
text (a scan) is also read with Tesseract OCR, up to
``PRIVACY_CHECK_OCR_PAGES`` pages per document. The check looks for:

* Social Security numbers
* payment card numbers that pass the Luhn check
* dates of birth (a date right after "date of birth", "DOB" and the like)
* student ID numbers (a number right after "student ID", "EMPLID" and the like)
* ``PRIVACY_CHECK_LIST_SIZE`` or more different email addresses, or phone
  numbers, which is what a roster or a contact list looks like

It does not look for names, and OCR does not read handwriting, so it is a
safety net and the disclaimer still asks faculty not to send student
records. Only what kind of thing was found, how often and on which pages is
kept, never the values.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any

import fitz  # PyMuPDF

from ..campus.scope import setting

logger = logging.getLogger(__name__)

# What each kind of finding is called on the privacy decision screens.
LABELS = {
    "ssn": "Social Security number",
    "card": "Payment card number",
    "dob": "Date of birth",
    "student_id": "Student ID number",
    "email_list": "List of email addresses",
    "phone_list": "List of phone numbers",
    "unchecked": "Scanned page the check could not read",
}

# A page with an image and less text than this is treated as a scan.
_MIN_TEXT_CHARS = 20
_OCR_DPI = 200
_OCR_TIMEOUT_SECONDS = 60

# Separators must match: 123-45-6789. Area 000, 666 and 900-999, group 00
# and serial 0000 are never issued.
_SSN_RE = re.compile(
    r"(?<![\w-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])"
)
# After a label the separators are optional: "SSN: 123456789".
_SSN_LABELED_RE = re.compile(
    r"\b(?:SSN|social\s+security(?:\s+(?:number|no\.?|#))?)\s*[:#-]?\s*"
    r"(?!000|666|9\d\d)\d{3}[- ]?(?!00)\d{2}[- ]?(?!0000)\d{4}(?![\w-])",
    re.IGNORECASE,
)
# 13 to 19 digits run together, in groups of four, or grouped 4-6-5.
_CARD_RE = re.compile(
    r"(?<![\w-])(?:\d{13,19}"
    r"|\d{4}([ -])\d{4}\1\d{4}\1\d{4}(?:\1\d{1,3})?"
    r"|\d{4}([ -])\d{6}\2\d{5})(?![\w-])"
)
_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE = (
    r"(?:\d{1,2}[/.-]\d{1,2}[/.-](?:\d{4}|\d{2})"
    r"|\d{4}-\d{2}-\d{2}"
    rf"|{_MONTHS}\s+\d{{1,2}},?\s+\d{{4}}"
    rf"|\d{{1,2}}\s+{_MONTHS}\s+\d{{4}})"
)
_DOB_RE = re.compile(
    r"\b(?:date\s+of\s+birth|birth\s*date|d\.?\s?o\.?\s?b\.?)(?![a-z])\s*[:#-]?\s*" + _DATE,
    re.IGNORECASE,
)
_STUDENT_ID_RE = re.compile(
    r"\b(?:student\s*(?:id|identification|number|no\.?|#)|emplid|empl\s*id|banner\s*id)"
    r"(?:\s*(?:number|no\.?|#))?\s*[:#-]?\s*[A-Z]?\d{5,10}\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<![\w-])(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"
)


@dataclass
class Finding:
    kind: str
    count: int
    pages: list[int]

    @property
    def label(self) -> str:
        return LABELS.get(self.kind, self.kind)


@dataclass
class PrivacyResult:
    pages: int = 0
    ocr_pages: list[int] = field(default_factory=list)
    # Scanned pages that were not read: OCR turned off or missing, over the
    # page limit, or failed.
    unchecked_pages: list[int] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    @property
    def hold(self) -> bool:
        return bool(self.findings)

    def summary(self) -> str:
        return ", ".join(f"{f.kind} x{f.count}" for f in self.findings) or "nothing found"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pages": self.pages,
            "ocr_pages": len(self.ocr_pages),
            "unchecked_pages": list(self.unchecked_pages),
            "findings": [
                {"kind": f.kind, "label": f.label, "count": f.count, "pages": f.pages}
                for f in self.findings
            ],
        }


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _is_card_number(digits: str) -> bool:
    """Issuer prefix, length and check digit of the major card networks."""
    n = len(digits)
    if digits[0] == "4":
        fits = n in (13, 16, 19)
    elif 51 <= int(digits[:2]) <= 55 or 2221 <= int(digits[:4]) <= 2720:
        fits = n == 16
    elif digits[:2] in ("34", "37"):
        fits = n == 15
    elif digits.startswith(("6011", "65")) or 644 <= int(digits[:3]) <= 649:
        fits = n in (16, 19)
    else:
        fits = False
    return fits and _luhn_ok(digits)


def _phone_key(match: str) -> str:
    return re.sub(r"\D", "", match)[-10:]


def scan_text(pages: list[tuple[int, str]], *, list_size: int) -> list[Finding]:
    """Findings in ``(page number, text)`` pairs."""
    counts: dict[str, int] = {}
    where: dict[str, set[int]] = {}

    def add(kind: str, page: int, n: int = 1) -> None:
        counts[kind] = counts.get(kind, 0) + n
        where.setdefault(kind, set()).add(page)

    emails: dict[str, int] = {}
    phones: dict[str, int] = {}
    for page, text in pages:
        ssn_spans = [m.span() for m in _SSN_RE.finditer(text)]
        if ssn_spans:
            add("ssn", page, len(ssn_spans))
        for m in _SSN_LABELED_RE.finditer(text):
            if not any(a <= m.end() - 1 and m.start() < b for a, b in ssn_spans):
                add("ssn", page)
        for m in _CARD_RE.finditer(text):
            if _is_card_number(re.sub(r"\D", "", m.group(0))):
                add("card", page)
        for _m in _DOB_RE.finditer(text):
            add("dob", page)
        for _m in _STUDENT_ID_RE.finditer(text):
            add("student_id", page)
        for m in _EMAIL_RE.finditer(text):
            emails.setdefault(m.group(0).lower(), page)
        for m in _PHONE_RE.finditer(text):
            phones.setdefault(_phone_key(m.group(0)), page)

    findings = [
        Finding(kind, counts[kind], sorted(where[kind]))
        for kind in ("ssn", "card", "dob", "student_id")
        if counts.get(kind)
    ]
    for kind, seen in (("email_list", emails), ("phone_list", phones)):
        if len(seen) >= list_size:
            findings.append(Finding(kind, len(seen), sorted(set(seen.values()))))
    return findings


def _ocr(page: fitz.Page, tesseract: str) -> str | None:
    pix = page.get_pixmap(dpi=_OCR_DPI, colorspace=fitz.csGRAY)
    try:
        done = subprocess.run(
            [tesseract, "stdin", "stdout", "-l", "eng"],
            input=pix.tobytes("png"),
            capture_output=True,
            timeout=_OCR_TIMEOUT_SECONDS,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Privacy check: OCR failed on page %d: %s", page.number + 1, exc)
        return None
    return done.stdout.decode("utf-8", "replace")


def check_pdf(pdf_bytes: bytes) -> PrivacyResult:
    """Read a PDF and report what personal information it seems to hold.

    Blocking (OCR takes a second or two a page): call it in a thread.
    """
    ocr_limit = max(0, int(setting("privacy_check_ocr_pages")))
    tesseract = shutil.which("tesseract") if ocr_limit else None
    result = PrivacyResult()
    texts: list[tuple[int, str]] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        result.pages = doc.page_count
        for page in doc:
            number = page.number + 1
            text = page.get_text("text")
            if len(text.strip()) < _MIN_TEXT_CHARS and page.get_images():
                ocr_text = None
                if tesseract and len(result.ocr_pages) < ocr_limit:
                    ocr_text = _ocr(page, tesseract)
                if ocr_text is None:
                    result.unchecked_pages.append(number)
                else:
                    result.ocr_pages.append(number)
                    text = f"{text}\n{ocr_text}"
            texts.append((number, text))
    result.findings = scan_text(texts, list_size=int(setting("privacy_check_list_size")))
    if result.unchecked_pages and setting("privacy_check_hold_unchecked"):
        result.findings.append(
            Finding("unchecked", len(result.unchecked_pages), list(result.unchecked_pages))
        )
    return result


def unreadable_result(pages: int) -> PrivacyResult:
    """The result for a document the check failed on: every page unchecked,
    and held."""
    unchecked = list(range(1, max(0, pages) + 1))
    return PrivacyResult(
        pages=pages,
        unchecked_pages=unchecked,
        findings=[Finding("unchecked", len(unchecked), unchecked)],
    )
