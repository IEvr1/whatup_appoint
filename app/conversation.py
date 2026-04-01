"""Κατάσταση συνομιλίας ανά αριθμό τηλεφώνου + λογική GPT-4o με function calling."""

from __future__ import annotations

import json
import logging
import re
import time as time_module
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from dateutil import parser as dateparser
from openai import AsyncOpenAI

from app import calcom, reminder_sms
from app.config import Settings, get_settings
from app.prompts import build_system_prompt, format_catalog_block
from app.sheets import get_sheet_context
from app.whatsapp_cloud import (
    build_interactive_list,
    build_interactive_reply_buttons,
    decode_slot_row_id,
    encode_slot_row_id,
    wa_trim,
)

logger = logging.getLogger(__name__)

# --- Meta WhatsApp interactive tokens (reply id) ---------------------------
WA_PREFIX_SVC = "wa_svc_"
WA_PREFIX_STF = "wa_stf_"
WA_CONFIRM_YES = "wa_cfm_y"
WA_CONFIRM_NO = "wa_cfm_n"
WA_FLOW_CANCEL = "wa_flow_cancel"
WA_FLOW_RESCHEDULE = "wa_flow_reschedule"

WA_LIST_SECTION_LABELS: dict[str, str] = {
    "morning": "🌅 Πρωί",
    "afternoon": "☀️ Απόγευμα",
    "evening": "🌆 Βράδυ",
}

_DEFAULT_STAFF_JSON = (
    '[{"key":"maria","label":"Μαρία"},'
    '{"key":"elena","label":"Έλενα"},'
    '{"key":"niki","label":"Νίκη"},'
    '{"key":"any","label":"🔀 Οποιονδήποτε"}]'
)


@dataclass
class StaffOption:
    key: str
    label: str
    specialty: str | None = None


@dataclass
class TurnResult:
    """Αποτέλεσμα γύρου: κείμενο προς τον χρήστη + προαιρετικό WhatsApp interactive."""

    text: str
    interactive: dict[str, Any] | None = None


def _staff_any_from_env(settings: Settings) -> StaffOption | None:
    raw = settings.whatsapp_staff_options_json or _DEFAULT_STAFF_JSON
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return None
        for item in data:
            if isinstance(item, dict) and str(item.get("key", "")).strip() == "any" and item.get("label"):
                return StaffOption(key="any", label=str(item["label"]).strip(), specialty=None)
    except (json.JSONDecodeError, TypeError):
        pass
    return StaffOption(key="any", label="🔀 Οποιονδήποτε", specialty=None)


def parse_staff_options(settings: Settings) -> list[StaffOption]:
    from app import sheets

    sheet_staff = sheets.get_staff(settings)
    if sheet_staff:
        out: list[StaffOption] = []
        for key, label, spec in sheet_staff:
            out.append(
                StaffOption(
                    key=key,
                    label=label,
                    specialty=(spec.strip() or None) if spec else None,
                )
            )
        if not any(s.key == "any" for s in out):
            any_opt = _staff_any_from_env(settings)
            if any_opt:
                out.append(any_opt)
        return out[:20]

    raw = settings.whatsapp_staff_options_json or _DEFAULT_STAFF_JSON
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        out2: list[StaffOption] = []
        for item in data:
            if isinstance(item, dict) and item.get("key") and item.get("label"):
                out2.append(
                    StaffOption(
                        key=str(item["key"]).strip(),
                        label=str(item["label"]).strip(),
                        specialty=None,
                    )
                )
        return out2[:20]
    except (json.JSONDecodeError, TypeError):
        return []


def staff_label_for_key(settings: Settings, key: str) -> str:
    for s in parse_staff_options(settings):
        if s.key == key:
            return s.label
    return key


def _booking_fields_extra_for_staff(settings: Settings, staff_key: str | None) -> dict[str, str] | None:
    slug = settings.calcom_staff_field_slug
    if not slug or not staff_key:
        return None
    label = staff_label_for_key(settings, staff_key)
    return {slug: label}

CATALOG_CACHE_TTL_SEC = 300.0


@dataclass(frozen=True)
class EventTypeEntry:
    """Μεταδεδομένα από Cal.com API — όχι σταθερές στο app."""

    id: int
    title: str
    length_minutes: int


_catalog_cache: tuple[float, list[EventTypeEntry]] | None = None


def _catalog_index(entries: list[EventTypeEntry]) -> dict[int, EventTypeEntry]:
    return {e.id: e for e in entries}


def service_booking_title_label(settings: Settings, entry: EventTypeEntry) -> str:
    """
    Τίτλος υπηρεσίας για κράτηση Cal.com: ίδια ονοματολογία με τα κουμπιά WhatsApp
    (σειρά WHATSAPP_SERVICE_BUTTON_LABELS_JSON / defaults ανά CALCOM_EVENT_TYPE_ID_1..3).
    Αν το event_type_id δεν ταιριάζει στη λίστα .env, χρησιμοποιείται ο τίτλος από το Cal.com API.
    """
    ids = settings.list_event_type_ids()
    labels = settings.whatsapp_service_button_labels()
    for i, eid in enumerate(ids):
        if int(eid) == int(entry.id) and i < len(labels):
            return labels[i].strip()
    return (entry.title or "").strip() or str(entry.id)


def meeting_title_for_cal_booking(
    settings: Settings,
    *,
    staff_key: str | None,
    svc_label: str,
    phone_display: str,
) -> str:
    """
    Τίτλος για Cal.com bookingFieldsResponses: «Προσωπικό - Υπηρεσία - τηλέφωνο».
    Αν δεν έχει επιλεγεί προσωπικό (slug), χρησιμοποιείται μόνο «Υπηρεσία - τηλέφωνο».
    """
    svc = (svc_label or "").strip()
    phone = (phone_display or "").strip()
    sk = (staff_key or "").strip()
    if sk:
        st = staff_label_for_key(settings, sk)
        return f"{st} - {svc} - {phone}"
    return f"{svc} - {phone}"


def format_booking_success_message_el(
    settings: Settings,
    *,
    svc_label: str,
    staff_key: str | None,
    start_local: datetime,
) -> str:
    """
    Μήνυμα επιτυχίας κράτησης για τον πελάτη (WhatsApp: bold με *).
    Χρησιμοποιεί BUSINESS_NAME_EL και BUSINESS_WHATSAPP_PHONE_DISPLAY όταν είναι ορισμένα.
    """
    sk = (staff_key or "").strip()
    staff_name = staff_label_for_key(settings, sk) if sk else "—"
    biz = (settings.effective_business_name_el() or "").strip() or "—"
    phone = (settings.effective_business_whatsapp_phone_display() or "").strip() or "—"
    date_str = start_local.strftime("%d/%m/%Y")
    time_str = start_local.strftime("%H:%M")
    return (
        "✅ *Κράτηση Επιβεβαιώθηκε!*\n"
        f"📋 Υπηρεσία: {svc_label}\n"
        f"👤 {staff_name}\n"
        f"📅 {date_str}\n"
        f"🕘 {time_str}\n"
        f"📍 {biz}\n"
        f"📞 {phone}\n"
        "Αν χρειάζεστε περαιτέρω βοήθεια μη διστάσετε να επικοινωνήσετε μαζί μας. Ευχαριστούμε! 😊"
    )


