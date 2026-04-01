"""Δυναμική ρύθμιση επιχείρησης από Google Sheets (read-only, cache 30 λεπτά)."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from unidecode import unidecode

from app.config import Settings, get_settings
from app.google_sheet_layout import (
    SHEET_BOT_SETTINGS,
    SHEET_BUSINESS_INFO,
    SHEET_FAQ,
    SHEET_WORKING_HOURS,
)

logger = logging.getLogger(__name__)

SHEETS_CACHE_TTL_SEC = 30 * 60
_SCOPES = ("https://www.googleapis.com/auth/spreadsheets.readonly",)

# Φύλλα / περιοχές (ονόματα φύλλων)
SHEET_CONFIG = "Config"
SHEET_STAFF = "Staff"
SHEET_SERVICES = "Services"


@dataclass
class SheetSnapshot:
    """Στιγμιότυπο δεδομένων από το spreadsheet."""

    business_name: str = ""
    # business_name_el: SMS/Twilio· admin_phones: κόμμα, ίδια λογική με ADMIN_PHONES
    business_name_el: str = ""
    admin_phones: str = ""
    business_whatsapp_phone_display: str = ""
    admin_whatsapp_map: dict[str, str] = field(default_factory=dict)
    services_list: str = ""
    staff_list: str = ""
    working_hours: str = ""
    faq_list: str = ""
    tone: str = ""
    # Επιπλέον κλειδιά Config (για get_business_info / get_bot_settings)
    extra_config: dict[str, str] = field(default_factory=dict)
    staff_rows: list[tuple[str, str, str]] = field(default_factory=list)
    service_lines: list[str] = field(default_factory=list)


@dataclass
class SheetContext:
    """Παράμετροι για το system prompt."""

    business_name: str = ""
    services_list: str = ""
    staff_list: str = ""
    working_hours: str = ""
    faq_list: str = ""
    tone: str = ""


_cache: tuple[float, SheetSnapshot] | None = None


def _slug_staff_key(name: str) -> str:
    s = unidecode(name.lower().strip())
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s or "staff"


def _placeholder_cell(s: str) -> bool:
    t = (s or "").strip().lower()
    return not t or "replace_with" in t


def _parse_modern_layout(
    _get_range: Callable[[str], list[list[Any]]],
    snap: SheetSnapshot,
) -> SheetSnapshot:
    """6 φύλλα: Business_Info, Working_Hours, Staff, Services, FAQ, Bot_Settings."""

    # Business_Info: κεφαλίδα + μία γραμμή δεδομένων
    bi = _get_range(f"'{SHEET_BUSINESS_INFO}'!A:Z")
    if bi and len(bi) >= 2:
        headers = [str(h).lower().strip() for h in bi[0]]
        data = bi[1]

        def cell(col: str) -> str:
            try:
                idx = headers.index(col)
            except ValueError:
                return ""
            if idx >= len(data):
                return ""
            v = data[idx]
            return str(v).strip() if v is not None else ""

        snap.business_name = cell("business_name") or snap.business_name
        snap.business_whatsapp_phone_display = cell("whatsapp") or cell(
            "business_whatsapp_phone_display"
        )
        for ek in ("address", "phone", "email", "description"):
            ev = cell(ek)
            if ev:
                snap.extra_config[ek] = ev

    # Working_Hours
    wh = _get_range(f"'{SHEET_WORKING_HOURS}'!A:B")
    wh_iter = wh
    if wh and str(wh[0][0]).lower().strip() == "day":
        wh_iter = wh[1:]
    lines_wh: list[str] = []
    for row in wh_iter or []:
        if len(row) >= 2 and row[0] is not None and row[1] is not None:
            d, h = str(row[0]).strip(), str(row[1]).strip()
            if d and h:
                lines_wh.append(f"{d}: {h}")
    if lines_wh:
        snap.working_hours = "\n".join(lines_wh)

    # Bot_Settings (setting | value)
    bot = _get_range(f"'{SHEET_BOT_SETTINGS}'!A:B")
    bot_start = 1 if bot and str(bot[0][0]).lower().strip() == "setting" else 0
    for row in bot[bot_start:] if bot else []:
        if len(row) >= 2:
            k = str(row[0]).strip().lower()
            v = str(row[1]).strip() if row[1] is not None else ""
            if k:
                snap.extra_config[k] = v
    snap.tone = snap.extra_config.get("tone", snap.tone)
    snap.admin_phones = snap.extra_config.get("admin_phones", snap.admin_phones)
    raw_wa_map = (snap.extra_config.get("admin_whatsapp_map") or "").strip()
    if raw_wa_map:
        try:
            p = json.loads(raw_wa_map)
            if isinstance(p, dict):
                snap.admin_whatsapp_map = {
                    str(k).strip(): str(v).strip()
                    for k, v in p.items()
                    if str(k).strip() and str(v).strip()
                }
        except json.JSONDecodeError:
            logger.warning("Invalid admin_whatsapp_map JSON in Sheets")

    # FAQ
    fq = _get_range(f"'{SHEET_FAQ}'!A:B")
    fq_start = 1 if fq and str(fq[0][0]).lower().strip() in ("question", "ερώτηση", "ερωτηση") else 0
    faq_parts: list[str] = []
    for row in fq[fq_start:] if fq else []:
        if not row or not row[0]:
            continue
        q = str(row[0]).strip()
        a = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        if q:
            faq_parts.append(f"Ε: {q}\nΑ: {a}")
    if faq_parts:
        snap.faq_list = "\n\n".join(faq_parts)

    # Staff (name, specialty, working_days, event_type_id, schedule_id)
    st = _get_range(f"'{SHEET_STAFF}'!A:E")
    if st:
        hdr = [str(x).lower().strip() for x in st[0]]

        def scol(name: str, row: list[Any]) -> str:
            try:
                i = hdr.index(name)
            except ValueError:
                return ""
            if i >= len(row):
                return ""
            v = row[i]
            return str(v).strip() if v is not None else ""

        if "name" in hdr:
            for row in st[1:]:
                name = scol("name", row)
                if not name:
                    continue
                spec = scol("specialty", row)
                wd = scol("working_days", row)
                et = scol("event_type_id", row)
                sch = scol("schedule_id", row)
                key = et if not _placeholder_cell(et) else _slug_staff_key(name)
                spec_full = spec
                if wd:
                    spec_full = f"{spec} · {wd}" if spec else wd
                if sch and not _placeholder_cell(sch):
                    spec_full = f"{spec_full} (schedule {sch})" if spec_full else f"schedule {sch}"
                snap.staff_rows.append((key, name, spec_full))
        else:
            s_iter = st[1:] if st and str(st[0][0]).lower().strip() in ("key", "κλειδί") else st
            for row in s_iter or []:
                if len(row) >= 2:
                    key = str(row[0]).strip()
                    label = str(row[1]).strip()
                    sp = str(row[2]).strip() if len(row) > 2 else ""
                    if key and label:
                        snap.staff_rows.append((key, label, sp))

    # Services: πλήρης πίνακας ή κλασικές 2 στήλες
    sv = _get_range(f"'{SHEET_SERVICES}'!A:F")
    svc_lines: list[str] = []
    if sv and len(sv[0]) > 0:
        h0 = [str(x).lower().strip() for x in sv[0]]
        if "name" in h0 and "duration" in h0:

            def gcol(n: str, row: list[Any]) -> str:
                try:
                    j = h0.index(n)
                except ValueError:
                    return ""
                if j >= len(row):
                    return ""
                v = row[j]
                return str(v).strip() if v is not None else ""

            for row in sv[1:]:
                n = gcol("name", row)
                if not n:
                    continue
                desc = gcol("description", row)
                dur = gcol("duration", row)
                pf = gcol("price_from", row)
                pt = gcol("price_to", row)
                emo = gcol("emoji", row)
                lead = f"{emo} {n}".strip() if emo else n
                bits: list[str] = []
                if dur:
                    bits.append(f"{dur} λεπτά")
                if pf or pt:
                    if pf and pt:
                        bits.append(f"€{pf}–€{pt}")
                    elif pf:
                        bits.append(f"από €{pf}")
                    else:
                        bits.append(f"έως €{pt}")
                extra = f" ({', '.join(bits)})" if bits else ""
                if desc:
                    svc_lines.append(f"- {lead}: {desc}{extra}")
                else:
                    svc_lines.append(f"- {lead}{extra}")
        else:
            srows = sv[1:] if ("name" in str(sv[0][0]).lower() or "υπηρεσ" in str(sv[0][0]).lower()) else sv
            for row in srows:
                if not row:
                    continue
                n = str(row[0]).strip() if row[0] else ""
                if not n:
                    continue
                d = str(row[1]).strip() if len(row) > 1 and row[1] else ""
                if d:
                    svc_lines.append(f"- {n}: {d}")
                else:
                    svc_lines.append(f"- {n}")
    snap.service_lines = svc_lines
    if svc_lines and not snap.services_list:
        snap.services_list = "\n".join(svc_lines)

    if snap.staff_rows and not snap.staff_list:
        parts = []
        for key, label, spec in snap.staff_rows:
            if spec:
                parts.append(f"- {label} ({key}): {spec}")
            else:
                parts.append(f"- {label} ({key})")
        snap.staff_list = "\n".join(parts)

    return snap


def _parse_legacy_layout(
    _get_range: Callable[[str], list[list[Any]]],
    snap: SheetSnapshot,
) -> SheetSnapshot:
    """Φύλλα Config + Staff + Services (παλιά διάταξη)."""

    cfg_rows = _get_range(f"'{SHEET_CONFIG}'!A:B")
    if not cfg_rows:
        cfg_rows = _get_range("A:B")
    kv: dict[str, str] = {}
    start = 1 if cfg_rows and str(cfg_rows[0][0]).lower().strip() in ("key", "κλειδί") else 0
    for row in cfg_rows[start:]:
        if len(row) >= 2:
            k = str(row[0]).strip().lower()
            v = str(row[1]).strip() if row[1] is not None else ""
            if k:
                kv[k] = v
    snap.extra_config = {k: v for k, v in kv.items()}

    def _pick(*keys: str) -> str:
        for k in keys:
            if k in kv and kv[k]:
                return kv[k]
        return ""

    snap.business_name = _pick("business_name", "ονομα", "όνομα")
    snap.business_name_el = _pick("business_name_el", "επωνυμια_sms", "ονομα_επιχειρησης_sms")
    snap.admin_phones = _pick("admin_phones", "admin_phone", "admin_telephones")
    snap.business_whatsapp_phone_display = _pick(
        "business_whatsapp_phone_display",
        "whatsapp_display",
        "business_whatsapp",
    )
    raw_wa_map = _pick("admin_whatsapp_map", "admin_whatsapp_json")
    if raw_wa_map:
        try:
            p = json.loads(raw_wa_map)
            if isinstance(p, dict):
                snap.admin_whatsapp_map = {
                    str(k).strip(): str(v).strip()
                    for k, v in p.items()
                    if str(k).strip() and str(v).strip()
                }
        except json.JSONDecodeError:
            logger.warning("Invalid admin_whatsapp_map JSON in Sheets")
    snap.working_hours = _pick("working_hours", "ωρες", "ώρες")
    snap.tone = _pick("tone", "τονος", "τόνος")
    snap.faq_list = _pick("faq_list", "faq", "ερωτησεις")
    snap.services_list = _pick("services_list", "services", "υπηρεσιες")
    snap.staff_list = _pick("staff_list", "staff", "προσωπικο")

    staff_rows = _get_range(f"'{SHEET_STAFF}'!A:C")
    s_iter = staff_rows
    if staff_rows and str(staff_rows[0][0]).lower().strip() in ("key", "κλειδί"):
        s_iter = staff_rows[1:]
    for row in s_iter or []:
        if len(row) >= 2:
            key = str(row[0]).strip()
            label = str(row[1]).strip()
            spec = str(row[2]).strip() if len(row) > 2 else ""
            if key and label:
                snap.staff_rows.append((key, label, spec))

    svc_rows = _get_range(f"'{SHEET_SERVICES}'!A:B")
    if svc_rows and len(svc_rows[0]) > 0:
        h0 = str(svc_rows[0][0]).lower()
        if "name" in h0 or "υπηρεσ" in h0 or h0 in ("service", "υπηρεσία"):
            svc_rows = svc_rows[1:]
    lines: list[str] = []
    for row in svc_rows or []:
        if not row:
            continue
        name = str(row[0]).strip() if row[0] else ""
        if not name:
            continue
        if len(row) >= 2 and str(row[1]).strip():
            lines.append(f"- {name}: {str(row[1]).strip()}")
        else:
            lines.append(f"- {name}")
    snap.service_lines = lines

    if lines and not snap.services_list:
        snap.services_list = "\n".join(lines)

    if snap.staff_rows and not snap.staff_list:
        parts = []
        for key, label, spec in snap.staff_rows:
            if spec:
                parts.append(f"- {label} ({key}): {spec}")
            else:
                parts.append(f"- {label} ({key})")
        snap.staff_list = "\n".join(parts)

    return snap


def _credentials_from_settings(settings: Settings) -> Any | None:
    raw = (settings.google_service_account_json or "").strip()
    if not raw:
        return None
    try:
        from google.oauth2 import service_account

        if raw.startswith("{"):
            info = json.loads(raw)
        else:
            with open(raw, encoding="utf-8") as f:
                info = json.load(f)
        return service_account.Credentials.from_service_account_info(info, scopes=_SCOPES)
    except Exception:
        logger.exception("Google service account credentials")
        return None


def _fetch_spreadsheet_values(settings: Settings) -> SheetSnapshot:
    snap = SheetSnapshot()
    sheet_id = (settings.google_sheet_id or "").strip()
    if not sheet_id:
        return snap
    creds = _credentials_from_settings(settings)
    if not creds:
        logger.warning("GOOGLE_SHEET_ID ορίστηκε χωρίς έγκυρο GOOGLE_SERVICE_ACCOUNT_JSON")
        return snap

    try:
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError

        service = build("sheets", "v4", credentials=creds, cache_discovery=False)

        def _get_range(range_a1: str) -> list[list[Any]]:
            try:
                result = (
                    service.spreadsheets()
                    .values()
                    .get(spreadsheetId=sheet_id, range=range_a1)
                    .execute()
                )
            except HttpError as e:
                logger.info("Sheets range %s: %s", range_a1, e.status_code)
                return []
            vals = result.get("values") or []
            return vals if isinstance(vals, list) else []

        probe = _get_range(f"'{SHEET_BUSINESS_INFO}'!A1:C1")
        is_modern = (
            probe
            and len(probe[0]) > 0
            and str(probe[0][0]).lower().strip() == "business_name"
        )
        if is_modern:
            return _parse_modern_layout(_get_range, snap)
        return _parse_legacy_layout(_get_range, snap)
    except Exception:
        logger.exception("Google Sheets fetch failed")
        return SheetSnapshot()


def load_sheets_snapshot(settings: Settings | None = None) -> SheetSnapshot:
    """Φόρτωση από API (χωρίς cache — για tests ή ανανέωση)."""
    s = settings or get_settings()
    return _fetch_spreadsheet_values(s)


def get_cached_snapshot(settings: Settings | None = None) -> SheetSnapshot:
    """Επιστρέφει snapshot με TTL 30 λεπτά."""
    global _cache
    s = settings or get_settings()
    now = time.monotonic()
    if _cache is not None and (now - _cache[0]) < SHEETS_CACHE_TTL_SEC:
        return _cache[1]
    snap = load_sheets_snapshot(s)
    _cache = (now, snap)
    return snap


def invalidate_sheets_cache() -> None:
    global _cache
    _cache = None


async def warm_sheets_cache() -> None:
    """Προφόρτωση cache (π.χ. startup)."""
    import asyncio

    await asyncio.to_thread(get_cached_snapshot, get_settings())


def get_sheet_context(settings: Settings | None = None) -> SheetContext:
    snap = get_cached_snapshot(settings)
    return SheetContext(
        business_name=snap.business_name,
        services_list=snap.services_list,
        staff_list=snap.staff_list,
        working_hours=snap.working_hours,
        faq_list=snap.faq_list,
        tone=snap.tone,
    )


def get_business_info(settings: Settings | None = None) -> dict[str, str]:
    snap = get_cached_snapshot(settings)
    out = dict(snap.extra_config)
    out.setdefault("business_name", snap.business_name)
    out.setdefault("business_name_el", snap.business_name_el)
    out.setdefault("admin_phones", snap.admin_phones)
    out.setdefault("business_whatsapp_phone_display", snap.business_whatsapp_phone_display)
    if snap.admin_whatsapp_map:
        try:
            out.setdefault("admin_whatsapp_map", json.dumps(snap.admin_whatsapp_map, ensure_ascii=False))
        except Exception:
            pass
    out.setdefault("working_hours", snap.working_hours)
    return out


def get_services(settings: Settings | None = None) -> str:
    snap = get_cached_snapshot(settings)
    if snap.services_list:
        return snap.services_list
    if snap.service_lines:
        return "\n".join(snap.service_lines)
    return ""


def get_staff(settings: Settings | None = None) -> list[tuple[str, str, str]]:
    """Επιστρέφει (key, label, specialty) αν υπάρχει φύλλο Staff."""
    return list(get_cached_snapshot(settings).staff_rows)


def get_working_hours(settings: Settings | None = None) -> str:
    return get_cached_snapshot(settings).working_hours


def get_faq(settings: Settings | None = None) -> str:
    return get_cached_snapshot(settings).faq_list


def get_bot_settings(settings: Settings | None = None) -> dict[str, str]:
    snap = get_cached_snapshot(settings)
    return {
        "tone": snap.tone,
        **{k: v for k, v in snap.extra_config.items()},
    }
