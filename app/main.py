"""FastAPI: Manychat, Meta WhatsApp Cloud API, test chat, health."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from app.config import get_settings
from app.conversation import run_turn
from app.sheets import warm_sheets_cache
from app.reminder_sms import reminder_worker_loop
from app.privacy import sanitize_payload_for_log
from app.whatsapp_cloud import (
    describe_meta_whatsapp_payload,
    extract_whatsapp_text_event,
    send_whatsapp_interactive,
    send_whatsapp_text,
    verify_meta_signature,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_SEEN_MESSAGE_IDS: dict[str, float] = {}
_SEEN_TTL_SECONDS = 15 * 60

@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop = asyncio.Event()
    worker_task: asyncio.Task | None = None
    try:
        try:
            get_settings()
        except Exception:
            logger.warning(
                "Η εφαρμογή ξεκίνησε χωρίς πλήρεις ρυθμίσεις — το /webhook θα αποτυγχάνει μέχρι να οριστούν μεταβλητές."
            )
        try:
            await warm_sheets_cache()
        except Exception:
            logger.exception("Google Sheets: προφόρτωση cache απέτυχε (θα επιχειρηθεί ξανά κατά αίτηση)")
        worker_task = asyncio.create_task(reminder_worker_loop(stop))
        yield
    finally:
        stop.set()
        if worker_task is not None:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="Salon WhatsApp Booking", version="0.1.0", lifespan=lifespan)

# Για δοκιμές από πρόγραμμα περιήγησης (π.χ. test_chat.html στον ίδιο υπολογιστή)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _debug() -> bool:
    return os.environ.get("DEBUG", "").lower() in ("1", "true", "yes")


def _extract_phone_text_name(body: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """
    Προσπάθεια εξαγωγής τηλεφώνου, κειμένου και ονόματος από διάφορα σχήματα Manychat / custom.
    """
    phone = (
        body.get("phone")
        or body.get("whatsapp")
        or body.get("whatsapp_phone")
        or body.get("user_phone")
        or body.get("from")
    )
    text = (
        body.get("message")
        or body.get("text")
        or body.get("user_message")
        or body.get("last_input_text")
        or body.get("body")
    )
    name = body.get("name") or body.get("first_name") or body.get("full_name")

    for key in ("subscriber", "contact", "user", "data"):
        nested = body.get(key)
        if isinstance(nested, dict):
            phone = phone or nested.get("phone") or nested.get("whatsapp")
            text = text or nested.get("last_input_text") or nested.get("message")
            name = name or nested.get("first_name") or nested.get("name")

    if isinstance(phone, (int, float)):
        phone = str(int(phone))

    if phone:
        phone = str(phone).strip()
    if text is not None:
        text = str(text).strip()
    if name:
        name = str(name).strip()

    return phone, text, name


def _manychat_extract_phone_text_name(body: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Normalize expected Manychat payload variants into phone/text/first_name."""
    contact = body.get("contact") if isinstance(body.get("contact"), dict) else {}
    subscriber = body.get("subscriber") if isinstance(body.get("subscriber"), dict) else {}
    message = body.get("message") if isinstance(body.get("message"), dict) else {}

    phone = (
        contact.get("phone")
        or body.get("phone")
        or subscriber.get("phone")
        or body.get("whatsapp")
    )
    text = message.get("text") or body.get("text") or body.get("input")
    first_name = contact.get("first_name") or body.get("first_name") or body.get("name")

    if isinstance(phone, (int, float)):
        phone = str(int(phone))
    if phone is not None:
        phone = str(phone).strip()
    if text is not None:
        text = str(text).strip()
    if first_name is not None:
        first_name = str(first_name).strip()

    return phone or None, text or None, first_name or None


def _mask_phone(value: Any) -> Any:
    if value is None:
        return value
    text = str(value).strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 6:
        return text
    masked_digits = f"{digits[:3]}XXXXX{digits[-3:]}"
    return masked_digits


def _mask_manychat_payload(data: Any) -> Any:
    if isinstance(data, dict):
        masked: dict[str, Any] = {}
        for key, value in data.items():
            low = key.lower()
            if low in {"phone", "whatsapp"}:
                masked[key] = _mask_phone(value)
            else:
                masked[key] = _mask_manychat_payload(value)
        return masked
    if isinstance(data, list):
        return [_mask_manychat_payload(item) for item in data]
    return data


