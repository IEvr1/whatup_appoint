"""Meta WhatsApp Cloud API helpers: verify, parse, send (text + interactive)."""

from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Any

import httpx

from app.config import Settings


def verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str | None) -> bool:
    """
    Validate Meta webhook signature header: X-Hub-Signature-256.
    Expected format: sha256=<hexdigest>
    """
    if not raw_body or not signature_header or not app_secret:
        return False
    if not signature_header.startswith("sha256="):
        return False

    expected = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    received = signature_header.split("=", 1)[1].strip()
    return hmac.compare_digest(expected, received)


def extract_whatsapp_incoming_event(
    payload: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """
    First incoming user message: (phone, inbound_text, message_id).
    Supports type=text and type=interactive (button_reply / list_reply).
    For interactive, inbound_text is the reply **id** (stable token), not the visible title.
    """
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return None, None, None

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list):
                continue
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                phone = msg.get("from")
                message_id = msg.get("id")
                if phone is None:
                    continue
                phone_s = str(phone).strip()
                mid = str(message_id).strip() if message_id else None

                mtype = msg.get("type")
                if mtype == "text":
                    text_obj = msg.get("text")
                    text = text_obj.get("body") if isinstance(text_obj, dict) else None
                    if text is None:
                        continue
                    return phone_s, str(text).strip(), mid

                if mtype == "interactive":
                    inter = msg.get("interactive")
                    if not isinstance(inter, dict):
                        continue
                    itype = inter.get("type")
                    if itype == "button_reply":
                        br = inter.get("button_reply")
                        if isinstance(br, dict) and br.get("id") is not None:
                            return phone_s, str(br["id"]).strip(), mid
                    if itype == "list_reply":
                        lr = inter.get("list_reply")
                        if isinstance(lr, dict) and lr.get("id") is not None:
                            return phone_s, str(lr["id"]).strip(), mid

    return None, None, None


def extract_whatsapp_text_event(payload: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Συμβατότητα: ίδιο με extract_whatsapp_incoming_event (υποστηρίζει και interactive)."""
    return extract_whatsapp_incoming_event(payload)


def describe_meta_whatsapp_payload(payload: dict[str, Any]) -> str:
    """
    Σύντομη περιγραφή για logs (χωρίς PII): γιατί μπορεί να μην εξάγεται κείμενο.
    """
    parts: list[str] = []
    obj = payload.get("object")
    if obj:
        parts.append(f"object={obj}")
    entries = payload.get("entry")
    if not isinstance(entries, list) or not entries:
        parts.append("no_entry")
        return "; ".join(parts) if parts else "empty"
    e0 = entries[0]
    if not isinstance(e0, dict):
        parts.append("bad_entry")
        return "; ".join(parts)
    changes = e0.get("changes")
    if not isinstance(changes, list) or not changes:
        parts.append("no_changes")
        return "; ".join(parts)
    ch0 = changes[0]
    if not isinstance(ch0, dict):
        parts.append("bad_change")
        return "; ".join(parts)
    parts.append(f"field={ch0.get('field')}")
    val = ch0.get("value")
    if isinstance(val, dict):
        if isinstance(val.get("messages"), list) and val["messages"]:
            m0 = val["messages"][0]
            if isinstance(m0, dict):
                parts.append(f"msg_type={m0.get('type')}")
        if isinstance(val.get("statuses"), list) and val["statuses"]:
            parts.append("has_statuses_only")
    return "; ".join(parts)


# --- Stable ids for list rows (slot ISO) ---------------------------------

WA_SLOT_PREFIX = "wa_slt_"


def encode_slot_row_id(iso_start: str) -> str:
    """Row id ≤200 chars για WhatsApp list (ISO UTC από Cal.com)."""
    raw = iso_start.strip().encode("utf-8")
    b = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{WA_SLOT_PREFIX}{b}"


def decode_slot_row_id(row_id: str) -> str | None:
    if not row_id.startswith(WA_SLOT_PREFIX):
        return None
    tail = row_id[len(WA_SLOT_PREFIX) :]
    pad = "=" * (-len(tail) % 4)
    try:
        return base64.urlsafe_b64decode(tail + pad).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def wa_trim(text: str, max_chars: int) -> str:
    """Απλό όριο χαρακτήρων για τίτλους κουμπιών/γραμμών WhatsApp."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1] + "…"


def _messages_url(settings: Settings) -> str:
    base = settings.whatsapp_api_base_url.rstrip("/")
    version = settings.whatsapp_graph_api_version.strip("/")
    phone_number_id = settings.whatsapp_phone_number_id.strip()
    return f"{base}/{version}/{phone_number_id}/messages"


def _auth_headers(settings: Settings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.whatsapp_access_token}",
        "Content-Type": "application/json",
    }


async def send_whatsapp_text(to_phone: str, text: str, settings: Settings) -> dict[str, Any]:
    """Send a plain text WhatsApp message via Graph API."""
    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        raise ValueError("Missing WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID")

    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "text",
        "text": {"body": text},
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(_messages_url(settings), json=payload, headers=_auth_headers(settings))
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {"raw": data}


async def send_whatsapp_interactive(
    to_phone: str,
    interactive: dict[str, Any],
    settings: Settings,
) -> dict[str, Any]:
    """
    Στέλνει μήνυμα type=interactive (button ή list).
    Το `interactive` είναι το εσωτερικό αντικείμενο (type, body, action, ...).
    """
    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        raise ValueError("Missing WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID")

    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "interactive",
        "interactive": interactive,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(_messages_url(settings), json=payload, headers=_auth_headers(settings))
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {"raw": data}


def build_interactive_reply_buttons(*, body_text: str, buttons: list[tuple[str, str]]) -> dict[str, Any]:
    """
    Έως 3 reply buttons. buttons: (id, title) — title max ~20 χαρακτήρες (trim εδώ).
    """
    if len(buttons) > 3:
        buttons = buttons[:3]
    payload_buttons: list[dict[str, Any]] = []
    for bid, title in buttons:
        payload_buttons.append(
            {
                "type": "reply",
                "reply": {
                    "id": wa_trim(bid, 256),
                    "title": wa_trim(title, 20),
                },
            }
        )
    return {
        "type": "button",
        "body": {"text": wa_trim(body_text, 1024)},
        "action": {"buttons": payload_buttons},
    }


def build_interactive_list(
    *,
    body_text: str,
    open_list_button_label: str,
    sections: list[dict[str, Any]],
    footer_text: str | None = None,
) -> dict[str, Any]:
    """
    sections: [{"title": "...", "rows": [{"id","title","description"?}, ...]}]
    Συνολικά ≤10 rows σε όλα τα sections (έλεγχος στο caller).
    """
    out: dict[str, Any] = {
        "type": "list",
        "body": {"text": wa_trim(body_text, 1024)},
        "action": {
            "button": wa_trim(open_list_button_label, 20),
            "sections": sections,
        },
    }
    if footer_text:
        out["footer"] = {"text": wa_trim(footer_text, 60)}
    return out
