"""Deterministic, conservative invoice page segmentation rules."""

import re
import string
from dataclasses import dataclass, field

TEXT_WINDOW_CHARS = 4000
HEADER_SEARCH_CHARS = 1500
HEADER_SEARCH_LINES = 20
HEADER_MAX_LINE_CHARS = 60
CONFIDENCE = frozenset({"high", "medium", "low"})
BOUNDARY_REASONS = frozenset(
    {
        "header_and_number_found",
        "header_and_new_number",
        "header_without_number",
        "boundary_header_without_number",
        "number_changed_without_header",
        "no_invoice_header_found",
        "content_before_first_header",
        "multiple_numbers_on_page",
        "no_boundary_detection_for_spreadsheet",
    }
)
INFORMATIONAL_REASONS = frozenset(
    {"page_marker_continuation", "repeated_header_same_number", "blank_page_attached"}
)
HEADER = re.compile(
    r"^(?:(?!#)[\W_])*(?:(?:proforma|commercial|tax)[ \t]+)?invoice"
    r"(?:(?!#)[\W_])*$",
    re.IGNORECASE,
)
NUMBER_LABEL = re.compile(
    r"(?<![A-Z0-9])(?:tax[ \t]+invoice[ \t]+no\.?|invoice[ \t]+number|"
    r"invoice[ \t]+no\.?|inv\.?[ \t]+no\.?)(?![A-Z0-9])"
    r"[ \t]*[:=\-]?[ \t]*([^ \t\r\n]+)|"
    r"(?<![A-Z0-9])(?:invoice[ \t]*#|inv\.?[ \t]*#)"
    r"[ \t]*[:=\-]?[ \t]*([^ \t\r\n]+)",
    re.IGNORECASE,
)
PAGE_MARKER = re.compile(r"\bpage[ \t]+(\d+)[ \t]+of[ \t]+\d+\b", re.IGNORECASE)
_NUMBER_EDGE_PUNCTUATION = string.punctuation + " \t\r\n\u00a0"


def window_text(length: int, head: str, tail: str) -> str:
    if length <= TEXT_WINDOW_CHARS:
        return head
    if length <= 2 * TEXT_WINDOW_CHARS:
        return head + tail[-(length - TEXT_WINDOW_CHARS) :]
    return head + "\n" + tail


def _normalise_number(value: str) -> str:
    return value.strip(_NUMBER_EDGE_PUNCTUATION).upper()


def _signals(text: str):
    area = text[:HEADER_SEARCH_CHARS]
    nonempty = (line for line in area.splitlines() if line.strip())
    header = any(
        len(line) <= HEADER_MAX_LINE_CHARS and HEADER.fullmatch(line.strip())
        for _, line in zip(range(HEADER_SEARCH_LINES), nonempty, strict=False)
    )
    numbers = {
        number
        for match in NUMBER_LABEL.finditer(text)
        if (number := _normalise_number(match.group(1) or match.group(2)))
    }
    marker = any(int(match.group(1)) > 1 for match in PAGE_MARKER.finditer(text))
    return header, numbers, marker, not text.strip()


def _finalize(segments, page_count):
    result = [segment.draft() for segment in segments]
    covered = []
    for draft in result:
        if draft["segment_index"] < 1 or draft["page_start"] < 1:
            raise ValueError("invalid segment draft")
        if draft["page_end"] < draft["page_start"] or not draft["reasons"]:
            raise ValueError("invalid segment draft")
        if draft["confidence"] not in CONFIDENCE:
            raise ValueError("invalid confidence")
        covered.extend(range(draft["page_start"], draft["page_end"] + 1))
    if covered != list(range(1, page_count + 1)):
        raise ValueError("segment coverage invariant violated")
    return result


@dataclass
class _Segment:
    segment_index: int
    page_start: int
    page_end: int
    status: str
    confidence: str
    reasons: list[str] = field(default_factory=list)
    invoice_number_hint: str | None = None

    def draft(self):
        return {
            "segment_index": self.segment_index,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "status": self.status,
            "confidence": self.confidence,
            "reasons": list(dict.fromkeys(self.reasons)),
            "invoice_number_hint": self.invoice_number_hint,
        }


def _new_segment(index, page, status, confidence, reason, number=None):
    return _Segment(index, page, page, status, confidence, [reason], number)