def _remember_message_id(message_id: str) -> bool:
    """
    Idempotency helper.
    Returns True when message_id is new, False when duplicate.
    """
    now = time.time()
    expired = [mid for mid, expiry in _SEEN_MESSAGE_IDS.items() if expiry <= now]
    for mid in expired:
        _SEEN_MESSAGE_IDS.pop(mid, None)

    if message_id in _SEEN_MESSAGE_IDS:
        return False

    _SEEN_MESSAGE_IDS[message_id] = now + _SEEN_TTL_SECONDS
    return True


@app.get("/health")
async def health() -> dict[str, str]:
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": "WhatupAssist",
    }


@app.get("/test_chat.html")
async def test_chat_page() -> FileResponse:
    """Φόρτωση της σελίδας δοκιμής μέσω HTTP — όχι file:// (αποφεύγει αποτυχίες fetch)."""
    path = _PROJECT_ROOT / "test_chat.html"
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(
            {"ok": False, "error": "Invalid JSON"},
            status_code=400,
        )

    # GDPR - No personal data logging (χρησιμοποιείται sanitize_payload_for_log)
    if _debug():
        safe = sanitize_payload_for_log(body if isinstance(body, dict) else {"_": body})
        logger.info("Webhook payload: %s", json.dumps(safe, ensure_ascii=False)[:4000])

    try:
        settings = get_settings()
    except Exception as e:
        logger.exception("Ρυθμίσεις")
        return JSONResponse(
            {
                "ok": False,
                "message": "Ρύθμιση διακομιστή ελλιπής (OPENAI / CALCOM).",
                "reply": "Ρύθμιση διακομιστή ελλιπής (OPENAI / CALCOM).",
                "detail": str(e),
            },
            status_code=500,
        )

    phone, text, _name = _extract_phone_text_name(body if isinstance(body, dict) else {})

    if not phone or not text:
        return JSONResponse(
            {
                "ok": False,
                "error": "Χρειάζομαι πεδία phone και message (ή ισοδύναμα στο JSON).",
                "message": "Δεν βρέθηκε τηλέφωνο ή μήνυμα στο αίτημα.",
                "reply": "Δεν βρέθηκε τηλέφωνο ή μήνυμα στο αίτημα.",
            },
            status_code=400,
        )

    turn = await run_turn(phone, text, settings)

    # Πεδία για Manychat: Dynamic Content — δέστε `message` ή `reply`
    return JSONResponse(
        {
            "ok": True,
            "message": turn.text,
            "reply": turn.text,
        }
    )


