"""Κλήσεις προς Cal.com API v2 (διαθέσιμες ώρες + δημιουργία κράτησης).

Οι ενώσεις event_type (CALCOM_EVENT_TYPE_ID_*) παραμένουν από .env.
Ονόματα/ετικέτες προσωπικού για το bot και το slug Cal.com: WHATSAPP_STAFF_OPTIONS_JSON + CALCOM_STAFF_FIELD_SLUG·
προαιρετικά επικαιροποίηση από φύλλο Staff στο Google Sheets (βλ. app.conversation.parse_staff_options).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

CALCOM_BASE = "https://api.cal.com"
SLOTS_API_VERSION = "2024-09-04"
BOOKINGS_API_VERSION = "2026-02-25"
EVENT_TYPES_API_VERSION = "2024-06-14"
SCHEDULES_API_VERSION = "2024-06-11"


def _headers_slots(settings: Settings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.calcom_api_key}",
        "cal-api-version": SLOTS_API_VERSION,
        "Content-Type": "application/json",
    }


def _headers_bookings(settings: Settings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.calcom_api_key}",
        "cal-api-version": BOOKINGS_API_VERSION,
        "Content-Type": "application/json",
    }


def _headers_event_types(settings: Settings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.calcom_api_key}",
        "cal-api-version": EVENT_TYPES_API_VERSION,
        "Content-Type": "application/json",
    }


def _headers_schedules(settings: Settings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.calcom_api_key}",
        "cal-api-version": SCHEDULES_API_VERSION,
        "Content-Type": "application/json",
    }


def _utc_iso_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def booking_start_local_datetime(booking: dict[str, Any], tz: ZoneInfo) -> datetime | None:
    start_s = booking.get("start")
    if not isinstance(start_s, str) or not start_s.strip():
        return None
    try:
        iso_clean = start_s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(tz)
    except (ValueError, TypeError):
        return None


def staff_label_from_booking(settings: Settings, booking: dict[str, Any]) -> str | None:
    slug = (settings.calcom_staff_field_slug or "").strip()
    if not slug:
        return None
    for key in ("bookingFieldsResponses", "responses", "bookingFields"):
        block = booking.get(key)
        if isinstance(block, dict):
            val = block.get(slug)
            if val is not None and str(val).strip():
                return str(val).strip()
    return None


def first_attendee_phone_raw(booking: dict[str, Any]) -> str | None:
    for a in booking.get("attendees") or []:
        if not isinstance(a, dict):
            continue
        p = str(a.get("phoneNumber") or "").strip()
        if p:
            return p
    return None


async def fetch_bookings_in_time_range(
    settings: Settings,
    *,
    after_start_utc: datetime,
    before_end_utc: datetime,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Όλες οι κρατήσεις (χωρίς φίλτρο email) στο [afterStart, beforeEnd) — απαιτεί API key με πρόσβαση ομάδας/λογαριασμού.
    """
    url = f"{CALCOM_BASE}/v2/bookings"
    collected: list[dict[str, Any]] = []
    cursor: str | None = None

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            for _ in range(50):
                params: dict[str, Any] = {
                    "status": "upcoming,unconfirmed",
                    "sortStart": "asc",
                    "take": 100,
                    "afterStart": _utc_iso_z(after_start_utc),
                    "beforeEnd": _utc_iso_z(before_end_utc),
                }
                if cursor:
                    params["cursor"] = cursor
                r = await client.get(url, headers=_headers_bookings(settings), params=params)
                if r.status_code >= 400:
                    logger.warning("Cal.com GET bookings range HTTP %s: %s", r.status_code, r.text[:400])
                    return [], f"Δεν ήταν δυνατή η αναζήτηση κρατήσεων ({r.status_code})."

                try:
                    body = r.json()
                except json.JSONDecodeError:
                    return [], "Άκυρη απάντηση Cal.com."

                if not isinstance(body, dict) or body.get("status") != "success":
                    return [], "Η αναζήτηση κρατήσεων στο Cal.com απέτυχε."

                raw = body.get("data")
                rows: list[dict[str, Any]] = []
                if isinstance(raw, list):
                    rows = [b for b in raw if isinstance(b, dict)]
                elif isinstance(raw, dict):
                    inner = raw.get("bookings") or raw.get("items")
                    if isinstance(inner, list):
                        rows = [b for b in inner if isinstance(b, dict)]
                collected.extend(rows)

                pag = body.get("pagination")
                next_cursor = None
                if isinstance(pag, dict):
                    next_cursor = pag.get("nextCursor") or pag.get("cursor")
                    if pag.get("hasNextPage") is False:
                        next_cursor = None
                if not next_cursor:
                    break
                cursor = str(next_cursor).strip() or None
                if not cursor:
                    break

        return collected, None
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com GET bookings range")
        return [], f"Σφάλμα δικτύου κατά την αναζήτηση κρατήσεων: {e}"


