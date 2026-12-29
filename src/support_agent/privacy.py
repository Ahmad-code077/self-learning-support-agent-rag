"""Remove personal data before text is stored or sent for learning."""

from __future__ import annotations

import re

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_ORDER_NO = re.compile(r"#\d{3,}")
_URL_TOKEN = re.compile(r"https?://\S*(?:token|key|signature)=\S+", re.IGNORECASE)


def mask_pii(text: str) -> str:
    text = _URL_TOKEN.sub("[link]", text)
    text = _EMAIL.sub("[email]", text)
    text = _PHONE.sub("[phone]", text)
    return _ORDER_NO.sub("#[order]", text)