def build_tools(entries: list[EventTypeEntry], *, channel: str = "plain") -> list[dict[str, Any]]:
    """Εργαλεία OpenAI με enum event_type_id από τον κατάλογο Cal.com."""
    ids = [e.id for e in entries]
    enum_hint = "; ".join(f"{e.id}={e.title}" for e in entries)
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "get_available_slots",
                "description": (
                    "Φέρνει διαθέσιμες ώρες από Cal.com για συγκεκριμένη ημέρα και υπηρεσία (event_type_id). "
                    "Η ημερομηνία κατά προτίμηση YYYY-MM-DD. Τίτλος και διάρκεια ορίζονται στο Cal.com."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "date": {
                            "type": "string",
                            "description": (
                                "Υποχρεωτικά **YYYY-MM-DD** (π.χ. 2026-03-22). "
                                "Μετέτρεψε «σήμερα», «αύριο», «την Παρασκευή», «σε 3 μέρες» κ.λπ. σε ISO — "
                                "μην περνάς ελληνικές λέξεις."
                            ),
                        },
                        "event_type_id": {
                            "type": "integer",
                            "enum": ids,
                            "description": f"Από Cal.com (κατάλογος στο system prompt): {enum_hint}",
                        },
                        "time_period": {
                            "type": "string",
                            "enum": ["morning", "afternoon", "evening"],
                            "description": (
                                "Προαιρετικό. Αν ο πελάτης ζητά **πρωί/απόγευμα/βράδυ**: morning=09:00–12:00, afternoon=12:00–17:00, "
                                "evening=17:00–20:00 (τοπική ώρα). Εμφανίζονται **όλες** οι θέσεις της περιόδου από το Cal.com (χωρίς περικοπή). "
                                "Χωρίς time_period: μίξη **3 πρωί + 2 απόγευμα** (έως 8). Ίδιο event_type_id."
                            ),
                        },
                    },
                    "required": ["date", "event_type_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name":                 "create_booking",
                "description": (
                    "Δημιουργεί κράτηση στο Cal.com αφού ο πελάτης έχει επιβεβαιώσει την ώρα. "
                    "Ώρα HH:MM (24ωρη). Το σύστημα ελέγχει ξανά τη διαθεσιμότητα στο Cal.com πριν την κράτηση. "
                    "Το τηλέφωνο παίρνεται αυτόματα από το WhatsApp — μην το ζητάς από τον πελάτη."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "date": {
                            "type": "string",
                            "description": "Ημερομηνία **YYYY-MM-DD** (μετά μετατροπή σχετικών φράσεων σε ISO).",
                        },
                        "time": {"type": "string", "description": "Ώρα HH:MM τοπική (ζώνη κομμωτηρίου)"},
                        "event_type_id": {
                            "type": "integer",
                            "enum": ids,
                            "description": f"Ίδιο event_type_id με το get_available_slots: {enum_hint}",
                        },
                        "customer_name": {
                            "type": "string",
                            "description": "Μόνο το **μικρό όνομα** του πελάτη (όχι επώνυμο).",
                        },
                    },
                    "required": [
                        "date",
                        "time",
                        "event_type_id",
                        "customer_name",
                    ],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "cancel_booking",
                "description": (
                    "Ακυρώνει κράτηση στο Cal.com (POST /v2/bookings/{uid}/cancel). "
                    "Χρησιμοποιεί την τελευταία κράτηση αυτής της συνομιλίας εκτός αν δοθεί booking_uid. "
                    "Αν λείπει και αποθηκευμένο id, αναζητά ενεργά ραντεβού στο Cal.com με το email του πελάτη (WhatsApp) "
                    "και μπορεί να επιστρέψει λίστα (lookup_only) για επιλογή πριν την ακύρωση."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "booking_uid": {
                            "type": "string",
                            "description": "Προαιρετικό. Αν λείπει, χρησιμοποιείται η τελευταία επιτυχής κράτηση από αυτό το νήμα.",
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_reschedule_context",
                "description": (
                    "Χρησιμοποίησέ το όταν ο πελάτης θέλει **αλλαγή ραντεβού** (μετακίνηση). "
                    "Επιστρέφει αποθηκευμένη κράτηση ή αναζητά ενεργά ραντεβού στο Cal.com με το email του WhatsApp. "
                    "Αν υπάρχουν πολλά, επιστρέφει λίστα με booking_uid ανά γραμμή· αν κανένα, μήνυμα λάθους."
                ),
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "reschedule_booking",
                "description": (
                    "Μετακινεί υπάρχουσα κράτηση στο Cal.com (POST .../reschedule). "
                    "Μετά την επιβεβαίωση του πελάτη και αφού έχει επιλέξει νέα ημερομηνία/ώρα (έλεγχος διαθεσιμότητας όπως στο create_booking). "
                    "Χρησιμοποιεί το αποθηκευμένο bookingUid εκτός αν δοθεί booking_uid. "
                    "Αν λείπει αποθηκευμένο id, αναζητά στο Cal.com· αν πολλά ραντεβού, επιστρέφει λίστα (lookup_only)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "date": {
                            "type": "string",
                            "description": "Νέα ημερομηνία YYYY-MM-DD.",
                        },
                        "time": {"type": "string", "description": "Νέα ώρα HH:MM τοπική."},
                        "event_type_id": {
                            "type": "integer",
                            "enum": ids,
                            "description": "Πρέπει να ταιριάζει με την υπηρεσία της υπάρχουσας κράτησης.",
                        },
                        "booking_uid": {
                            "type": "string",
                            "description": "Προαιρετικό. Αν λείπει, χρησιμοποιείται η τελευταία κράτηση.",
                        },
                    },
                    "required": ["date", "time", "event_type_id"],
                },
            },
        },
    ]
    if channel == "meta_whatsapp":
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "whatsapp_show_booking_confirm_buttons",
                    "description": (
                        "Μόνο για Meta WhatsApp: εμφανίζει κουμπιά επιβεβαίωσης κράτησης. "
                        "Κάλεσέ το αφού έχεις μικρό όνομα και επιλεγμένη ημερομηνία/ώρα. "
                        "Μην καλέσεις create_booking πριν ο πελάτης πατήσει «Ναι» — "
                        "μετά το σύστημα θα στείλει οδηγία για create_booking."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "date": {"type": "string", "description": "Ημερομηνία YYYY-MM-DD."},
                            "time": {"type": "string", "description": "Ώρα HH:MM τοπική."},
                            "event_type_id": {
                                "type": "integer",
                                "enum": ids,
                                "description": f"Ίδιο με get_available_slots: {enum_hint}",
                            },
                            "customer_name": {
                                "type": "string",
                                "description": "Μικρό όνομα πελάτη (μόνο το πρώτο όνομα).",
                            },
                        },
                        "required": ["date", "time", "event_type_id", "customer_name"],
                    },
                },
            },
        )
    return tools