async def get_schedule(settings: Settings, schedule_id: int) -> dict[str, Any] | None:
    url = f"{CALCOM_BASE}/v2/schedules/{int(schedule_id)}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(url, headers=_headers_schedules(settings))
        if r.status_code >= 400:
            logger.warning("Cal.com GET schedule %s → %s %s", schedule_id, r.status_code, r.text[:400])
            return None
        body = r.json()
        if not isinstance(body, dict) or body.get("status") != "success":
            return None
        data = body.get("data")
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, TypeError, ValueError) as e:
        logger.warning("Cal.com GET schedule %s: %s", schedule_id, e)
        return None


async def patch_schedule(
    settings: Settings,
    schedule_id: int,
    payload: dict[str, Any],
) -> tuple[bool, str | None]:
    url = f"{CALCOM_BASE}/v2/schedules/{int(schedule_id)}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.patch(url, headers=_headers_schedules(settings), json=payload)
        if r.status_code in (200, 201):
            return True, None
        try:
            body = r.json()
        except json.JSONDecodeError:
            body = {"raw": r.text}
        logger.warning("Cal.com PATCH schedule %s HTTP %s: %s", schedule_id, r.status_code, r.text[:400])
        msg = _format_cal_error(r.status_code, body)
        return False, msg
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com PATCH schedule")
        return False, f"Σφάλμα δικτύου: {e}"


async def block_local_date_on_schedule(
    settings: Settings,
    schedule_id: int,
    block_date: date,
) -> tuple[bool, str | None]:
    """
    Προσθέτει date override (00:00–23:59 τοπικά) — αντικαθιστά υπάρχον override την ίδια ημερομηνία.
    Η σημασιολογία του Cal.com για «κλειστή ημέρα» εξαρτάται από το event type· ελέγξτε στο Cal UI αν χρειάζεται.
    """
    sch = await get_schedule(settings, schedule_id)
    if not sch:
        return False, "Δεν ήταν δυνατή η ανάγνωση του schedule από Cal.com."

    overrides_in = sch.get("overrides") or []
    overrides: list[dict[str, Any]] = []
    if isinstance(overrides_in, list):
        for o in overrides_in:
            if isinstance(o, dict) and o.get("date"):
                overrides.append(
                    {
                        "date": str(o["date"]),
                        "startTime": str(o.get("startTime") or "00:00"),
                        "endTime": str(o.get("endTime") or "23:59"),
                    }
                )

    date_str = block_date.isoformat()
    merged = [o for o in overrides if o.get("date") != date_str]
    merged.append({"date": date_str, "startTime": "00:00", "endTime": "23:59"})

    availability = sch.get("availability")
    if not isinstance(availability, list):
        availability = []

    patch_body: dict[str, Any] = {
        "name": sch.get("name") or "Schedule",
        "timeZone": sch.get("timeZone") or settings.timezone,
        "availability": availability,
        "isDefault": bool(sch.get("isDefault", True)),
        "overrides": merged,
    }
    return await patch_schedule(settings, schedule_id, patch_body)


async def block_local_date_on_all_staff_schedules(
    settings: Settings,
    block_date: date,
) -> tuple[int, list[str]]:
    """
    Επιστρέφει (επιτυχείς_προσθήκες, λίστα_σφαλμάτων_κειμένου).
    """
    mapping = settings.calcom_staff_schedule_ids()
    if not mapping:
        return 0, ["Δεν έχει οριστεί CALCOM_STAFF_SCHEDULE_IDS_JSON."]
    errs: list[str] = []
    ok_count = 0
    for key, sid in mapping.items():
        ok, err = await block_local_date_on_schedule(settings, sid, block_date)
        if ok:
            ok_count += 1
        elif err:
            errs.append(f"{key}: {err}")
        else:
            errs.append(f"{key}: άγνωστο σφάλμα")
    return ok_count, errs


