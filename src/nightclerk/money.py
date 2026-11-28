"""Exact money and bank-account checks. No floats anywhere near money."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")

# IBAN lengths for the countries a small UK firm is likely to pay.
IBAN_LENGTHS = {
    "GB": 22, "IE": 22, "DE": 22, "FR": 27, "NL": 18, "BE": 16, "ES": 24,
    "IT": 27, "PT": 25, "LU": 20, "AT": 20, "CH": 21, "DK": 18, "SE": 24,
    "NO": 15, "FI": 18, "PL": 28, "CZ": 24,
}

_AMOUNT_RE = re.compile(r"^-?\d{1,12}(\.\d{1,2})?$")


def parse_amount(value: object) -> Decimal | None:
    """Parse '1,234.56', '£1,234.56' or '1234.5' into a Decimal with 2 places.

    Returns None for anything ambiguous: more than 2 decimals, European
    decimal commas, words, empty strings, or numbers over 12 digits.
    """
    if value is None:
        return None
    s = str(value).strip()
    for sym in ("£", "€", "$", "GBP", "EUR", "USD"):
        s = s.replace(sym, "")
    s = s.strip().replace(" ", "")
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d{1,2})?", s):
        s = s.replace(",", "")
    if not _AMOUNT_RE.fullmatch(s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(amount: Decimal, currency: str = "GBP") -> str:
    sym = {"GBP": "£", "EUR": "€", "USD": "$"}.get(currency, currency + " ")
    return f"{sym}{amount:,.2f}"


def normalize_iban(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"[\s\-]", "", str(value)).upper()
    return s or None


def iban_valid(value: str | None) -> bool:
    """ISO 13616 check: country length plus mod-97 == 1."""
    s = normalize_iban(value)
    if not s or not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", s):
        return False
    expected = IBAN_LENGTHS.get(s[:2])
    if expected is not None and len(s) != expected:
        return False
    rearranged = s[4:] + s[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1


def make_iban(country: str, bban: str) -> str:
    """Build a checksum-valid IBAN. Used only to create sandbox fixtures."""
    country = country.upper()
    bban = bban.upper()
    digits = "".join(str(int(ch, 36)) for ch in bban + country + "00")
    check = 98 - (int(digits) % 97)
    return f"{country}{check:02d}{bban}"


def mask_iban(value: str | None) -> str:
    s = normalize_iban(value)
    if not s:
        return "none"
    return f"{s[:4]}...{s[-4:]}"