def segment_pages(pages, file_type):
    if not isinstance(pages, list):
        raise ValueError("pages must be a list")
    for expected, page in enumerate(pages, 1):
        if not isinstance(page, dict):
            raise ValueError("page must be a mapping")
        number = page.get("page_number")
        if type(number) is not int or number != expected:
            raise ValueError("pages must cover 1..N in ascending order")
        if "text" not in page:
            raise ValueError("page text is required")
        if page["text"] is not None and not isinstance(page["text"], str):
            raise ValueError("page text must be a string or None")
    if not pages:
        return []

    signals = [_signals(page["text"] or "") for page in pages]
    count = len(pages)
    if file_type.lower() in {"csv", "xls", "xlsx"}:
        return _finalize(
            [
                _Segment(
                    1, 1, count, "needs_review", "low", ["no_boundary_detection_for_spreadsheet"]
                )
            ],
            count,
        )

    headers = [index for index, signal in enumerate(signals) if signal[0]]
    page1_header, page1_numbers, _, _ = signals[0]
    hint_locked_null = len(page1_numbers) >= 2
    if page1_header:
        if len(page1_numbers) >= 2:
            segments = [_Segment(1, 1, 1, "needs_review", "medium", ["multiple_numbers_on_page"])]
            current_number = None
            first_invoice = 0
        elif page1_numbers:
            current_number = next(iter(page1_numbers))
            segments = [
                _Segment(
                    1,
                    1,
                    1,
                    "confirmed",
                    "high",
                    ["header_and_number_found"],
                    current_number,
                )
            ]
            first_invoice = 0
        else:
            current_number = None
            segments = [_Segment(1, 1, 1, "needs_review", "medium", ["header_without_number"])]
            first_invoice = 0
    elif not headers:
        reason = (
            "multiple_numbers_on_page" if len(page1_numbers) >= 2 else "no_invoice_header_found"
        )
        reasons = [reason]
        if any(signal[3] for signal in signals):
            reasons.append("blank_page_attached")
        return _finalize([_Segment(1, 1, count, "needs_review", "low", reasons)], count)
    else:
        first_invoice = headers[0]
        preamble_reasons = []
        if len(page1_numbers) >= 2:
            preamble_reasons.append("multiple_numbers_on_page")
        preamble_reasons.append("content_before_first_header")
        invoice_numbers = signals[first_invoice][1]
        ambiguous_invoice_page = len(invoice_numbers) >= 2
        hint_locked_null = hint_locked_null or ambiguous_invoice_page
        if ambiguous_invoice_page:
            preamble_reasons.append("multiple_numbers_on_page")
        if any(signal[3] for signal in signals[: first_invoice + 1]):
            preamble_reasons.append("blank_page_attached")
        page_end = first_invoice + 1
        if ambiguous_invoice_page:
            current_number = None
        else:
            current_number = next(iter(invoice_numbers), None)
        hint = current_number if len(page1_numbers) < 2 and not ambiguous_invoice_page else None
        segments = [
            _Segment(
                1,
                1,
                page_end,
                "needs_review",
                "low",
                preamble_reasons,
                hint,
            )
        ]

    for page_index in range(first_invoice + 1, count):
        header, numbers, marker, blank = signals[page_index]
        current = segments[-1]
        page_number = page_index + 1
        if len(numbers) >= 2:
            current.page_end = page_number
            current.status = "needs_review"
            if current.confidence != "low":
                current.confidence = "medium"
            current.reasons.append("multiple_numbers_on_page")
            continue

        number = next(iter(numbers), None)
        if header and number and number != current_number:
            current = _new_segment(
                len(segments) + 1,
                page_number,
                "confirmed",
                "high",
                "header_and_new_number",
                number,
            )
            segments.append(current)
            current_number = number
            hint_locked_null = False
        elif not header and number and current_number and number != current_number:
            current = _new_segment(
                len(segments) + 1,
                page_number,
                "needs_review",
                "medium",
                "number_changed_without_header",
                number,
            )
            segments.append(current)
            current_number = number
            hint_locked_null = False
        elif header and not number:
            if marker:
                current.page_end = page_number
                current.reasons.append("page_marker_continuation")
            else:
                current = _new_segment(
                    len(segments) + 1,
                    page_number,
                    "needs_review",
                    "medium",
                    "boundary_header_without_number",
                )
                segments.append(current)
                current_number = None
                hint_locked_null = False
        else:
            current.page_end = page_number
            if header and number == current_number:
                current.reasons.append("repeated_header_same_number")
            if marker and not header and not number:
                current.reasons.append("page_marker_continuation")
            if blank:
                current.reasons.append("blank_page_attached")
            if number and current_number is None:
                current_number = number
                if not hint_locked_null and (
                    current.page_start != 1 or "content_before_first_header" not in current.reasons
                ):
                    current.invoice_number_hint = number

    for segment in segments:
        if segment.confidence != "high" or any(
            reason in BOUNDARY_REASONS - {"header_and_number_found", "header_and_new_number"}
            for reason in segment.reasons
        ):
            segment.status = "needs_review"
    return _finalize(segments, count)
