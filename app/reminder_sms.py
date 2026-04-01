"""Προγραμματισμένα SMS υπενθυμίσεων ραντεβού μέσω Twilio + SQLite."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Διάστημα ελέγχου pending υπενθυμίσεων (δευτερόλεπτα)
REMINDER_WORKER_INTERVAL_SEC = 15 * 60

_db_lock = threading.Lock()

_BOOKING_WEEKDAY_EL = (
    "Δευτέρα",
    "Τρίτη",
    "Τετάρτη",
    "Πέμπτη",
    "Παρασκευή",
    "Σάββατο",
    "Κυριακή",
)

_MONTHS_GENITIVE_EL = (
    "",
    "Ιανουαρίου",
    "Φεβρουαρίου",
    "Μαρτίου",
    "Απριλίου",
    "Μαΐου",
    "Ιουνίου",
    "Ιουλίου",
    "Αυγούστου",
    "Σεπτεμβρίου",
    "Οκτωβρίου",
    "Νοεμβρίου",
    "Δεκεμβρίου",
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_reminder_schedule(
    booked_at: datetime,
    appointment_start_utc: datetime,
    *,
    now: datetime | None = None,
) -> list[tuple[str, datetime]]:
    """
    Επιστρέφει λίστα (kind, send_at_utc) όπου kind ∈ {'24h','2_5h'}.
    Κανόνες: lead < 2,5h → κανένα· lead < 24h → μόνο 2_5h αν send_at > now· αλλιώς και τα δύο αν send_at > now.
    """
    now = _ensure_utc(now or datetime.now(timezone.utc))
    booked_at = _ensure_utc(booked_at)
    appointment_start_utc = _ensure_utc(appointment_start_utc)

    lead = appointment_start_utc - booked_at
    if lead < timedelta(hours=2, minutes=30):
        return []

    send_24h = appointment_start_utc - timedelta(hours=24)
    send_2_5h = appointment_start_utc - timedelta(hours=2, minutes=30)

    out: list[tuple[str, datetime]] = []
    if lead >= timedelta(hours=24):
        if send_24h > now:
            out.append(("24h", send_24h))
        if send_2_5h > now:
            out.append(("2_5h", send_2_5h))
    else:
        if send_2_5h > now:
            out.append(("2_5h", send_2_5h))
    return out


def format_day_line_el(dt_local: datetime) -> str:
    wd = _BOOKING_WEEKDAY_EL[dt_local.weekday()]
    month = _MONTHS_GENITIVE_EL[dt_local.month]
    return f"{wd} {dt_local.day} {month} {dt_local.year}"


def phone_to_e164(phone: str, default_country_code: str) -> str:
    """Απλή κανονικοποίηση E.164 για Twilio (κυρίως +357)."""
    raw = str(phone).strip()
    cc = (default_country_code or "+357").strip()
    if not cc.startswith("+"):
        cc = "+" + cc.lstrip("+")
    digits = "".join(c for c in raw if c.isdigit())
    if not digits:
        return ""
    if raw.startswith("+"):
        return "+" + digits
    cc_digits = cc[1:]
    if digits.startswith(cc_digits):
        return "+" + digits
    return cc + digits


def build_reminder_bodies(
    *,
    timezone_name: str,
    appointment_start_utc: datetime,
    service_label_el: str,
    business_name_el: str,
    business_whatsapp_phone_display: str,
) -> tuple[str, str]:
    tz = ZoneInfo(timezone_name)
    loc = appointment_start_utc.astimezone(tz)
    day_line = format_day_line_el(loc)
    time_hhmm = loc.strftime("%H:%M")
    svc = service_label_el.strip()
    biz = business_name_el.strip()
    wa = business_whatsapp_phone_display.strip()
    first = (
        f"Υπενθύμιση ραντεβού για {day_line} στις {time_hhmm} για {svc} στην {biz}. "
        f"Αν θέλετε αλλαγή, στείλετε μήνυμα στο {wa} μέσω WhatsApp."
    )
    second = (
        f"Υπενθύμιση ραντεβού σήμερα στις {time_hhmm} για {svc} στην {biz}. "
        f"Αν θέλετε αλλαγή, στείλετε μήνυμα στο {wa} μέσω WhatsApp."
    )
    return first, second


def _db_connect(path: str) -> sqlite3.Connection:
    p = Path(path)
    if p.parent and str(p.parent) not in (".", ""):
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_uid TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('24h', '2_5h')),
            send_at_utc TEXT NOT NULL,
            phone_e164 TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'cancelled', 'failed')),
            created_at TEXT NOT NULL,
            UNIQUE (booking_uid, kind)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reminders_pending_send ON scheduled_reminders (status, send_at_utc)"
    )
    conn.commit()


def init_db(path: str) -> None:
    with _db_lock:
        conn = _db_connect(path)
        try:
            _init_schema(conn)
        finally:
            conn.close()


def _insert_reminders(
    path: str,
    rows: list[tuple[str, str, str, str, str]],
) -> None:
    """rows: (booking_uid, kind, send_at_iso, phone_e164, body)"""
    if not rows:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    with _db_lock:
        conn = _db_connect(path)
        try:
            _init_schema(conn)
            for booking_uid, kind, send_at_iso, phone_e164, body in rows:
                conn.execute(
                    """
                    INSERT INTO scheduled_reminders (booking_uid, kind, send_at_utc, phone_e164, body, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(booking_uid, kind) DO UPDATE SET
                        send_at_utc = excluded.send_at_utc,
                        phone_e164 = excluded.phone_e164,
                        body = excluded.body,
                        status = CASE
                            WHEN scheduled_reminders.status = 'sent' THEN scheduled_reminders.status
                            ELSE 'pending'
                        END
                    """,
                    (booking_uid, kind, send_at_iso, phone_e164, body, now_iso),
                )
            conn.commit()
        finally:
            conn.close()


def _cancel_booking_rows(path: str, booking_uid: str) -> None:
    with _db_lock:
        conn = _db_connect(path)
        try:
            _init_schema(conn)
            conn.execute(
                "UPDATE scheduled_reminders SET status = 'cancelled' "
                "WHERE booking_uid = ? AND status = 'pending'",
                (booking_uid,),
            )
            conn.commit()
        finally:
            conn.close()


def _fetch_due(path: str, now_iso: str) -> list[sqlite3.Row]:
    with _db_lock:
        conn = _db_connect(path)
        try:
            _init_schema(conn)
            cur = conn.execute(
                "SELECT id, booking_uid, kind, send_at_utc, phone_e164, body FROM scheduled_reminders "
                "WHERE status = 'pending' AND send_at_utc <= ? ORDER BY send_at_utc ASC",
                (now_iso,),
            )
            return list(cur.fetchall())
        finally:
            conn.close()


def _mark_status(path: str, row_id: int, status: str) -> None:
    with _db_lock:
        conn = _db_connect(path)
        try:
            conn.execute("UPDATE scheduled_reminders SET status = ? WHERE id = ?", (status, row_id))
            conn.commit()
        finally:
            conn.close()


async def schedule_reminders_for_booking(
    settings: Settings,
    *,
    booking_uid: str,
    customer_phone: str,
    appointment_start_utc: datetime,
    booked_at: datetime,
    service_label_el: str,
) -> None:
    if not settings.reminder_sms_ready():
        return
    uid = str(booking_uid).strip()
    if not uid:
        return
    phone_e164 = phone_to_e164(customer_phone, settings.default_sms_country_code)
    if not phone_e164 or len(phone_e164) < 8:
        logger.warning("SMS reminder: άκυρο τηλέφωνο E.164, skip scheduling για booking %s", uid)
        return

    biz = (settings.effective_business_name_el() or "").strip()
    wa_disp = (settings.effective_business_whatsapp_phone_display() or "").strip()
    first_body, second_body = build_reminder_bodies(
        timezone_name=settings.timezone,
        appointment_start_utc=appointment_start_utc,
        service_label_el=service_label_el,
        business_name_el=biz,
        business_whatsapp_phone_display=wa_disp,
    )

    schedule = compute_reminder_schedule(booked_at, appointment_start_utc)
    if not schedule:
        logger.info("SMS reminder: κανένα προγραμματισμένο μήνυμα για booking %s (κανόνες χρόνου)", uid)
        return

    rows: list[tuple[str, str, str, str, str]] = []
    for kind, send_at in schedule:
        body = first_body if kind == "24h" else second_body
        rows.append((uid, kind, send_at.isoformat(), phone_e164, body))

    await asyncio.to_thread(_insert_reminders, settings.reminder_db_path, rows)
    logger.info("SMS reminder: προγραμματίστηκαν %d μηνύματα για booking %s", len(rows), uid)


async def cancel_reminders_for_booking(settings: Settings, booking_uid: str) -> None:
    if not settings.reminder_sms_enabled:
        return
    uid = str(booking_uid).strip()
    if not uid:
        return
    await asyncio.to_thread(_cancel_booking_rows, settings.reminder_db_path, uid)
    logger.info("SMS reminder: ακυρώθηκαν pending για booking %s", uid)


async def send_twilio_sms(settings: Settings, *, to_e164: str, body: str) -> tuple[bool, str | None]:
    sid = (settings.twilio_account_sid or "").strip()
    token = (settings.twilio_auth_token or "").strip()
    from_id = settings.twilio_from_for_sms()
    if not sid or not token or not from_id:
        return False, "Twilio ρυθμίσεις ελλιπείς"

    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                url,
                data={"To": to_e164, "From": from_id, "Body": body},
                auth=(sid, token),
            )
        if r.status_code in (200, 201):
            return True, None
        return False, r.text[:500]
    except httpx.HTTPError as e:
        return False, str(e)


async def process_due_reminders(settings: Settings) -> None:
    if not settings.reminder_sms_ready():
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = await asyncio.to_thread(_fetch_due, settings.reminder_db_path, now_iso)
    for row in rows:
        row_id = int(row["id"])
        ok, err = await send_twilio_sms(
            settings,
            to_e164=str(row["phone_e164"]),
            body=str(row["body"]),
        )
        if ok:
            await asyncio.to_thread(_mark_status, settings.reminder_db_path, row_id, "sent")
            logger.info("SMS reminder sent id=%s booking=%s kind=%s", row_id, row["booking_uid"], row["kind"])
        else:
            await asyncio.to_thread(_mark_status, settings.reminder_db_path, row_id, "failed")
            logger.error(
                "SMS reminder failed id=%s booking=%s: %s",
                row_id,
                row["booking_uid"],
                err,
            )


async def reminder_worker_loop(stop_event: asyncio.Event) -> None:
    """Κύκλος ~15 λεπτά μέχρι το stop_event."""
    try:
        init_db(get_settings().reminder_db_path)
    except Exception:
        logger.exception("SMS reminder DB init")
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=float(REMINDER_WORKER_INTERVAL_SEC))
            break
        except asyncio.TimeoutError:
            pass
        try:
            settings = get_settings()
            if settings.reminder_sms_ready():
                await process_due_reminders(settings)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("SMS reminder worker tick")