async def fetch_event_type_by_id(settings: Settings, event_type_id: int) -> dict[str, Any] | None:
    """
    Μεταδεδομένα ενός event type από Cal.com (τίτλος, διάρκεια).
    Επιστρέφει dict με κλειδιά: id, title, length_minutes ή None αν αποτύχει.
    """
    url = f"{CALCOM_BASE}/v2/event-types/{int(event_type_id)}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(url, headers=_headers_event_types(settings))
        if r.status_code >= 400:
            logger.warning("Cal.com GET event-type %s → %s %s", event_type_id, r.status_code, r.text[:400])
            return None
        body = r.json()
        if not isinstance(body, dict) or body.get("status") != "success":
            logger.warning("Cal.com event-type %s unexpected body: %s", event_type_id, str(body)[:400])
            return None
        data = body.get("data")
        if not isinstance(data, dict):
            return None
        eid = data.get("id")
        if eid is None:
            return None
        title = str(data.get("title") or "").strip() or f"Event {eid}"
        raw_len = data.get("lengthInMinutes")
        length_minutes = int(raw_len) if raw_len is not None else 30
        return {"id": int(eid), "title": title, "length_minutes": length_minutes}
    except (httpx.HTTPError, TypeError, ValueError) as e:
        logger.warning("Cal.com event-type %s: %s", event_type_id, e)
        return None


async def fetch_event_types_catalog(settings: Settings) -> list[dict[str, Any]]:
    """Φορτώνει μεταδεδομένα για όλα τα event type ids του .env (χωρίς διπλότυπα)."""
    seen: set[int] = set()
    ids: list[int] = []
    for eid in settings.list_event_type_ids():
        if eid not in seen:
            seen.add(eid)
            ids.append(eid)
    results = await asyncio.gather(*[fetch_event_type_by_id(settings, i) for i in ids])
    return [r for r in results if r is not None]


def local_day_to_utc_range(day: date, tz: ZoneInfo) -> tuple[str, str]:
    """Όρια ημέρας στην τοπική ζώνη → ISO UTC για query Cal.com."""
    start_local = datetime.combine(day, time.min, tzinfo=tz)
    end_local = datetime.combine(day, time.max, tzinfo=tz)
    start_utc = start_local.astimezone(ZoneInfo("UTC"))
    end_utc = end_local.astimezone(ZoneInfo("UTC"))
    return (
        start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        end_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )


def _parse_slot_entries(items: list[Any]) -> list[str]:
    """Εξαγωγή χρονοσήμειων έναρξης από κάθε slot (string ή object)."""
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            s = item.get("start")
            if s:
                out.append(s)
        else:
            continue
    return out


def _collect_slots_from_response(data: dict[str, Any]) -> list[str]:
    """Συλλογή όλων των slots από το data object της απάντησης."""
    slots: list[str] = []
    if not isinstance(data, dict):
        return slots
    for _day_key, day_slots in data.items():
        if not isinstance(day_slots, list):
            continue
        slots.extend(_parse_slot_entries(day_slots))
    slots.sort()
    return slots


async def fetch_available_slots(
    settings: Settings,
    *,
    event_type_id: int,
    day: date,
    time_zone: str,
    duration_minutes: int,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[str], str | None]:
    """
    Επιστρέφει λίστα ISO start times (όπως από Cal.com) για μία ημερομηνία.
    error: μήνυμα σφάλματος στα Ελληνικά ή None.
    """
    tz = ZoneInfo(time_zone)
    start_q, end_q = local_day_to_utc_range(day, tz)
    params = {
        "eventTypeId": event_type_id,
        "start": start_q,
        "end": end_q,
        "timeZone": time_zone,
        "duration": duration_minutes,
    }
    url = f"{CALCOM_BASE}/v2/slots"
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=30.0)

    try:
        assert client is not None
        r = await client.get(url, headers=_headers_slots(settings), params=params)
        if r.status_code >= 400:
            err_txt = r.text[:500]
            # GDPR - No personal data logging (μόνο status + μήνυμα σφάλματος API)
            logger.warning("Cal.com slots error %s: %s", r.status_code, err_txt)
            return [], f"Σφάλμα Cal.com ({r.status_code}). Δοκιμάστε ξανά αργότερα."

        body = r.json()
        inner = body.get("data") or {}
        if isinstance(inner, dict):
            slots = _collect_slots_from_response(inner)
        else:
            slots = []

        return slots, None
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com slots")
        return [], f"Δίκτυο/HTTP σφάλμα: {e}"
    finally:
        if own_client and client is not None:
            await client.aclose()


