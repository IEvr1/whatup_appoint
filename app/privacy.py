"""Βοηθητικά για προστασία προσωπικών δεδομένων (GDPR) — καταγραφή χωρίς PII."""

from __future__ import annotations

import copy
from typing import Any

# GDPR - No personal data logging: χρησιμοποιείται για sanitize πριν από logger.info

_NAME_KEYS = frozenset(
    {
        "name",
        "first_name",
        "full_name",
        "customer_name",
        "attendee_name",
        "last_name",
        "display_name",
    }
)
_PHONE_KEYS = frozenset(
    {
        "phone",
        "whatsapp",
        "whatsapp_phone",
        "user_phone",
        "from",
        "phoneNumber",
        "mobile",
        "tel",
    }
)
# Μην καταγράφεις πλήρες κείμενο μηνύματος σε DEBUG (μπορεί να περιέχει PII)
_MESSAGE_KEYS = frozenset(
    {
        "message",
        "text",
        "user_message",
        "last_input_text",
        "body",
    }
)


def mask_phone(phone: str) -> str:
    """Μάσκα τηλεφώνου για logs (π.χ. 357XXXXX456)."""
    digits = "".join(c for c in str(phone) if c.isdigit())
    if len(digits) < 6:
        return "XXXX"
    return f"{digits[:3]}XXXXX{digits[-3:]}"


def sanitize_value_for_log(key: str, value: Any) -> Any:
    """Απλό κλειδί → ασφαλής τιμή για καταγραφή."""
    kl = key.lower()
    if kl in _PHONE_KEYS or kl.endswith("_phone"):
        if value is None:
            return None
        return mask_phone(str(value))
    if kl in _NAME_KEYS or "name" in kl or kl in ("email", "e-mail"):
        return "[redacted]"
    if kl in _MESSAGE_KEYS:
        if value is None:
            return None
        s = str(value)
        return f"[redacted: {len(s)} chars]"
    return value


def sanitize_payload_for_log(obj: Any) -> Any:
    """
    Αντίγραφο JSON-δομής με μάσκα τηλεφώνων και χωρίς ονόματα/μηνύματα σε plain text.
    # GDPR - No personal data logging
    """
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, dict):
                out[k] = sanitize_payload_for_log(v)
            elif isinstance(v, list):
                out[k] = [
                    sanitize_payload_for_log(x) if isinstance(x, (dict, list)) else x
                    for x in v
                ]
            else:
                out[k] = sanitize_value_for_log(k, v)
        return out
    if isinstance(obj, list):
        return [sanitize_payload_for_log(x) for x in obj]
    return obj


def deep_sanitize_for_log(obj: Any) -> Any:
    """Ίδιο με sanitize_payload_for_log (αντίγραφο δομής χωρίς τροποποίηση αρχικού)."""
    return sanitize_payload_for_log(copy.deepcopy(obj))