@app.post("/manychat/webhook")
async def manychat_webhook(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(
            {
                "version": "v2",
                "content": {
                    "messages": [
                        {
                            "type": "text",
                            "text": "Μη έγκυρο JSON αίτημα.",
                        }
                    ]
                },
            },
            status_code=400,
        )

    payload = body if isinstance(body, dict) else {}
    if _debug():
        masked = _mask_manychat_payload(payload)
        logger.info("Manychat payload: %s", json.dumps(masked, ensure_ascii=False)[:4000])

    try:
        settings = get_settings()
    except Exception:
        logger.exception("Ρυθμίσεις")
        return JSONResponse(
            {
                "version": "v2",
                "content": {
                    "messages": [
                        {
                            "type": "text",
                            "text": "Ρύθμιση διακομιστή ελλιπής (OPENAI / CALCOM).",
                        }
                    ]
                },
            },
            status_code=500,
        )

    phone, text, _first_name = _manychat_extract_phone_text_name(payload)
    if not phone or not text:
        return JSONResponse(
            {
                "version": "v2",
                "content": {
                    "messages": [
                        {
                            "type": "text",
                            "text": "Δεν βρέθηκε τηλέφωνο ή μήνυμα στο Manychat payload.",
                        }
                    ]
                },
            },
            status_code=400,
        )

    turn = await run_turn(phone, text, settings)
    return JSONResponse(
        {
            "version": "v2",
            "content": {
                "messages": [
                    {
                        "type": "text",
                        "text": turn.text,
                    }
                ]
            },
        }
    )


@app.get("/meta/webhook")
async def meta_webhook_verify(request: Request) -> PlainTextResponse:
    mode = request.query_params.get("hub.mode")
    challenge = request.query_params.get("hub.challenge")
    verify_token = request.query_params.get("hub.verify_token")

    settings = get_settings()
    if mode == "subscribe" and challenge and settings.whatsapp_verify_token and verify_token == settings.whatsapp_verify_token:
        return PlainTextResponse(challenge, status_code=200)
    return PlainTextResponse("Forbidden", status_code=403)


@app.post("/meta/webhook")
async def meta_webhook(request: Request) -> JSONResponse:
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    logger.info("POST /meta/webhook (%d bytes)", len(raw_body))

    try:
        settings = get_settings()
    except Exception:
        logger.exception("Ρυθμίσεις")
        return JSONResponse({"ok": False, "error": "Server configuration error"}, status_code=500)

    app_secret = (settings.whatsapp_app_secret or "").strip()
    if app_secret:
        if not verify_meta_signature(raw_body, signature, settings.whatsapp_app_secret):
            logger.warning(
                "POST /meta/webhook rejected: invalid X-Hub-Signature-256 (έλεγξε WHATSAPP_APP_SECRET στο .env = App Secret από developers.facebook.com)"
            )
            return JSONResponse({"ok": False, "error": "Invalid signature"}, status_code=403)
    elif settings.meta_webhook_skip_signature_verify:
        logger.warning(
            "POST /meta/webhook: META_WEBHOOK_SKIP_SIGNATURE_VERIFY=true — η υπογραφή ΔΕΝ ελέγχεται (μόνο για δοκιμές)"
        )
    else:
        logger.error(
            "POST /meta/webhook rejected: λείπει WHATSAPP_APP_SECRET. "
            "Βάλτε το App Secret (Meta App → Settings → Basic) ή προσωρινά META_WEBHOOK_SKIP_SIGNATURE_VERIFY=true μόνο για ngrok/τοπικά."
        )
        return JSONResponse(
            {
                "ok": False,
                "error": "Missing WHATSAPP_APP_SECRET — cannot verify webhook (see server logs)",
            },
            status_code=403,
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)

    payload_dict = payload if isinstance(payload, dict) else {}
    if _debug():
        safe = sanitize_payload_for_log(payload_dict)
        logger.info("Meta webhook payload: %s", json.dumps(safe, ensure_ascii=False)[:4000])

    phone, text, message_id = extract_whatsapp_text_event(payload_dict)
    if not phone or not text:
        hint = describe_meta_whatsapp_payload(payload_dict)
        # Delivery/read receipts: μόνο `statuses`, χωρίς `messages` — φυσιολογικό spam από Meta.
        log_fn = logger.debug if "has_statuses_only" in hint else logger.info
        log_fn(
            "POST /meta/webhook acknowledged, no inbound user text/interactive (%s) — "
            "συνήθως status update ή μη υποστηριζόμενος τύπος μηνύματος",
            hint,
        )
        return JSONResponse({"ok": True, "ignored": True})

    if message_id and not _remember_message_id(message_id):
        logger.info("POST /meta/webhook duplicate message_id (idempotency)")
        return JSONResponse({"ok": True, "duplicate": True})

    try:
        turn = await run_turn(phone, text, settings, channel="meta_whatsapp")
        if turn.interactive:
            await send_whatsapp_interactive(phone, turn.interactive, settings)
        else:
            await send_whatsapp_text(phone, turn.text, settings)
        logger.info("POST /meta/webhook processed ok (reply sent via Graph API)")
    except httpx.HTTPStatusError as e:
        detail = ""
        try:
            detail = (e.response.text or "")[:800]
        except Exception:
            pass
        logger.exception(
            "Meta webhook: αποτυχία αποστολής WhatsApp (Graph API). Response: %s",
            detail or e,
        )
        return JSONResponse({"ok": False, "error": "WhatsApp send failed"}, status_code=500)
    except ValueError as e:
        logger.exception("Meta webhook: ρύθμιση WhatsApp ελλιπής")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    except Exception:
        logger.exception("Meta webhook processing failed")
        return JSONResponse({"ok": False, "error": "Processing failed"}, status_code=500)

    return JSONResponse({"ok": True})