async def fetch_slots_multi_days(
    settings: Settings,
    *,
    event_type_id: int,
    start_day: date,
    time_zone: str,
    duration_minutes: int,
    max_days: int = 7,
    max_slots: int = 3,
) -> tuple[list[str], list[date], str | None]:
    """
    Ψάχνει διαδοχικές ημέρες (το πολύ max_days, προεπιλογή 7) μέχρι να βρει
    έως max_slots διαθέσιμα slots — σταματά νωρίς όταν γεμίσει η λίστα.
    Επιστρέφει (slots, ημερομηνίες_που_ψάχτηκαν, σφάλμα).
    """
    collected: list[str] = []
    searched: list[date] = []
    last_err: str | None = None

    async with httpx.AsyncClient(timeout=30.0) as client:
        for offset in range(max_days):
            d = start_day + timedelta(days=offset)
            searched.append(d)
            day_slots, err = await fetch_available_slots(
                settings,
                event_type_id=event_type_id,
                day=d,
                time_zone=time_zone,
                duration_minutes=duration_minutes,
                client=client,
            )
            if err:
                last_err = err
            for s in day_slots:
                if s not in collected:
                    collected.append(s)
                if len(collected) >= max_slots:
                    return collected[:max_slots], searched, None

    if not collected and last_err:
        return [], searched, last_err
    return collected[:max_slots], searched, None


def format_whatsapp_phone_display(phone: str) -> str:
    """Τηλέφωνο σε μορφή +357... για τίτλους/εμφάνιση στο Cal.com (όλα τα ψηφία, όχι μόνο τα τελευταία 12)."""
    digits = "".join(c for c in str(phone) if c.isdigit())
    if not digits:
        return (str(phone).strip() or "—").strip()
    return f"+{digits}"


def attendee_email_for_phone(settings: Settings, phone: str) -> str:
    """
    Το Cal.com απαιτεί email για τον attendee· το WhatsApp δεν δίνει email.
    Αν δεν ορίσετε DEFAULT_BOOKING_EMAIL, χρησιμοποιείται συνθετικό
    whatsapp.{τελευταία_ψηφία}@example.com — τα ψηφία ταιριάζουν με το WhatsApp (ίδιο με το + στον τίτλο).
    """
    if settings.default_booking_email:
        return settings.default_booking_email
    digits = "".join(c for c in phone if c.isdigit())[-12:] or "unknown"
    # example.com: reserved domain — αποδεκτό για τεστ· σε παραγωγή ορίστε DEFAULT_BOOKING_EMAIL
    return f"whatsapp.{digits}@example.com"


