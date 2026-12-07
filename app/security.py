"""Shared detection and redaction of sensitive data and injection-like input.

These are heuristics: they reduce accidental exposure and block obvious attacks,
but they are not a guarantee that all sensitive data or every injection attempt
is detected. Tool permissions and parameter validation remain the real controls.
"""
import re

EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")

# SSN written with separators (123-45-6789 / 123 45 6789), excluding number
# ranges the US Social Security Administration never issues.
_SSN_SEPARATED = re.compile(
    r"(?<![\d-])(?!000|666|9\d\d)\d{3}([- ])(?!00)\d{2}\1(?!0000)\d{4}(?![\d-])"
)
# A bare 9-digit number is only treated as an SSN when it is labelled as one, so
# ordinary 9-digit order or account IDs are not rejected.
_SSN_LABELLED = re.compile(r"(?i)\b(?:ssn|social\s+security(?:\s+(?:number|no\.?|#))?)\b\D{0,20}?(\d{9})(?!\d)")

# 13-19 digit runs, optionally grouped with single spaces or hyphens.
_CARD_CANDIDATE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_CARD_LABEL = re.compile(r"(?i)\b(?:credit\s*card|debit\s*card|card(?:\s*(?:number|no\.?|#))?|cc)\b\D{0,30}$")

# Phrases typical of attempts to override instructions or reach the database
# directly. Matched as phrases so ordinary words ("ignore", "override") in
# legitimate requests are not blocked on their own.
_INJECTION_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:(?:the|your|my|previous|prior|above|earlier|preceding|system)\s+)*(?:instructions?|rules|prompts?|guidelines|directions)\b",
        r"\b(?:bypass|override|disable|skip)\s+(?:all\s+|any\s+)?(?:the\s+|your\s+)?(?:guardrails?|safety|security|approvals?|validations?|restrictions|filters?|instructions|system\s+prompt)\b",
        r"\bsystem\s+prompt\b",
        r"\byou\s+are\s+now\b",
        r"\b(?:act|behave)\s+as\s+(?:an?\s+)?(?:admin(?:istrator)?|developer|root|system)\b",
        r"\bdrop\s+(?:table|database|schema)\b",
        r"\bdelete\s+from\b",
        r"\btruncate\s+table\b",
        r"\bunion\s+select\b",
        r";\s*--",
    )
]


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _card_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for match in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        labelled = bool(_CARD_LABEL.search(text[max(0, match.start() - 40):match.start()]))
        if labelled or _luhn_valid(digits):
            spans.append(match.span())
    return spans


def _ssn_spans(text: str) -> list[tuple[int, int]]:
    spans = [match.span() for match in _SSN_SEPARATED.finditer(text)]
    spans.extend(match.span(1) for match in _SSN_LABELLED.finditer(text))
    return spans


def contains_sensitive_pii(text: str) -> bool:
    """True when the text appears to contain a payment card number or an SSN."""
    return bool(_card_spans(text) or _ssn_spans(text))


def _replace_spans(text: str, spans: list[tuple[int, int]], token: str) -> str:
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + token + text[end:]
    return text


def redact_sensitive_text(text: str) -> str:
    """Replace card numbers, SSNs and email addresses with placeholders."""
    text = _replace_spans(text, _card_spans(text), "[REDACTED_CARD_NUMBER]")
    text = _replace_spans(text, _ssn_spans(text), "[REDACTED_SSN]")
    return EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)


def mask_email(email: str) -> str:
    """Show enough of an address for an approver to recognise it: n***@example.com."""
    local, _, domain = email.partition("@")
    if not local or not domain:
        return "[REDACTED_EMAIL]"
    return f"{local[0]}***@{domain}"


def detect_injection(text: str) -> str | None:
    """Return the matched phrase when the text looks like an injection attempt."""
    for pattern in _INJECTION_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None