@dataclass
class ConversationState:
    """Ιστορικό μηνυμάτων για OpenAI (συμπεριλαμβανομένου system)."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    # Τελευταία κράτηση Cal.com (uid + μεταδεδομένα για επιβεβαίωση / reschedule)
    last_booking_uid: str | None = None
    last_booking_event_type_id: int | None = None
    last_booking_title: str | None = None
    last_booking_date_iso: str | None = None
    last_booking_time_hhmm: str | None = None
    # Meta WhatsApp UI (μόνο όταν channel=meta_whatsapp)
    selected_event_type_id: int | None = None
    selected_staff_key: str | None = None
    wa_service_buttons_sent: bool = False
    wa_staff_offer_sent: bool = False
    wa_emit_slot_list: bool = False
    wa_slot_list_bundle: dict[str, Any] | None = None
    wa_emit_confirm_buttons: bool = False
    wa_confirm_payload: dict[str, Any] | None = None
    wa_emit_cr_buttons: bool = False
    wa_had_slot_offer: bool = False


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


def _clear_last_booking_snapshot(state: ConversationState) -> None:
    state.last_booking_uid = None
    state.last_booking_event_type_id = None
    state.last_booking_title = None
    state.last_booking_date_iso = None
    state.last_booking_time_hhmm = None


def _event_type_id_from_booking(booking: dict[str, Any]) -> int | None:
    et = booking.get("eventType")
    if isinstance(et, dict) and et.get("id") is not None:
        try:
            return int(et["id"])
        except (TypeError, ValueError):
            pass
    raw = booking.get("eventTypeId")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return None


def _apply_booking_snapshot_to_state(
    state: ConversationState,
    booking: dict[str, Any],
    *,
    settings: Settings,
) -> None:
    uid = str(booking.get("uid") or "").strip()
    if not uid:
        return
    tz = ZoneInfo(settings.timezone)
    state.last_booking_uid = uid
    eid = _event_type_id_from_booking(booking)
    if eid is not None:
        state.last_booking_event_type_id = eid
    state.last_booking_title = str(booking.get("title") or "").strip() or None
    start_s = booking.get("start")
    if isinstance(start_s, str) and start_s.strip():
        try:
            iso_clean = start_s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            loc = dt.astimezone(tz)
            state.last_booking_date_iso = loc.date().isoformat()
            state.last_booking_time_hhmm = loc.strftime("%H:%M")
        except (ValueError, TypeError):
            pass


def _format_booking_list_line_el(booking: dict[str, Any], tz: ZoneInfo) -> str:
    title = str(booking.get("title") or "Ραντεβού").strip()
    start_s = booking.get("start")
    if not isinstance(start_s, str) or not start_s.strip():
        return f"- {title}"
    try:
        iso_clean = start_s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        loc = dt.astimezone(tz)
    except (ValueError, TypeError):
        return f"- {title}"
    wd = _BOOKING_WEEKDAY_EL[loc.weekday()]
    month = _MONTHS_GENITIVE_EL[loc.month]
    return f"- {wd} {loc.day} {month} {loc.year}, {loc.strftime('%H:%M')} — {title}"


def _build_bookings_list_payload(
    bookings: list[dict[str, Any]],
    settings: Settings,
) -> dict[str, Any]:
    tz = ZoneInfo(settings.timezone)
    items: list[dict[str, Any]] = []
    for b in bookings:
        uid = str(b.get("uid") or "").strip()
        if not uid:
            continue
        line = _format_booking_list_line_el(b, tz)
        item: dict[str, Any] = {"booking_uid": uid, "line_el": line}
        eid = _event_type_id_from_booking(b)
        if eid is not None:
            item["event_type_id"] = eid
        items.append(item)
    return {
        "intro_el": "Βρήκα τα παρακάτω ραντεβού σας:",
        "bookings": items,
    }


def format_reschedule_confirm_question_el(state: ConversationState) -> str:
    """Φράση επιβεβαίωσης: ποια κράτηση αλλάζει (μία αποθηκευμένη ανά συνομιλία)."""
    if not state.last_booking_date_iso or not state.last_booking_time_hhmm:
        return ""
    try:
        d = date.fromisoformat(state.last_booking_date_iso)
    except ValueError:
        return ""
    wd = _BOOKING_WEEKDAY_EL[d.weekday()]
    return (
        f"Θέλετε να αλλάξετε το ραντεβού σας της {wd} "
        f"{d.strftime('%d/%m/%Y')} στις {state.last_booking_time_hhmm};"
    )


# Κατάσταση στη μνήμη — χάνεται σε επανεκκίνηση διεργασίας
_conversations: dict[str, ConversationState] = {}


def get_state(phone_key: str) -> ConversationState:
    if phone_key not in _conversations:
        tz = get_settings().timezone
        _conversations[phone_key] = ConversationState(
            messages=[{"role": "system", "content": build_system_prompt(tz)}],
        )
    return _conversations[phone_key]


def refresh_system_prompt(
    state: ConversationState,
    timezone: str,
    catalog: list[EventTypeEntry],
    settings: Settings | None = None,
) -> None:
    """Ενημέρωση system message: ημερομηνία/ώρα + Google Sheets + κατάλογος Cal.com."""
    if state.messages and state.messages[0].get("role") == "system":
        cfg = settings or get_settings()
        tuples = [(e.id, e.title, e.length_minutes) for e in catalog]
        block = format_catalog_block(tuples)
        sheet_ctx = get_sheet_context(cfg)
        state.messages[0]["content"] = build_system_prompt(
            timezone,
            catalog_block=block,
            sheet=sheet_ctx,
        )


async def load_event_catalog_cached(settings: Settings) -> list[EventTypeEntry]:
    """Μεταδεδομένα event types από Cal.com (με cache λίγων λεπτών)."""
    global _catalog_cache
    now = time_module.monotonic()
    if _catalog_cache is not None and (now - _catalog_cache[0]) < CATALOG_CACHE_TTL_SEC:
        return _catalog_cache[1]
    raw = await calcom.fetch_event_types_catalog(settings)
    entries = [EventTypeEntry(id=int(r["id"]), title=r["title"], length_minutes=int(r["length_minutes"])) for r in raw]
    _catalog_cache = (now, entries)
    return entries


def _fold_greek(s: str) -> str:
    """Κανονικοποίηση για σύγκριση (τόνοι/τόνος ελληνικών)."""
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).lower().strip()


def _salon_now() -> datetime:
    """Τρέχουσα ημερομηνία/ώρα στη ζώνη του κομμωτηρίου (TIMEZONE)."""
    return datetime.now(ZoneInfo(get_settings().timezone))


def _monday_next_week(today: date) -> date:
    """Δευτέρα της «επόμενης εβδομάδας» μετά την τρέχουσα εβδομάδα."""
    if today.weekday() == 0:
        return today + timedelta(days=7)
    return today + timedelta(days=(7 - today.weekday()))


def _next_weekday_occurrence(today: date, target_weekday: int) -> date:
    """Επόμενη εμφάνιση ημέρας εβδομάδας (0=Δευτέρα) — αν είναι σήμερα, σήμερα."""
    diff = (target_weekday - today.weekday()) % 7
    return today + timedelta(days=diff)


# Ονόματα ημέρας (χωρίς τόνους, μετά _fold_greek) → weekday()
_WEEKDAY_NAME_TO_INT: dict[str, int] = {
    "δευτερα": 0,
    "τριτη": 1,
    "τεταρτη": 2,
    "πεμπτη": 3,
    "παρασκευη": 4,
    "σαββατο": 5,
    "κυριακη": 6,
}


def _roll_date_to_upcoming(d: date, today: date) -> date:
    """
    Αν η ημερομηνία είναι στο παρελθόν (π.χ. λάθος έτος από dateparser),
    μεταφέρει στην επόμενη επανάληψη μήνα/ημέρας (τρέχον ή επόμενο έτος).
    """
    if d >= today:
        return d
    for year in range(today.year, today.year + 4):
        try:
            cand = date(year, d.month, d.day)
            if cand >= today:
                return cand
        except ValueError:
            continue
    return d


def parse_date_flexible(raw: str) -> date | None:
    raw = raw.strip()
    if not raw:
        return None

    now = _salon_now()
    today = now.date()
    folded = _fold_greek(raw)
    collapsed = "".join(folded.split())

    if folded in ("σημερα", "today"):
        return today
    if folded in ("αυριο", "tomorrow"):
        return today + timedelta(days=1)
    if folded in ("μεθαυριο", "day after tomorrow"):
        return today + timedelta(days=2)
    if ("επομενη" in folded and "εβδομαδα" in folded) or collapsed in ("nextweek",):
        return _monday_next_week(today)

    m_days = re.search(r"σε\s*(\d{1,3})\s*μερ", folded)
    if m_days:
        n = int(m_days.group(1))
        if 0 <= n <= 366:
            return today + timedelta(days=n)

    for name in sorted(_WEEKDAY_NAME_TO_INT.keys(), key=len, reverse=True):
        if re.search(rf"(^|\s){re.escape(name)}(\s|$)", folded):
            return _next_weekday_occurrence(today, _WEEKDAY_NAME_TO_INT[name])

    try:
        d_iso = date.fromisoformat(raw[:10])
        return _roll_date_to_upcoming(d_iso, today)
    except ValueError:
        pass

    try:
        dt = dateparser.parse(raw, dayfirst=True, default=now)
        d = dt.date()
    except (ValueError, TypeError, OverflowError):
        return None

    return _roll_date_to_upcoming(d, today)


def parse_time_flexible(raw: str) -> time | None:
    raw = raw.strip().replace(".", ":")
    try:
        parts = raw.split(":")
        if len(parts) >= 2:
            h = int(parts[0])
            m = int(parts[1])
            return time(h % 24, min(m, 59))
    except (ValueError, IndexError):
        pass
    try:
        dt = dateparser.parse(raw)
        return dt.time()
    except (ValueError, TypeError):
        return None


# Φίλτρο τοπικής ώρας (ζώνη κομμωτηρίου): [start, end) — end αποκλειστικό (πρωί μέχρι πριν τις 12:00, όχι 11:00)
_TIME_PERIOD_BOUNDS: dict[str, tuple[time, time]] = {
    "morning": (time(9, 0), time(12, 0)),  # 09:00 ≤ ώρα έναρξης < 12:00
    "afternoon": (time(12, 0), time(17, 0)),  # 12:00 ≤ … < 17:00
    "evening": (time(17, 0), time(20, 0)),  # 17:00 ≤ … < 20:00
}

_TIME_PERIOD_LABELS_EL: dict[str, str] = {
    "morning": "πρωί (09:00–12:00)",
    "afternoon": "απόγευμα (12:00–17:00)",
    "evening": "βράδυ (17:00–20:00)",
}

# Μέγιστο πλήθος θέσεων όταν **δεν** ζητείται περίοδος (μικτή λίστα πρωί/απόγευμα).
# Με time_period (πρωί/απόγευμα/βράδυ) επιστρέφονται όλες οι θέσεις της περιόδου — χωρίς αυτό το όριο.
MAX_DISPLAY_SLOTS = 8
# Χωρίς προτίμηση περιόδου: 3 πρωί + 2 απόγευμα (όχι βράδυ)
MIXED_SLOTS_MORNING = 3
MIXED_SLOTS_AFTERNOON = 2

# Όταν ο χρήστης ζητά συγκεκριμένη περίοδο και δεν υπάρχει καμία θέση εκείνη την ημέρα
_EMPTY_PERIOD_MESSAGE_EL: dict[str, str] = {
    "morning": (
        "Δεν υπάρχουν διαθέσιμες ώρες το πρωί για αυτή την ημέρα. "
        "Θέλετε να δείτε άλλη ημέρα ή διαφορετική ώρα;"
    ),
    "afternoon": (
        "Δεν υπάρχουν διαθέσιμες ώρες το απόγευμα για αυτή την ημέρα. "
        "Θέλετε να δείτε άλλη ημέρα ή διαφορετική ώρα;"
    ),
    "evening": (
        "Δεν υπάρχουν διαθέσιμες ώρες το βράδυ για αυτή την ημέρα. "
        "Θέλετε να δείτε άλλη ημέρα ή διαφορετική ώρα;"
    ),
}


def normalize_time_period(raw: Any) -> str | None:
    """Επιστρέφει morning | afternoon | evening ή None."""
    if raw is None or raw == "":
        return None
    s = str(raw).strip().lower()
    aliases = {
        "morning": "morning",
        "afternoon": "afternoon",
        "evening": "evening",
        "πρωί": "morning",
        "πρωι": "morning",
        "απόγευμα": "afternoon",
        "απογευμα": "afternoon",
        "βράδυ": "evening",
        "βραδυ": "evening",
    }
    return aliases.get(s)


def _slot_local_time(iso_start: str, tz: ZoneInfo) -> time | None:
    try:
        iso_clean = iso_start.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(tz).time()
    except (ValueError, TypeError):
        return None


def filter_slots_by_time_period(
    slots_iso: list[str],
    tz: ZoneInfo,
    period: str,
) -> list[str]:
    bounds = _TIME_PERIOD_BOUNDS.get(period)
    if not bounds:
        return slots_iso
    t_start, t_end = bounds
    out: list[str] = []
    for s in slots_iso:
        lt = _slot_local_time(s, tz)
        if lt is None:
            continue
        if t_start <= lt < t_end:
            out.append(s)
    return out


def filter_slots_on_local_date(slots_iso: list[str], tz: ZoneInfo, d: date) -> list[str]:
    """Κρατά μόνο θέσεις που πέφτουν στην τοπική ημερομηνία `d`."""
    out: list[str] = []
    for s in slots_iso:
        try:
            iso_clean = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            if dt.astimezone(tz).date() == d:
                out.append(s)
        except (ValueError, TypeError):
            continue
    out.sort()
    return out


def _slot_sort_key(iso_start: str, tz: ZoneInfo) -> float:
    try:
        iso_clean = iso_start.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(tz).timestamp()
    except (ValueError, TypeError):
        return 0.0


def find_matching_slot_iso(
    slots_iso: list[str],
    tz: ZoneInfo,
    day: date,
    target_time: time,
) -> str | None:
    """
    Βρίσκει slot Cal.com που ταιριάζει με την τοπική ημερομηνία/ώρα (ακριβώς το ίδιο λεπτό).
    """
    target_minutes = target_time.hour * 60 + target_time.minute
    for iso in sorted(slots_iso, key=lambda s: _slot_sort_key(s, tz)):
        try:
            iso_clean = iso.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            loc = dt.astimezone(tz)
            if loc.date() != day:
                continue
            if loc.hour * 60 + loc.minute == target_minutes:
                return iso
        except (ValueError, TypeError):
            continue
    return None


def slot_iso_to_utc_datetime(iso: str) -> datetime:
    """Μετατροπή ISO απάντησης από Cal slots → UTC για create_booking."""
    iso_clean = iso.replace("Z", "+00:00")
    dt = datetime.fromisoformat(iso_clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(ZoneInfo("UTC"))


def build_mixed_morning_afternoon_slots(slots_for_day: list[str], tz: ZoneInfo) -> list[str]:
    """
    Χωρίς προτίμηση περιόδου: έως 3 πρωί + 2 απόγευμα, χρονολογικά (πρώτα πρωί, μετά απόγευμα).
    """
    morning = filter_slots_by_time_period(slots_for_day, tz, "morning")
    afternoon = filter_slots_by_time_period(slots_for_day, tz, "afternoon")
    morning_sorted = sorted(morning, key=lambda s: _slot_sort_key(s, tz))[:MIXED_SLOTS_MORNING]
    afternoon_sorted = sorted(afternoon, key=lambda s: _slot_sort_key(s, tz))[:MIXED_SLOTS_AFTERNOON]
    return morning_sorted + afternoon_sorted


def _format_slot_line(iso_start: str, tz: ZoneInfo) -> str:
    try:
        iso_clean = iso_start.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        local = dt.astimezone(tz)
        return local.strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return iso_start


def _apply_meta_whatsapp_inbound(user_text: str, state: ConversationState, settings: Settings) -> str:
    """Μετατρέπει reply ids από κουμπιά/λίστα WhatsApp σε οδηγίες για το μοντέλο."""
    raw = user_text.strip()
    if raw.startswith(WA_PREFIX_SVC):
        suffix = raw[len(WA_PREFIX_SVC) :].strip()
        try:
            eid = int(suffix)
        except ValueError:
            return user_text
        state.selected_event_type_id = eid
        return (
            f"[Σύστημα WhatsApp] Ο πελάτης επέλεξε υπηρεσία (event_type_id={eid}). "
            "Συνέχισε τη ροή: προσωπικό αν δεν έχει επιλεγεί, μετά ημερομηνία και διαθέσιμες ώρες."
        )
    if raw.startswith(WA_PREFIX_STF):
        key = raw[len(WA_PREFIX_STF) :].strip()
        if key:
            state.selected_staff_key = key
            label = staff_label_for_key(settings, key)
            return (
                f"[Σύστημα WhatsApp] Ο πελάτης επέλεξε προσωπικό: {label} (κλειδί={key}). "
                "Συνέχισε με ημερομηνία και get_available_slots."
            )
        return user_text
    iso_slot = decode_slot_row_id(raw)
    if iso_slot:
        tz = ZoneInfo(settings.timezone)
        try:
            iso_clean = iso_slot.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            loc = dt.astimezone(tz)
        except (ValueError, TypeError):
            return user_text
        eid = state.selected_event_type_id
        eid_part = str(eid) if eid is not None else "το ίδιο event_type_id που χρησιμοποίησες τελευταία"
        return (
            f"[Σύστημα WhatsApp] Ο πελάτης επέλεξε ώρα από τη λίστα: "
            f"date={loc.date().isoformat()}, time={loc.strftime('%H:%M')}, event_type_id={eid_part}. "
            "Ζήτα μικρό όνομα αν λείπει· μετά whatsapp_show_booking_confirm_buttons ή create_booking."
        )
    if raw == WA_CONFIRM_YES and state.wa_confirm_payload:
        p = state.wa_confirm_payload
        state.wa_confirm_payload = None
        return (
            "[Σύστημα WhatsApp] Ο πελάτης πάτησε επιβεβαίωση (Ναι). "
            f"Κάλεσε create_booking με date={p.get('date')}, time={p.get('time')}, "
            f"event_type_id={p.get('event_type_id')}, customer_name={p.get('customer_name')}."
        )
    if raw == WA_CONFIRM_NO:
        state.wa_confirm_payload = None
        return (
            "[Σύστημα WhatsApp] Ο πελάτης θέλει άλλη ώρα. "
            "Ξανακάλεσε get_available_slots για την ίδια ή νέα ημέρα (ίδιο event_type_id)."
        )
    if raw == WA_FLOW_CANCEL:
        return (
            "[Σύστημα WhatsApp] Ο πελάτης επέλεξε «Ακύρωση». "
            "Κάλεσε cancel_booking (με booking_uid αν χρειάζεται)."
        )
    if raw == WA_FLOW_RESCHEDULE:
        return (
            "[Σύστημα WhatsApp] Ο πελάτης επέλεξε «Αλλαγή ώρας». "
            "Κάλεσε get_reschedule_context και συνέχισε τη ροή reschedule."
        )
    return user_text


def build_wa_service_buttons_interactive(
    settings: Settings,
    catalog: list[EventTypeEntry],
    body_text: str,
) -> dict[str, Any] | None:
    ids = settings.list_event_type_ids()
    labels = settings.whatsapp_service_button_labels()
    by_id = _catalog_index(catalog)
    buttons: list[tuple[str, str]] = []
    for i, eid in enumerate(ids[:3]):
        if eid not in by_id:
            continue
        title = labels[i] if i < len(labels) else str(eid)
        buttons.append((f"{WA_PREFIX_SVC}{eid}", title))
    if not buttons:
        return None
    return build_interactive_reply_buttons(body_text=body_text, buttons=buttons)


def build_wa_staff_list_interactive(settings: Settings, body_text: str) -> dict[str, Any] | None:
    opts = parse_staff_options(settings)
    if not opts:
        return None
    rows: list[dict[str, Any]] = []
    for o in opts[:10]:
        row: dict[str, Any] = {
            "id": f"{WA_PREFIX_STF}{o.key}",
            "title": wa_trim(o.label, 24),
        }
        rows.append(row)
    sections = [{"title": wa_trim("👤 Προσωπικό", 24), "rows": rows}]
    return build_interactive_list(
        body_text=body_text,
        open_list_button_label="Προσωπικό",
        sections=sections,
    )


def build_wa_slot_list_interactive(settings: Settings, bundle: dict[str, Any]) -> dict[str, Any] | None:
    slots = bundle.get("slots_iso")
    if not isinstance(slots, list) or not slots:
        return None
    tz = ZoneInfo(settings.timezone)
    sections_out: list[dict[str, Any]] = []
    row_count = 0
    max_rows = 10
    for period in ("morning", "afternoon", "evening"):
        sub = filter_slots_by_time_period(list(slots), tz, period)
        sub_sorted = sorted(sub, key=lambda s: _slot_sort_key(s, tz))
        rows: list[dict[str, Any]] = []
        for iso in sub_sorted:
            if row_count >= max_rows:
                break
            try:
                iso_clean = iso.replace("Z", "+00:00")
                dt = datetime.fromisoformat(iso_clean)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=ZoneInfo("UTC"))
                local = dt.astimezone(tz)
            except (ValueError, TypeError):
                continue
            rows.append(
                {
                    "id": encode_slot_row_id(iso),
                    "title": wa_trim(local.strftime("%H:%M"), 24),
                    "description": wa_trim(local.strftime("%d/%m/%Y"), 72),
                }
            )
            row_count += 1
        if rows:
            sections_out.append(
                {
                    "title": wa_trim(WA_LIST_SECTION_LABELS.get(period, period), 24),
                    "rows": rows,
                }
            )
    if not sections_out:
        return None
    extra = ""
    if len(slots) > max_rows:
        extra = f" Εμφανίζονται οι πρώτες {max_rows} θέσεις — για περισσότερες γράψτε «πρωί»/«απόγευμα»/«βράδυ»."
    return build_interactive_list(
        body_text=wa_trim("Διάλεξε ώρα." + extra, 1024),
        open_list_button_label="Ώρες",
        sections=sections_out,
    )


def compose_meta_whatsapp_interactive(
    state: ConversationState,
    settings: Settings,
    catalog: list[EventTypeEntry],
    assistant_body: str,
) -> dict[str, Any] | None:
    """Ένα interactive ανά μήνυμα — προτεραιότητα: ώρες → επιβεβαίωση → ακύρωση/μετακίνηση → προσωπικό → υπηρεσίες."""
    body = assistant_body.strip() or "—"

    if state.wa_emit_slot_list and state.wa_slot_list_bundle:
        inter = build_wa_slot_list_interactive(settings, state.wa_slot_list_bundle)
        if inter:
            state.wa_emit_slot_list = False
            state.wa_had_slot_offer = True
            inter["body"] = {"text": wa_trim(f"{body}\n\n{inter['body']['text']}", 1024)}
            return inter

    if state.wa_emit_confirm_buttons:
        inter = build_interactive_reply_buttons(
            body_text=body,
            buttons=[
                (WA_CONFIRM_YES, "Ναι, κλείσε"),
                (WA_CONFIRM_NO, "Άλλη ώρα"),
            ],
        )
        state.wa_emit_confirm_buttons = False
        return inter

    if state.wa_emit_cr_buttons:
        inter = build_interactive_reply_buttons(
            body_text=body,
            buttons=[
                (WA_FLOW_CANCEL, "Ακύρωση"),
                (WA_FLOW_RESCHEDULE, "Αλλαγή ώρας"),
            ],
        )
        state.wa_emit_cr_buttons = False
        return inter

    if (
        state.selected_event_type_id
        and not state.selected_staff_key
        and not state.wa_staff_offer_sent
        and not state.wa_had_slot_offer
    ):
        inter = build_wa_staff_list_interactive(settings, body)
        if inter:
            state.wa_staff_offer_sent = True
            inter["body"] = {"text": wa_trim(f"{body}\n\nΔιάλεξε μέλος του προσωπικού από τη λίστα.", 1024)}
            return inter

    if not state.selected_event_type_id and not state.wa_service_buttons_sent:
        inter = build_wa_service_buttons_interactive(settings, catalog, body)
        if inter:
            state.wa_service_buttons_sent = True
            inter["body"] = {"text": wa_trim(f"{body}\n\nΔιάλεξε υπηρεσία (κουμπί).", 1024)}
            return inter

    return None


async def handle_whatsapp_show_booking_confirm_buttons(
    settings: Settings,
    args: dict[str, Any],
    catalog: list[EventTypeEntry],
    state: ConversationState,
) -> str:
    by_id = _catalog_index(catalog)
    try:
        event_type_id = int(args.get("event_type_id"))
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error_el": "Άκυρο event_type_id."}, ensure_ascii=False)
    if event_type_id not in by_id:
        return json.dumps({"ok": False, "error_el": "Άγνωστο event_type_id."}, ensure_ascii=False)
    day = parse_date_flexible(str(args.get("date", "")))
    t = parse_time_flexible(str(args.get("time", "")))
    if not day or not t:
        return json.dumps({"ok": False, "error_el": "Άκυρη ημερομηνία ή ώρα."}, ensure_ascii=False)
    raw_name = str(args.get("customer_name", "")).strip()
    parts = raw_name.split()
    name = parts[0] if parts else ""
    if not name:
        return json.dumps({"ok": False, "error_el": "Λείπει το μικρό όνομα."}, ensure_ascii=False)
    state.wa_confirm_payload = {
        "date": day.isoformat(),
        "time": t.strftime("%H:%M"),
        "event_type_id": event_type_id,
        "customer_name": name,
    }
    state.wa_emit_confirm_buttons = True
    return json.dumps(
        {
            "ok": True,
            "hint_el": (
                "Θα εμφανιστούν κουμπιά επιβεβαίωσης στο WhatsApp. "
                "Μην καλέσεις create_booking πριν ο πελάτης πατήσει «Ναι» — "
                "μετά το σύστημα θα στείλει οδηγία για create_booking."
            ),
        },
        ensure_ascii=False,
    )


async def handle_get_available_slots(
    settings: Settings,
    args: dict[str, Any],
    catalog: list[EventTypeEntry],
    *,
    state: ConversationState | None = None,
    for_meta_whatsapp: bool = False,
) -> str:
    d_raw = args.get("date", "")
    by_id = _catalog_index(catalog)

    try:
        event_type_id = int(args.get("event_type_id"))
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error_el": "Άκυρο event_type_id."}, ensure_ascii=False)

    entry = by_id.get(event_type_id)
    if not entry:
        return json.dumps(
            {
                "ok": False,
                "error_el": "Το event_type_id δεν ανήκει στον κατάλογο Cal.com. Φόρτωσε ξανά ή διάλεξε από τον κατάλογο.",
            },
            ensure_ascii=False,
        )

    day = parse_date_flexible(str(d_raw))
    if not day:
        return json.dumps(
            {
                "ok": False,
                "error_el": "Δεν κατάλαβα την ημερομηνία. Δώστε ημερομηνία σε μορφή YYYY-MM-DD.",
            },
            ensure_ascii=False,
        )

    duration = entry.length_minutes
    tz_name = settings.timezone
    period_key = normalize_time_period(args.get("time_period"))

    # Πλήρης ημέρα από Cal.com χωρίς περικοπή (αφιερώνει όλα τα slots, π.χ. 12:00 πρωί)
    tz = ZoneInfo(tz_name)
    slots_raw, err = await calcom.fetch_available_slots(
        settings,
        event_type_id=entry.id,
        day=day,
        time_zone=tz_name,
        duration_minutes=duration,
    )
    searched_days = [day]

    if err and not slots_raw:
        return json.dumps({"ok": False, "error_el": err}, ensure_ascii=False)

    slots_for_day = filter_slots_on_local_date(slots_raw, tz, day)
    no_slots_message_el: str | None = None

    if period_key:
        in_period = filter_slots_by_time_period(slots_for_day, tz, period_key)
        in_period_sorted = sorted(in_period, key=lambda s: _slot_sort_key(s, tz))
        # Πλήρης λίστα περιόδου (π.χ. πρωί 09:00–πριν τις 12:00)· όχι περικοπή σε MAX_DISPLAY_SLOTS
        slots = in_period_sorted
        if not in_period:
            no_slots_message_el = _EMPTY_PERIOD_MESSAGE_EL.get(
                period_key,
                _EMPTY_PERIOD_MESSAGE_EL["morning"],
            )
        hint = (
            f"Όλες οι διαθέσιμες ώρες για {_TIME_PERIOD_LABELS_EL.get(period_key, period_key)} "
            "από το Cal.com. Πρόσφερε όλες τις slots_el με τη χρονολογική σειρά."
        )
        if no_slots_message_el:
            hint = no_slots_message_el
    else:
        slots = build_mixed_morning_afternoon_slots(slots_for_day, tz)
        slots = slots[:MAX_DISPLAY_SLOTS]
        hint = (
            f"Χωρίς προτίμηση περιόδου: έως {MIXED_SLOTS_MORNING} πρωί + {MIXED_SLOTS_AFTERNOON} απόγευμα "
            f"(σύνολο έως {MAX_DISPLAY_SLOTS}). Πρόσφερε τις slots_el με τη σειρά."
        )
        if not slots_for_day:
            hint = "Δεν βρέθηκαν διαθέσιμες ώρες για αυτή την ημέρα. Πρότεινε άλλη ημέρα."

    lines = [_format_slot_line(s, tz) for s in slots]

    payload: dict[str, Any] = {
        "ok": True,
        "slots_iso": slots,
        "slots_el": lines,
        "event_type_id": entry.id,
        "event_title_el": entry.title,
        "duration_minutes": entry.length_minutes,
        "dates_searched": [d.isoformat() for d in searched_days],
        "time_period": period_key,
        "hint_el": hint,
    }
    if no_slots_message_el:
        payload["no_slots_message_el"] = no_slots_message_el

    if (
        for_meta_whatsapp
        and state is not None
        and payload.get("ok")
        and payload.get("slots_iso")
        and len(payload["slots_iso"]) > 0
    ):
        state.selected_event_type_id = int(payload["event_type_id"])
        state.wa_service_buttons_sent = True
        state.wa_slot_list_bundle = {
            "slots_iso": list(payload["slots_iso"]),
            "event_type_id": int(payload["event_type_id"]),
            "date_iso": day.isoformat(),
            "time_period": period_key,
        }
        state.wa_emit_slot_list = True

    return json.dumps(payload, ensure_ascii=False)


async def handle_create_booking(
    settings: Settings,
    args: dict[str, Any],
    *,
    customer_phone: str,
    catalog: list[EventTypeEntry],
    state: ConversationState,
) -> str:
    by_id = _catalog_index(catalog)

    try:
        event_type_id = int(args.get("event_type_id"))
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error_el": "Άκυρο event_type_id."}, ensure_ascii=False)

    entry = by_id.get(event_type_id)
    if not entry:
        return json.dumps(
            {"ok": False, "error_el": "Άγνωστο event_type_id για αυτό το Cal.com κατάλογο."},
            ensure_ascii=False,
        )

    day = parse_date_flexible(str(args.get("date", "")))
    t = parse_time_flexible(str(args.get("time", "")))
    if not day or not t:
        return json.dumps(
            {"ok": False, "error_el": "Άκυρη ημερομηνία ή ώρα."},
            ensure_ascii=False,
        )

    raw_name = str(args.get("customer_name", "")).strip()
    parts = raw_name.split()
    name = parts[0] if parts else ""
    phone = str(customer_phone).strip()
    if not name:
        return json.dumps(
            {"ok": False, "error_el": "Λείπει το μικρό όνομα."},
            ensure_ascii=False,
        )
    if not phone:
        return json.dumps(
            {"ok": False, "error_el": "Λείπει τηλέφωνο (αίτημα χωρίς αριθμό WhatsApp)."},
            ensure_ascii=False,
        )

    tz = ZoneInfo(settings.timezone)
    start_local = datetime.combine(day, t, tzinfo=tz)

    slots_day, slot_err = await calcom.fetch_available_slots(
        settings,
        event_type_id=entry.id,
        day=day,
        time_zone=settings.timezone,
        duration_minutes=entry.length_minutes,
    )
    if slot_err and not slots_day:
        return json.dumps({"ok": False, "error_el": slot_err}, ensure_ascii=False)

    matched_iso = find_matching_slot_iso(slots_day, tz, day, t)
    if not matched_iso:
        return json.dumps(
            {
                "ok": False,
                "error_el": (
                    f"Η ώρα {start_local.strftime('%H:%M')} δεν είναι διαθέσιμη στο Cal.com για αυτή την ημέρα. "
                    "Καλέστε get_available_slots για εναλλακτικές."
                ),
                "hint_el": "Καλέστε get_available_slots με την ίδια ημέρα και event_type_id για να δείτε ελεύθερες ώρες.",
            },
            ensure_ascii=False,
        )

    start_utc = slot_iso_to_utc_datetime(matched_iso)

    wa_display = calcom.format_whatsapp_phone_display(phone)
    svc_label = service_booking_title_label(settings, entry)
    meeting_title = meeting_title_for_cal_booking(
        settings,
        staff_key=state.selected_staff_key,
        svc_label=svc_label,
        phone_display=wa_display,
    )

    staff_extra = _booking_fields_extra_for_staff(settings, state.selected_staff_key)

    data, err = await calcom.create_booking(
        settings,
        event_type_id=entry.id,
        start_utc=start_utc,
        attendee_name=f"{name} — {wa_display} — {svc_label}",
        attendee_phone=phone,
        time_zone=settings.timezone,
        meeting_title=meeting_title,
        booking_fields_extra=staff_extra,
    )

    if err:
        return json.dumps({"ok": False, "error_el": err}, ensure_ascii=False)

    booking_uid = None
    if isinstance(data, dict):
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        if isinstance(inner, dict):
            booking_uid = inner.get("uid") or inner.get("id")
        if booking_uid is None:
            booking_uid = data.get("uid")

    if booking_uid is not None:
        state.last_booking_uid = str(booking_uid)
        state.last_booking_event_type_id = entry.id
        state.last_booking_title = meeting_title
        state.last_booking_date_iso = day.isoformat()
        state.last_booking_time_hhmm = start_local.strftime("%H:%M")

    summary: dict[str, Any] = {
        "ok": True,
        "message_el": format_booking_success_message_el(
            settings,
            svc_label=svc_label,
            staff_key=state.selected_staff_key,
            start_local=start_local,
        ),
    }
    if booking_uid:
        summary["booking_uid"] = booking_uid
        try:
            await reminder_sms.schedule_reminders_for_booking(
                settings,
                booking_uid=str(booking_uid),
                customer_phone=phone,
                appointment_start_utc=start_utc,
                booked_at=datetime.now(timezone.utc),
                service_label_el=svc_label,
            )
        except Exception:
            logger.exception("SMS reminder scheduling failed after create_booking")

    return json.dumps(summary, ensure_ascii=False)


async def handle_cancel_booking(
    settings: Settings,
    args: dict[str, Any],
    *,
    state: ConversationState,
    phone: str,
) -> str:
    raw = (args.get("booking_uid") or state.last_booking_uid or "").strip()
    if not raw:
        bookings, err = await calcom.fetch_bookings_for_phone(settings, phone)
        if err:
            return json.dumps({"ok": False, "error_el": err}, ensure_ascii=False)
        if not bookings:
            return json.dumps(
                {
                    "ok": False,
                    "error_el": (
                        "Δεν βρήκα κάποιο ενεργό ραντεβού. "
                        "Θέλετε να κλείσετε νέο;"
                    ),
                },
                ensure_ascii=False,
            )
        payload = _build_bookings_list_payload(bookings, settings)
        hint = (
            "Ρώτα αν θέλει να ακυρώσει (αν είναι ένα: «Θέλετε να ακυρώσετε αυτό;»). "
            "Μετά την επιβεβαίωση, κάλεσε ξανά cancel_booking με το σωστό booking_uid."
        )
        if len(bookings) > 1:
            hint = (
                "Ρώτα ποιο ραντεβού θέλει να ακυρώσει. "
                "Μετά κάλεσε cancel_booking με το αντίστοιχο booking_uid."
            )
        payload.update(
            {
                "ok": True,
                "needs_booking_uid": True,
                "lookup_only": True,
                "hint_el": hint,
            },
        )
        return json.dumps(payload, ensure_ascii=False)

    ok, err_msg = await calcom.cancel_booking(settings, raw)
    if ok:
        try:
            await reminder_sms.cancel_reminders_for_booking(settings, raw)
        except Exception:
            logger.exception("SMS reminder cancel failed after cancel_booking")
        _clear_last_booking_snapshot(state)
        return json.dumps(
            {"ok": True, "message_el": "Η κράτηση ακυρώθηκε επιτυχώς."},
            ensure_ascii=False,
        )
    return json.dumps(
        {"ok": False, "error_el": err_msg or "Η ακύρωση απέτυχε."},
        ensure_ascii=False,
    )


async def handle_get_reschedule_context(
    settings: Settings,
    state: ConversationState,
    phone: str,
    *,
    for_meta_whatsapp: bool = False,
) -> str:
    """Πληροφορίες για αλλαγή ραντεβού (μία κράτηση ανά συνομιλία)."""
    if state.last_booking_uid:
        q = format_reschedule_confirm_question_el(state)
        if for_meta_whatsapp:
            state.wa_emit_cr_buttons = True
        return json.dumps(
            {
                "ok": True,
                "has_booking": True,
                "booking_uid": state.last_booking_uid,
                "event_type_id": state.last_booking_event_type_id,
                "event_title_el": state.last_booking_title,
                "confirm_question_el": q,
                "hint_el": (
                    "Ρώτα επιβεβαίωση με το confirm_question_el. "
                    "Μετά: «Πότε θα θέλατε να το μετακινήσετε;», get_available_slots για τη νέα ημέρα, "
                    "και reschedule_booking με τη νέα ώρα."
                ),
            },
            ensure_ascii=False,
        )

    bookings, err = await calcom.fetch_bookings_for_phone(settings, phone)
    if err:
        return json.dumps(
            {"ok": False, "has_booking": False, "error_el": err},
            ensure_ascii=False,
        )
    if not bookings:
        return json.dumps(
            {
                "ok": False,
                "has_booking": False,
                "error_el": (
                    "Δεν βρήκα κάποιο ενεργό ραντεβού. "
                    "Θέλετε να κλείσετε νέο;"
                ),
            },
            ensure_ascii=False,
        )

    if len(bookings) == 1:
        _apply_booking_snapshot_to_state(state, bookings[0], settings=settings)
        q = format_reschedule_confirm_question_el(state)
        if for_meta_whatsapp:
            state.wa_emit_cr_buttons = True
        return json.dumps(
            {
                "ok": True,
                "has_booking": True,
                "booking_uid": state.last_booking_uid,
                "event_type_id": state.last_booking_event_type_id,
                "event_title_el": state.last_booking_title,
                "confirm_question_el": q,
                "restored_from_cal": True,
                "hint_el": (
                    "Ρώτα επιβεβαίωση με το confirm_question_el. "
                    "Μετά: «Πότε θα θέλατε να το μετακινήσετε;», get_available_slots για τη νέα ημέρα, "
                    "και reschedule_booking με τη νέα ώρα."
                ),
            },
            ensure_ascii=False,
        )

    payload = _build_bookings_list_payload(bookings, settings)
    payload.update(
        {
            "ok": True,
            "has_booking": True,
            "needs_booking_uid": True,
            "multiple_bookings": True,
            "hint_el": (
                "Ρώτα ποιο ραντεβού θέλει να αλλάξει. "
                "Μετά κάλεσε reschedule_booking με booking_uid και event_type_id από το επιλεγμένο στοιχείο της λίστας."
            ),
        },
    )
    return json.dumps(payload, ensure_ascii=False)


async def handle_reschedule_booking(
    settings: Settings,
    args: dict[str, Any],
    *,
    catalog: list[EventTypeEntry],
    state: ConversationState,
    phone: str,
) -> str:
    by_id = _catalog_index(catalog)

    uid = (args.get("booking_uid") or state.last_booking_uid or "").strip()
    if not uid:
        bookings, err = await calcom.fetch_bookings_for_phone(settings, phone)
        if err:
            return json.dumps({"ok": False, "error_el": err}, ensure_ascii=False)
        if not bookings:
            return json.dumps(
                {
                    "ok": False,
                    "error_el": (
                        "Δεν βρήκα κάποιο ενεργό ραντεβού. "
                        "Θέλετε να κλείσετε νέο;"
                    ),
                },
                ensure_ascii=False,
            )
        if len(bookings) > 1:
            payload = _build_bookings_list_payload(bookings, settings)
            payload.update(
                {
                    "ok": True,
                    "needs_booking_uid": True,
                    "lookup_only": True,
                    "hint_el": (
                        "Ρώτα ποιο ραντεβού θέλει να μετακινήσει. "
                        "Μετά κάλεσε reschedule_booking με booking_uid από το επιλεγμένο."
                    ),
                },
            )
            return json.dumps(payload, ensure_ascii=False)
        _apply_booking_snapshot_to_state(state, bookings[0], settings=settings)
        uid = (state.last_booking_uid or "").strip()
        if not uid:
            return json.dumps(
                {
                    "ok": False,
                    "error_el": "Δεν βρέθηκε αναγνωριστικό κράτησης μετά την αναζήτηση στο Cal.com.",
                },
                ensure_ascii=False,
            )

    try:
        event_type_id = int(args.get("event_type_id"))
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error_el": "Άκυρο event_type_id."}, ensure_ascii=False)

    if state.last_booking_event_type_id is not None and event_type_id != state.last_booking_event_type_id:
        return json.dumps(
            {
                "ok": False,
                "error_el": "Το event_type_id δεν ταιριάζει με την αποθηκευμένη κράτηση.",
            },
            ensure_ascii=False,
        )

    entry = by_id.get(event_type_id)
    if not entry:
        return json.dumps(
            {"ok": False, "error_el": "Άγνωστο event_type_id."},
            ensure_ascii=False,
        )

    day = parse_date_flexible(str(args.get("date", "")))
    t = parse_time_flexible(str(args.get("time", "")))
    if not day or not t:
        return json.dumps(
            {"ok": False, "error_el": "Άκυρη νέα ημερομηνία ή ώρα."},
            ensure_ascii=False,
        )

    tz = ZoneInfo(settings.timezone)
    start_local = datetime.combine(day, t, tzinfo=tz)

    slots_day, slot_err = await calcom.fetch_available_slots(
        settings,
        event_type_id=entry.id,
        day=day,
        time_zone=settings.timezone,
        duration_minutes=entry.length_minutes,
    )
    if slot_err and not slots_day:
        return json.dumps({"ok": False, "error_el": slot_err}, ensure_ascii=False)

    matched_iso = find_matching_slot_iso(slots_day, tz, day, t)
    if not matched_iso:
        return json.dumps(
            {
                "ok": False,
                "error_el": (
                    f"Η νέα ώρα {start_local.strftime('%H:%M')} δεν είναι διαθέσιμη. "
                    "Καλέστε get_available_slots για εναλλακτικές."
                ),
                "hint_el": "Καλέστε get_available_slots με τη νέα ημερομηνία και το ίδιο event_type_id.",
            },
            ensure_ascii=False,
        )

    start_utc = slot_iso_to_utc_datetime(matched_iso)

    data, err = await calcom.reschedule_booking(
        settings,
        booking_uid=uid,
        start_utc=start_utc,
    )

    if err:
        return json.dumps({"ok": False, "error_el": err}, ensure_ascii=False)

    try:
        await reminder_sms.cancel_reminders_for_booking(settings, uid)
    except Exception:
        logger.exception("SMS reminder cancel failed after reschedule_booking")

    new_uid = None
    if isinstance(data, dict):
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        if isinstance(inner, dict):
            new_uid = inner.get("uid") or inner.get("id")
        if new_uid is None:
            new_uid = data.get("uid")

    if new_uid is not None:
        state.last_booking_uid = str(new_uid)
    state.last_booking_event_type_id = entry.id
    state.last_booking_title = meeting_title_for_cal_booking(
        settings,
        staff_key=state.selected_staff_key,
        svc_label=service_booking_title_label(settings, entry),
        phone_display=calcom.format_whatsapp_phone_display(phone),
    )
    state.last_booking_date_iso = day.isoformat()
    state.last_booking_time_hhmm = start_local.strftime("%H:%M")

    wd = _BOOKING_WEEKDAY_EL[day.weekday()]
    svc_el = service_booking_title_label(settings, entry)
    message_el = (
        "Το ραντεβού σας άλλαξε επιτυχώς!\n\n"
        f"Νέο ραντεβού: {svc_el} — {wd} {day.strftime('%d/%m/%Y')} "
        f"στις {start_local.strftime('%H:%M')}.\n\n"
        "Τα λέμε! 😊"
    )

    effective_uid = str(new_uid or uid)
    try:
        await reminder_sms.schedule_reminders_for_booking(
            settings,
            booking_uid=effective_uid,
            customer_phone=phone,
            appointment_start_utc=start_utc,
            booked_at=datetime.now(timezone.utc),
            service_label_el=svc_el,
        )
    except Exception:
        logger.exception("SMS reminder scheduling failed after reschedule_booking")

    return json.dumps(
        {"ok": True, "message_el": message_el},
        ensure_ascii=False,
    )


async def dispatch_tool(
    settings: Settings,
    name: str,
    arguments_json: str,
    *,
    phone: str,
    catalog: list[EventTypeEntry],
    state: ConversationState,
    channel: str = "plain",
) -> str:
    try:
        args = json.loads(arguments_json) if arguments_json else {}
    except json.JSONDecodeError:
        return json.dumps({"ok": False, "error_el": "Άκυρο JSON ορισμάτων εργαλείου."}, ensure_ascii=False)

    if name == "get_available_slots":
        return await handle_get_available_slots(
            settings,
            args,
            catalog,
            state=state,
            for_meta_whatsapp=(channel == "meta_whatsapp"),
        )
    if name == "create_booking":
        return await handle_create_booking(
            settings,
            args,
            customer_phone=phone,
            catalog=catalog,
            state=state,
        )
    if name == "cancel_booking":
        return await handle_cancel_booking(settings, args, state=state, phone=phone)
    if name == "get_reschedule_context":
        return await handle_get_reschedule_context(
            settings,
            state,
            phone=phone,
            for_meta_whatsapp=(channel == "meta_whatsapp"),
        )
    if name == "reschedule_booking":
        return await handle_reschedule_booking(settings, args, catalog=catalog, state=state, phone=phone)
    if name == "whatsapp_show_booking_confirm_buttons":
        return await handle_whatsapp_show_booking_confirm_buttons(settings, args, catalog, state)
    return json.dumps({"ok": False, "error_el": f"Άγνωστο εργαλείο: {name}"}, ensure_ascii=False)


def _collapse_ws(s: str) -> str:
    return " ".join(s.split())


def _phone_digits_match_admin(phone_key: str, settings: Settings) -> bool:
    allowed = settings.admin_phone_digits_set()
    if not allowed:
        return False
    d = "".join(c for c in phone_key if c.isdigit())
    if not d:
        return False
    for a in allowed:
        if d == a or d.endswith(a) or a.endswith(d):
            return True
        if len(d) >= 9 and len(a) >= 9 and d[-9:] == a[-9:]:
            return True
    return False


@dataclass(frozen=True)
class AdminCommand:
    kind: Literal[
        "cancel_all_tomorrow",
        "cancel_all_today",
        "cancel_staff_tomorrow",
        "cancel_staff_today",
        "block_day",
        "list_tomorrow",
        "list_staff",
    ]
    staff_query: str | None = None
    date_query: str | None = None


def parse_admin_command(user_text: str) -> AdminCommand | None:
    folded = _collapse_ws(_fold_greek(user_text.strip()))
    if not folded:
        return None

    if re.fullmatch(r"ακυρωσε ολα αυριο", folded):
        return AdminCommand("cancel_all_tomorrow")
    if re.fullmatch(r"ακυρωσε ολα σημερα", folded):
        return AdminCommand("cancel_all_today")

    m = re.fullmatch(r"ακυρωσε (.+) αυριο", folded)
    if m:
        return AdminCommand("cancel_staff_tomorrow", staff_query=m.group(1).strip())

    m = re.fullmatch(r"ακυρωσε (.+) σημερα", folded)
    if m:
        return AdminCommand("cancel_staff_today", staff_query=m.group(1).strip())

    m = re.fullmatch(r"κλεισε (.+)", folded)
    if m:
        return AdminCommand("block_day", date_query=m.group(1).strip())

    if re.fullmatch(r"ραντεβου αυριο", folded):
        return AdminCommand("list_tomorrow")

    m = re.fullmatch(r"ραντεβου (.+)", folded)
    if m:
        return AdminCommand("list_staff", staff_query=m.group(1).strip())

    return None


def _local_day_bounds_utc(d: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    s_iso, e_iso = calcom.local_day_to_utc_range(d, tz)
    return (
        datetime.fromisoformat(s_iso.replace("Z", "+00:00")),
        datetime.fromisoformat(e_iso.replace("Z", "+00:00")),
    )


def resolve_staff_key_from_query(settings: Settings, name_folded: str) -> str | None:
    name_folded = name_folded.strip()
    if not name_folded:
        return None
    best_k: str | None = None
    best_score = -1
    for opt in parse_staff_options(settings):
        if opt.key == "any":
            continue
        ol = _fold_greek(opt.label)
        kf = _fold_greek(opt.key)
        score = -1
        if name_folded == kf or name_folded == ol:
            score = 100 + len(ol)
        elif name_folded in ol or ol in name_folded:
            score = len(ol)
        if score > best_score:
            best_score = score
            best_k = opt.key
    return best_k


def _staff_label_matches_booking_key(settings: Settings, staff_key: str, booking: dict[str, Any]) -> bool:
    want = _fold_greek(staff_label_for_key(settings, staff_key))
    from_cal = calcom.staff_label_from_booking(settings, booking)
    if from_cal:
        return _fold_greek(from_cal) == want
    title = str(booking.get("title") or "")
    return want in _fold_greek(title)


def _filter_bookings_admin_day(
    settings: Settings,
    bookings: list[dict[str, Any]],
    target_day: date,
    tz: ZoneInfo,
    *,
    staff_key: str | None,
    remaining_only: bool,
) -> list[dict[str, Any]]:
    now = datetime.now(tz)
    out: list[dict[str, Any]] = []
    for b in bookings:
        if not isinstance(b, dict):
            continue
        st = str(b.get("status") or "").lower()
        if st in ("cancelled", "canceled"):
            continue
        loc = calcom.booking_start_local_datetime(b, tz)
        if not loc or loc.date() != target_day:
            continue
        if remaining_only and loc < now:
            continue
        if staff_key is not None and not _staff_label_matches_booking_key(settings, staff_key, b):
            continue
        out.append(b)
    return out


def _build_cancellation_sms_body(
    settings: Settings,
    weekday_el: str,
    hhmm: str,
    *,
    admin_phone_key: str,
) -> str:
    biz = (settings.effective_whatsapp_for_admin_phone(admin_phone_key) or "").strip() or "—"
    return (
        f"Λυπούμαστε, το ραντεβού σας {weekday_el} {hhmm} ακυρώθηκε λόγω έκτακτης ανάγκης. "
        f"Επικοινωνήστε μαζί μας για νέο ραντεβού στο {biz} μέσω του whatsapp."
    )


CANCEL_REASON_ADMIN = "Ακύρωση διαχειριστή (έκτακτη ανάγκη)"


async def _send_mass_cancel_sms(
    settings: Settings,
    booking: dict[str, Any],
    tz: ZoneInfo,
    *,
    admin_phone_key: str,
) -> tuple[str, str | None]:
    """
    Επιστρέφει ("ok" | "skip" | "fail", λεπτομέρεια_σφάλματος).
    """
    phone_raw = calcom.first_attendee_phone_raw(booking)
    if not phone_raw:
        return "skip", None
    loc = calcom.booking_start_local_datetime(booking, tz)
    if not loc:
        return "skip", None
    wd = _BOOKING_WEEKDAY_EL[loc.weekday()]
    hhmm = loc.strftime("%H:%M")
    body = _build_cancellation_sms_body(settings, wd, hhmm, admin_phone_key=admin_phone_key)
    if not settings.twilio_core_configured():
        return "fail", "twilio"
    e164 = reminder_sms.phone_to_e164(phone_raw, settings.default_sms_country_code)
    if not e164:
        return "fail", "e164"
    ok, err = await reminder_sms.send_twilio_sms(settings, to_e164=e164, body=body)
    if ok:
        return "ok", None
    return "fail", err or "sms"


async def _admin_cancel_bookings_for_day(
    settings: Settings,
    *,
    target_day: date,
    staff_key: str | None,
    remaining_only: bool,
    admin_phone_key: str,
) -> str:
    tz = ZoneInfo(settings.timezone)
    after_utc, before_utc = _local_day_bounds_utc(target_day, tz)
    if remaining_only:
        now_utc = datetime.now(timezone.utc)
        if after_utc < now_utc:
            after_utc = now_utc
    bookings, err = await calcom.fetch_bookings_in_time_range(
        settings,
        after_start_utc=after_utc,
        before_end_utc=before_utc,
    )
    if err:
        return f"Σφάλμα Cal.com: {err}"
    filtered = _filter_bookings_admin_day(
        settings,
        bookings,
        target_day,
        tz,
        staff_key=staff_key,
        remaining_only=remaining_only,
    )
    if not filtered:
        if staff_key is not None:
            return "Δεν βρέθηκαν ραντεβού που να ταιριάζουν με αυτό το προσωπικό για την ημέρα."
        return "Δεν βρέθηκαν ραντεβού για ακύρωση για την ημέρα."

    cancelled = 0
    sms_ok = 0
    sms_skip = 0
    sms_fail = 0
    cal_errs: list[str] = []

    for b in filtered:
        uid = str(b.get("uid") or "").strip()
        if not uid:
            continue
        ok, msg = await calcom.cancel_booking(
            settings,
            uid,
            cancellation_reason=CANCEL_REASON_ADMIN,
        )
        if not ok:
            cal_errs.append(msg or "σφάλμα")
            continue
        cancelled += 1
        st, _detail = await _send_mass_cancel_sms(settings, b, tz, admin_phone_key=admin_phone_key)
        if st == "ok":
            sms_ok += 1
        elif st == "skip":
            sms_skip += 1
        else:
            sms_fail += 1

    parts = [
        f"Ακυρώθηκαν {cancelled} ραντεβού.",
        f"SMS στάλθηκαν: {sms_ok}, χωρίς τηλέφωνο: {sms_skip}, αποτυχία SMS: {sms_fail}.",
    ]
    if not settings.twilio_core_configured():
        parts.append("(Twilio δεν είναι πλήρως ρυθμισμένο — τα SMS ενδέχεται να μην στάλθηκαν.)")
    if cal_errs:
        parts.append(f"Σφάλματα Cal.com: {len(cal_errs)}.")
    return "\n".join(parts)


async def _run_admin_command(
    settings: Settings,
    _phone_key: str,
    state: ConversationState,
    user_text: str,
    cmd: AdminCommand,
) -> TurnResult:
    tz = ZoneInfo(settings.timezone)
    today = datetime.now(tz).date()

    text_out = ""

    if cmd.kind == "cancel_all_tomorrow":
        text_out = await _admin_cancel_bookings_for_day(
            settings,
            target_day=today + timedelta(days=1),
            staff_key=None,
            remaining_only=False,
            admin_phone_key=_phone_key,
        )
    elif cmd.kind == "cancel_all_today":
        text_out = await _admin_cancel_bookings_for_day(
            settings,
            target_day=today,
            staff_key=None,
            remaining_only=True,
            admin_phone_key=_phone_key,
        )
    elif cmd.kind in ("cancel_staff_tomorrow", "cancel_staff_today"):
        q = (cmd.staff_query or "").strip()
        sk = resolve_staff_key_from_query(settings, _fold_greek(q)) if q else None
        if not sk:
            text_out = "Δεν αναγνωρίστηκε το όνομα προσωπικού. Χρησιμοποιήστε όνομα από τη λίστα (π.χ. Μαρία)."
        else:
            day = today + timedelta(days=1) if cmd.kind == "cancel_staff_tomorrow" else today
            rem = cmd.kind == "cancel_staff_today"
            text_out = await _admin_cancel_bookings_for_day(
                settings,
                target_day=day,
                staff_key=sk,
                remaining_only=rem,
                admin_phone_key=_phone_key,
            )
    elif cmd.kind == "block_day":
        dq = (cmd.date_query or "").strip()
        if not dq:
            text_out = "Δώστε ημερομηνία μετά το «κλείσε»."
        else:
            parsed = parse_date_flexible(dq)
            if not parsed:
                text_out = "Δεν κατάλαβα την ημερομηνία. Δοκιμάστε π.χ. 15/3 ή «αύριο»."
            else:
                mapping = settings.calcom_staff_schedule_ids()
                if not mapping:
                    text_out = (
                        "Δεν έχει οριστεί CALCOM_STAFF_SCHEDULE_IDS_JSON στο .env — "
                        "απαιτείται χάρτης staff_key → schedule id."
                    )
                else:
                    ok_n, errs = await calcom.block_local_date_on_all_staff_schedules(settings, parsed)
                    if ok_n <= 0:
                        text_out = "Αποτυχία κλεισίματος ημέρας στο Cal.com:\n" + "\n".join(errs[:5])
                    else:
                        text_out = (
                            f"Ενημερώθηκαν {ok_n} schedule(s) στο Cal.com για {parsed.strftime('%d/%m/%Y')}."
                        )
                        if errs:
                            text_out += "\nΠροειδοποιήσεις:\n" + "\n".join(errs[:5])
    elif cmd.kind == "list_tomorrow":
        d = today + timedelta(days=1)
        after_utc, before_utc = _local_day_bounds_utc(d, tz)
        bookings, err = await calcom.fetch_bookings_in_time_range(
            settings,
            after_start_utc=after_utc,
            before_end_utc=before_utc,
        )
        if err:
            text_out = f"Σφάλμα: {err}"
        else:
            rows = _filter_bookings_admin_day(
                settings,
                bookings,
                d,
                tz,
                staff_key=None,
                remaining_only=False,
            )
            if not rows:
                text_out = "Δεν υπάρχουν ραντεβού αύριο."
            else:
                lines = [_format_booking_list_line_el(b, tz) for b in rows]
                text_out = "Ραντεβού αύριο:\n" + "\n".join(lines)
    elif cmd.kind == "list_staff":
        q = (cmd.staff_query or "").strip()
        sk = resolve_staff_key_from_query(settings, _fold_greek(q)) if q else None
        if not sk:
            text_out = "Δεν αναγνωρίστηκε το όνομα προσωπικού."
        else:
            now_utc = datetime.now(timezone.utc)
            end_utc = now_utc + timedelta(days=90)
            bookings, err = await calcom.fetch_bookings_in_time_range(
                settings,
                after_start_utc=now_utc,
                before_end_utc=end_utc,
            )
            if err:
                text_out = f"Σφάλμα: {err}"
            else:
                rows = [
                    b
                    for b in bookings
                    if isinstance(b, dict)
                    and str(b.get("status") or "").lower() not in ("cancelled", "canceled")
                    and _staff_label_matches_booking_key(settings, sk, b)
                ]
                def _sort_key(b: dict[str, Any]) -> float:
                    dt = calcom.booking_start_local_datetime(b, tz)
                    return dt.timestamp() if dt else 0.0

                rows.sort(key=_sort_key)
                if not rows:
                    label = staff_label_for_key(settings, sk)
                    text_out = f"Δεν βρέθηκαν μελλοντικά ραντεβού για {label}."
                else:
                    lines = [_format_booking_list_line_el(b, tz) for b in rows]
                    text_out = f"Ραντεβού ({staff_label_for_key(settings, sk)}):\n" + "\n".join(lines)

    state.messages.append({"role": "user", "content": user_text})
    state.messages.append({"role": "assistant", "content": text_out})
    return TurnResult(text=text_out, interactive=None)


async def run_turn(
    phone_key: str,
    user_text: str,
    settings: Settings,
    *,
    channel: str = "plain",
    max_tool_rounds: int = 12,
) -> TurnResult:
    """Ένα μήνυμα χρήστη → τελική απάντηση βοηθού στα Ελληνικά (+ προαιρετικό WhatsApp interactive)."""

    state = get_state(phone_key)
    if channel == "meta_whatsapp":
        user_text = _apply_meta_whatsapp_inbound(user_text, state, settings)

    if _phone_digits_match_admin(phone_key, settings):
        admin_cmd = parse_admin_command(user_text)
        if admin_cmd is not None:
            return await _run_admin_command(
                settings,
                phone_key,
                state,
                user_text,
                admin_cmd,
            )

    catalog = await load_event_catalog_cached(settings)
    if not catalog:
        return TurnResult(
            text=(
                "Συγγνώμη, δεν ήταν δυνατή η φόρτωση των υπηρεσιών από το Cal.com. "
                "Ελέγξτε το CALCOM_API_KEY και τα CALCOM_EVENT_TYPE_ID_* στο .env."
            )
        )

    refresh_system_prompt(state, settings.timezone, catalog, settings=settings)
    tools = build_tools(catalog, channel=channel)
    state.messages.append({"role": "user", "content": user_text})

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    rounds = 0

    try:
        while rounds < max_tool_rounds:
            rounds += 1
            response = await client.chat.completions.create(
                model=settings.openai_model,
                messages=state.messages,
                tools=tools,
                tool_choice="auto",
                temperature=0.4,
            )
            msg = response.choices[0].message

            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content,
            }
            if msg.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                    for tc in msg.tool_calls
                ]
            state.messages.append(assistant_msg)

            if not msg.tool_calls:
                text = (msg.content or "").strip()
                if not text:
                    return TurnResult(text="Συγγνώμη, δεν μπόρεσα να απαντήσω. Δοκιμάστε ξανά.")
                interactive = (
                    compose_meta_whatsapp_interactive(state, settings, catalog, text)
                    if channel == "meta_whatsapp"
                    else None
                )
                return TurnResult(text=text, interactive=interactive)

            for tc in msg.tool_calls:
                result = await dispatch_tool(
                    settings,
                    tc.function.name,
                    tc.function.arguments or "{}",
                    phone=phone_key,
                    catalog=catalog,
                    state=state,
                    channel=channel,
                )
                state.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result,
                    },
                )

        return TurnResult(
            text="Η συνομιλία έφτασε το όριο εσωτερικών βημάτων. Παρακαλώ ξεκινήστε ξανά με μια σύντομη ερώτηση."
        )

    except Exception as e:
        # GDPR - No personal data logging (δεν καταγράφονται μηνύματα/τηλέφωνα στο log)
        logger.exception("OpenAI ή εσωτερικό σφάλμα")
        return TurnResult(
            text=(
                "Συγγνώμη, προέκυψε τεχνικό πρόβλημα. Παρακαλώ δοκιμάστε ξανά σε λίγα λεπτά. "
                f"({type(e).__name__})"
            )
        )