def _merge_booking_fields_responses(
    settings: Settings,
    *,
    meeting_title: str,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    Συγχώνευση bookingFieldsResponses: πρώτα JSON από .env, μετά τίτλος κράτησης (slug από ρυθμίσεις),
    τέλος extra (π.χ. προσωπικό). Ο τίτλος επιβάλλεται ώστε να είναι «Προσωπικό - Υπηρεσία - Τηλ».
    """
    out: dict[str, str] = {}
    raw = settings.calcom_booking_fields_responses_json
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out.update({str(k): str(v) for k, v in parsed.items()})
        except (json.JSONDecodeError, TypeError):
            logger.warning("Invalid CALCOM_BOOKING_FIELDS_RESPONSES_JSON")

    slug = (settings.calcom_booking_title_field_slug or "title").strip() or "title"
    out[slug] = meeting_title
    alt = (settings.calcom_booking_title_field_slug_alt or "").strip()
    if alt:
        out[alt] = meeting_title

    if extra:
        out.update({str(k): str(v) for k, v in extra.items() if v})
    return out


async def create_booking(
    settings: Settings,
    *,
    event_type_id: int,
    start_utc: datetime,
    attendee_name: str,
    attendee_phone: str,
    time_zone: str,
    meeting_title: str | None = None,
    booking_fields_extra: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Δημιουργία κράτησης. Επιστρέφει (payload_απάντησης, σφάλμα_ελληνικά).
    start_utc πρέπει να είναι timezone-aware UTC.
    """
    email = attendee_email_for_phone(settings, attendee_phone)
    title_default = meeting_title or f"{attendee_name} — WhatsApp"
    booking_fields = _merge_booking_fields_responses(
        settings,
        meeting_title=title_default,
        extra=booking_fields_extra,
    )
    # Cal.com v2: start UTC ISO 8601, eventTypeId ακέραιος, attendee (name, email, timeZone, language)
    payload: dict[str, Any] = {
        "start": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "eventTypeId": int(event_type_id),
        "attendee": {
            "name": attendee_name,
            "email": email,
            "timeZone": time_zone,
            "language": "el",
        },
        "bookingFieldsResponses": booking_fields,
        "metadata": {
            "whatsapp_meeting_title": title_default[:500],
        },
    }
    # Μην στέλνετε lengthInMinutes αν το event type έχει μία σταθερή διάρκεια — το Cal.com επιστρέφει 400.

    logger.info("Booking payload: %s", payload)

    url = f"{CALCOM_BASE}/v2/bookings"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                url,
                headers=_headers_bookings(settings),
                json=payload,
            )
            body: Any = None
            try:
                body = r.json()
            except json.JSONDecodeError:
                body = {"raw": r.text}

            if r.status_code == 201 or r.status_code == 200:
                return body, None

            response_data = body if isinstance(body, dict) else {"raw": body}
            logger.error("Cal.com booking error: %s", response_data)
            msg = _format_cal_error(r.status_code, body)
            return None, msg
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com booking")
        return None, f"Σφάλμα δικτύου κατά την κράτηση: {e}"


def _digits_only(s: str) -> str:
    return "".join(c for c in str(s) if c.isdigit())


def _attendee_phone_matches(booking: dict[str, Any], phone: str) -> bool:
    want = _digits_only(phone)
    if not want:
        return True
    for a in booking.get("attendees") or []:
        if not isinstance(a, dict):
            continue
        p = _digits_only(str(a.get("phoneNumber") or ""))
        if not p:
            continue
        if len(want) >= 9 and len(p) >= 9:
            if want[-9:] == p[-9:] or want[-12:] == p[-12:]:
                return True
        if want == p or (len(want) >= 6 and len(p) >= 6 and (want in p or p in want)):
            return True
    return False


def _booking_has_any_attendee_phone(booking: dict[str, Any]) -> bool:
    for a in booking.get("attendees") or []:
        if isinstance(a, dict) and _digits_only(str(a.get("phoneNumber") or "")):
            return True
    return False


def filter_bookings_for_whatsapp_phone(
    settings: Settings,
    phone: str,
    bookings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Όταν DEFAULT_BOOKING_EMAIL είναι κοινό για όλους, φιλτράρει με το τηλέφωνο στους attendees.
    Με μοναδικό email ανά WhatsApp (whatsapp.*@example.com) δεν χρειάζεται φίλτρο τηλεφώνου.
    """
    out: list[dict[str, Any]] = []
    for b in bookings:
        if not isinstance(b, dict):
            continue
        status = str(b.get("status") or "").lower()
        if status in ("cancelled", "canceled"):
            continue
        if settings.default_booking_email:
            if _booking_has_any_attendee_phone(b):
                if not _attendee_phone_matches(b, phone):
                    continue
            else:
                logger.warning(
                    "Cal.com booking %s: no attendee phoneNumber — skipping with DEFAULT_BOOKING_EMAIL",
                    b.get("uid"),
                )
                continue
        out.append(b)
    return out


async def fetch_bookings_for_phone(
    settings: Settings,
    phone: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Ενεργά (μη ακυρωμένα) μελλοντικά ραντεβού για τον πελάτη: GET /v2/bookings με attendeeEmail
    όπως στο create_booking (attendee_email_for_phone).
    """
    email = attendee_email_for_phone(settings, phone)
    url = f"{CALCOM_BASE}/v2/bookings"
    params: dict[str, Any] = {
        "attendeeEmail": email,
        "status": "upcoming,unconfirmed",
        "sortStart": "asc",
        "take": 50,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(url, headers=_headers_bookings(settings), params=params)
        if r.status_code >= 400:
            logger.warning("Cal.com GET bookings HTTP %s: %s", r.status_code, r.text[:400])
            return [], f"Δεν ήταν δυνατή η αναζήτηση κρατήσεων ({r.status_code}). Δοκιμάστε αργότερα."

        body: Any = None
        try:
            body = r.json()
        except json.JSONDecodeError:
            return [], "Άκυρη απάντηση Cal.com κατά την αναζήτηση κρατήσεων."

        if not isinstance(body, dict) or body.get("status") != "success":
            return [], "Η αναζήτηση κρατήσεων στο Cal.com απέτυχε."

        raw = body.get("data")
        rows: list[Any]
        if isinstance(raw, list):
            rows = raw
        else:
            rows = []

        bookings_in = [b for b in rows if isinstance(b, dict)]
        filtered = filter_bookings_for_whatsapp_phone(settings, phone, bookings_in)
        return filtered, None
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com GET bookings")
        return [], f"Σφάλμα δικτύου κατά την αναζήτηση κρατήσεων: {e}"


async def cancel_booking(
    settings: Settings,
    booking_uid: str,
    *,
    cancellation_reason: str | None = None,
) -> tuple[bool, str | None]:
    """
    Ακύρωση κράτησης: POST /v2/bookings/{bookingUid}/cancel (Cal.com v2).
    Επιστρέφει (επιτυχία, μήνυμα_σφάλματος_ελληνικά).
    """
    uid = str(booking_uid).strip()
    if not uid:
        return False, "Άκυρο αναγνωριστικό κράτησης."

    url = f"{CALCOM_BASE}/v2/bookings/{uid}/cancel"
    reason = cancellation_reason or "Αίτημα πελάτη μέσω WhatsApp"
    payload = {"cancellationReason": reason}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                url,
                headers=_headers_bookings(settings),
                json=payload,
            )
        if r.status_code in (200, 201, 204):
            return True, None

        body: Any = None
        try:
            body = r.json()
        except json.JSONDecodeError:
            body = {"raw": r.text}
        logger.warning("Cal.com cancel booking HTTP %s: %s", r.status_code, r.text[:400])
        msg = _format_cal_error(r.status_code, body)
        return False, msg
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com cancel booking")
        return False, f"Σφάλμα δικτύου κατά την ακύρωση: {e}"


async def reschedule_booking(
    settings: Settings,
    *,
    booking_uid: str,
    start_utc: datetime,
    rescheduling_reason: str = "Αίτημα πελάτη μέσω WhatsApp",
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Μετακίνηση κράτησης: POST /v2/bookings/{bookingUid}/reschedule (Cal.com v2).
    Η παλιά κράτηση αντικαθίσταται από τη νέα χρονοθυρίδα.
    """
    uid = str(booking_uid).strip()
    if not uid:
        return None, "Άκυρο αναγνωριστικό κράτησης."

    url = f"{CALCOM_BASE}/v2/bookings/{uid}/reschedule"
    payload: dict[str, Any] = {
        "start": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "reschedulingReason": rescheduling_reason,
    }

    logger.info("Reschedule payload: %s", payload)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                url,
                headers=_headers_bookings(settings),
                json=payload,
            )
        body: Any = None
        try:
            body = r.json()
        except json.JSONDecodeError:
            body = {"raw": r.text}

        if r.status_code in (200, 201):
            return body, None

        response_data = body if isinstance(body, dict) else {"raw": body}
        logger.error("Cal.com reschedule error: %s", response_data)
        msg = _format_cal_error(r.status_code, body)
        return None, msg
    except httpx.HTTPError as e:
        logger.exception("HTTP error Cal.com reschedule")
        return None, f"Σφάλμα δικτύου κατά την αλλαγή ραντεβού: {e}"


def _format_cal_error(status: int, body: Any) -> str:
    detail = ""
    if isinstance(body, dict):
        err_obj = body.get("error")
        if isinstance(err_obj, dict):
            nested = err_obj.get("details")
            nested_msg = nested.get("message") if isinstance(nested, dict) else None
            detail = str(err_obj.get("message") or nested_msg or err_obj)[:400]
        else:
            detail = str(body.get("message") or body.get("error") or body)[:400]
    else:
        detail = str(body)[:400]
    if status == 409:
        return (
            "Η ώρα δεν είναι πλέον διαθέσιμη. Προτείνετε άλλες ώρες με get_available_slots."
        )
    return f"Η κράτηση απέτυχε ({status}). {detail}"
