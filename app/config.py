import json
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from unidecode import unidecode


def _comma_separated_phone_digits(raw: str | None) -> set[str]:
    s = (raw or "").strip()
    if not s:
        return set()
    out: set[str] = set()
    for part in s.split(","):
        d = "".join(c for c in part if c.isdigit())
        if d:
            out.add(d)
    return out


def _ascii_alnum_twilio_sender(source: str, max_len: int = 11) -> str:
    """
    Twilio Alphanumeric Sender ID: μόνο A–Z, a–z, 0–9, έως 11 χαρακτήρες.
    Ελληνικά/Unicode → λατινικοί χαρακτήρες (unidecode), μετά αφαίρεση μη-ASCII.
    """
    if not source or not str(source).strip():
        return ""
    t = unidecode(str(source).strip())
    only = "".join(c for c in t if c.isascii() and c.isalnum())
    if len(only) > max_len:
        only = only[:max_len]
    return only


def _parse_whatsapp_map_json(raw: str | None) -> dict[str, str]:
    if not raw or not str(raw).strip():
        return {}
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            return {}
        return {str(k).strip(): str(v).strip() for k, v in d.items() if str(k).strip() and str(v).strip()}
    except (json.JSONDecodeError, TypeError):
        return {}


class Settings(BaseSettings):
    """Ρυθμίσεις από μεταβλητές περιβάλλοντος."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: str = Field(..., alias="OPENAI_API_KEY")
    calcom_api_key: str = Field(..., alias="CALCOM_API_KEY")
    calcom_event_type_id_1: int = Field(..., alias="CALCOM_EVENT_TYPE_ID_1")
    calcom_event_type_id_2: int = Field(..., alias="CALCOM_EVENT_TYPE_ID_2")
    calcom_event_type_id_3: int = Field(..., alias="CALCOM_EVENT_TYPE_ID_3")

    timezone: str = Field(default="Asia/Nicosia", alias="TIMEZONE")
    debug: bool = Field(default=False, alias="DEBUG")
    openai_model: str = Field(default="gpt-4o", alias="OPENAI_MODEL")

    # Προαιρετικό email για Cal.com όταν χρειάζεται placeholder
    default_booking_email: str | None = Field(default=None, alias="DEFAULT_BOOKING_EMAIL")

    # Προαιρετικό JSON αντικείμενο slug→τιμή για υποχρεωτικά booking fields του event type στο Cal.com
    # (π.χ. {"notes": "..."}) — συγχωνεύεται· ο τίτλος κράτησης (Προσωπικό - Υπηρεσία - Τηλ) γράφεται μετά
    calcom_booking_fields_responses_json: str | None = Field(
        default=None,
        alias="CALCOM_BOOKING_FIELDS_RESPONSES_JSON",
    )
    # Slug του πεδίου «τίτλος / τι είναι αυτό το ραντεβού» στο event type (συχνά "title" ή "what_is_this_meeting_about")
    calcom_booking_title_field_slug: str = Field(default="title", alias="CALCOM_BOOKING_TITLE_FIELD_SLUG")
    # Προαιρετικό δεύτερο slug με την ίδια τιμή (αν το Cal ζητά και τα δύο)
    calcom_booking_title_field_slug_alt: str | None = Field(default=None, alias="CALCOM_BOOKING_TITLE_FIELD_SLUG_ALT")

    # WhatsApp Cloud API (Meta) - για direct integration χωρίς Manychat
    whatsapp_access_token: str | None = Field(default=None, alias="WHATSAPP_ACCESS_TOKEN")
    whatsapp_phone_number_id: str | None = Field(default=None, alias="WHATSAPP_PHONE_NUMBER_ID")
    whatsapp_verify_token: str | None = Field(default=None, alias="WHATSAPP_VERIFY_TOKEN")
    whatsapp_app_secret: str | None = Field(default=None, alias="WHATSAPP_APP_SECRET")
    whatsapp_graph_api_version: str = Field(default="v22.0", alias="WHATSAPP_GRAPH_API_VERSION")
    whatsapp_api_base_url: str = Field(default="https://graph.facebook.com", alias="WHATSAPP_API_BASE_URL")
    # Μόνο για τοπικό τεστ με ngrok: αν δεν έχετε ορίσει WHATSAPP_APP_SECRET, επιτρέπει POST χωρίς έλεγχο υπογραφής (επικίνδυνο σε παραγωγή).
    meta_webhook_skip_signature_verify: bool = Field(
        default=False,
        alias="META_WEBHOOK_SKIP_SIGNATURE_VERIFY",
    )

    # Κουμπιά υπηρεσιών (σειρά = CALCOM_EVENT_TYPE_ID_1..3). JSON πίνακας 3 συμβολοσειρών· αλλιώς ενσωματωμένα defaults.
    whatsapp_service_button_labels_json: str | None = Field(
        default=None,
        alias="WHATSAPP_SERVICE_BUTTON_LABELS_JSON",
    )
    # Προσωπικό για λίστα WhatsApp: JSON [{"key":"maria","label":"Μαρία"}, ...]
    whatsapp_staff_options_json: str | None = Field(
        default=None,
        alias="WHATSAPP_STAFF_OPTIONS_JSON",
    )
    # Προαιρετικό slug Cal.com booking field για το όνομα στυλίστα (τιμή από επιλογή πελάτη)
    calcom_staff_field_slug: str | None = Field(default=None, alias="CALCOM_STAFF_FIELD_SLUG")

    # Admin: τηλέφωνα (κόμμα)· προαιρετικά και στο Google Sheet Config (κλειδί admin_phones). Ένωση env + Sheet.
    admin_phones: str | None = Field(default=None, alias="ADMIN_PHONES")
    # JSON map staff_key → schedule id (Cal.com) για «κλείσε [ημερομηνία]» — ίδια keys με WHATSAPP_STAFF_OPTIONS_JSON
    calcom_staff_schedule_ids_json: str | None = Field(default=None, alias="CALCOM_STAFF_SCHEDULE_IDS_JSON")

    # SMS υπενθυμίσεις (Twilio) — προαιρετικό
    reminder_sms_enabled: bool = Field(default=False, alias="REMINDER_SMS_ENABLED")
    twilio_account_sid: str | None = Field(default=None, alias="TWILIO_ACCOUNT_SID")
    twilio_auth_token: str | None = Field(default=None, alias="TWILIO_AUTH_TOKEN")
    twilio_phone_number: str | None = Field(default=None, alias="TWILIO_PHONE_NUMBER")
    # Alphanumeric Sender ID (1–11 χαρακτήρες A–Z, a–z, 0–9). Αν οριστεί έγκυρα, χρησιμοποιείται ως From αντί για TWILIO_PHONE_NUMBER.
    # Προαιρετικό· αν λείπει, χρησιμοποιείται δυναμικά το όνομα επιχείρησης (ASCII alnum, max 11)
    twilio_alphanumeric_sender: str | None = Field(default=None, alias="TWILIO_ALPHANUMERIC_SENDER")
    business_name_el: str | None = Field(default=None, alias="BUSINESS_NAME_EL")
    business_whatsapp_phone_display: str | None = Field(default=None, alias="BUSINESS_WHATSAPP_PHONE_DISPLAY")
    admin_whatsapp_map_json: str | None = Field(default=None, alias="ADMIN_WHATSAPP_MAP_JSON")
    reminder_db_path: str = Field(default="data/reminders.db", alias="REMINDER_DB_PATH")
    default_sms_country_code: str = Field(default="+357", alias="DEFAULT_SMS_COUNTRY_CODE")

    # Google Sheets — δυναμική ρύθμιση επιχείρησης (προαιρετικό)
    google_sheet_id: str | None = Field(default=None, alias="GOOGLE_SHEET_ID")
    # Διαδρομή αρχείου JSON service account ή raw JSON (ξεκινά με "{")
    google_service_account_json: str | None = Field(default=None, alias="GOOGLE_SERVICE_ACCOUNT_JSON")

    def list_event_type_ids(self) -> list[int]:
        """Τα event types που εκτίθενται στο bot (ρυθμίζονται στο .env, μεταδεδομένα από Cal.com)."""
        return [
            self.calcom_event_type_id_1,
            self.calcom_event_type_id_2,
            self.calcom_event_type_id_3,
        ]

    def whatsapp_service_button_labels(self) -> list[str]:
        default = ["✂️ Κούρεμα", "🎨 Βαφή", "💇 Χτένισμα"]
        raw = self.whatsapp_service_button_labels_json
        if not raw:
            return default
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and len(parsed) >= 3:
                return [str(parsed[i]) for i in range(3)]
        except (json.JSONDecodeError, TypeError, IndexError):
            pass
        return default

    def effective_twilio_alphanumeric_sender(self) -> str | None:
        """
        Alphanumeric From για Twilio: TWILIO_ALPHANUMERIC_SENDER (μετά unidecode + μόνο ASCII alnum),
        αλλιώς αυτόματα από effective_business_name_el() (όνομα επιχείρησης env/Sheets).
        """
        raw = (self.twilio_alphanumeric_sender or "").strip()
        if raw:
            only = _ascii_alnum_twilio_sender(raw)
            if only:
                return only
        biz = self.effective_business_name_el()
        only = _ascii_alnum_twilio_sender(biz)
        return only if only else None

    def twilio_from_for_sms(self) -> str | None:
        """
        Αποστολέας Twilio: Alphanumeric Sender ID (ρυθμίσεις ή δυναμικό όνομα επιχείρησης), αλλιώς E.164.
        """
        alpha = self.effective_twilio_alphanumeric_sender()
        if alpha:
            return alpha
        phone = (self.twilio_phone_number or "").strip()
        return phone or None

    def reminder_sms_ready(self) -> bool:
        """Έλεγχος ότι οι ρυθμίσεις Twilio και το κείμενο επιχείρησης είναι πλήρεις."""
        if not self.reminder_sms_enabled:
            return False
        if not ((self.twilio_account_sid or "").strip() and (self.twilio_auth_token or "").strip()):
            return False
        if not self.twilio_from_for_sms():
            return False
        if not (self.effective_business_name_el() or "").strip() or not (
            self.effective_business_whatsapp_phone_display() or ""
        ).strip():
            return False
        return True

    def effective_business_name_el(self) -> str:
        """
        Όνομα για SMS υπενθυμίσεων: BUSINESS_NAME_EL (env) αν οριστεί, αλλιώς business_name_el ή business_name από Google Sheets.
        """
        env = (self.business_name_el or "").strip()
        if env:
            return env
        from app.sheets import get_cached_snapshot

        snap = get_cached_snapshot(self)
        sheet_el = (snap.business_name_el or "").strip()
        if sheet_el:
            return sheet_el
        return (snap.business_name or "").strip()

    def effective_business_whatsapp_phone_display(self) -> str:
        """
        Προεπιλογή WhatsApp (+357...): BUSINESS_WHATSAPP_PHONE_DISPLAY (env), αλλιώς Config Sheet business_whatsapp_phone_display.
        """
        env = (self.business_whatsapp_phone_display or "").strip()
        if env:
            return env
        from app.sheets import get_cached_snapshot

        return (get_cached_snapshot(self).business_whatsapp_phone_display or "").strip()

    def admin_whatsapp_map_merged(self) -> dict[str, str]:
        """Ένωση χάρτη admin→WhatsApp: Sheet (admin_whatsapp_map) + ADMIN_WHATSAPP_MAP_JSON (env υπερισχύει κλειδιών)."""
        from app.sheets import get_cached_snapshot

        snap = get_cached_snapshot(self)
        out: dict[str, str] = dict(snap.admin_whatsapp_map)
        env_map = _parse_whatsapp_map_json(self.admin_whatsapp_map_json)
        out.update(env_map)
        return out

    def effective_whatsapp_for_admin_phone(self, phone_key: str) -> str:
        """
        WhatsApp για εμφάνιση όταν το στέλνει συγκεκριμένος admin (μηνύματα SMS μαζικής ακύρωσης).
        Αν υπάρχει στο χάρτη admin→WhatsApp, χρησιμοποιείται· αλλιώς η προεπιλογή effective_business_whatsapp_phone_display().
        """
        digits = "".join(c for c in phone_key if c.isdigit())
        if not digits:
            return self.effective_business_whatsapp_phone_display()
        m = self.admin_whatsapp_map_merged()
        by_d: dict[str, str] = {}
        for k, v in m.items():
            kd = "".join(c for c in str(k) if c.isdigit())
            if kd and v:
                by_d[kd] = v.strip()
        if digits in by_d:
            return by_d[digits]
        for kd, v in by_d.items():
            if len(digits) >= 9 and len(kd) >= 9 and (digits[-9:] == kd[-9:] or digits.endswith(kd) or kd.endswith(digits)):
                return v
        return self.effective_business_whatsapp_phone_display()

    def admin_phone_digits_set(self) -> set[str]:
        """Ψηφία από ADMIN_PHONES (env) + admin_phones από Google Sheet Config (ένωση)."""
        out = _comma_separated_phone_digits(self.admin_phones)
        from app.sheets import get_cached_snapshot

        snap = get_cached_snapshot(self)
        out |= _comma_separated_phone_digits(snap.admin_phones)
        return out

    def calcom_staff_schedule_ids(self) -> dict[str, int]:
        raw = (self.calcom_staff_schedule_ids_json or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in parsed.items():
            sk = str(k).strip()
            if not sk:
                continue
            try:
                out[sk] = int(v)
            except (TypeError, ValueError):
                continue
        return out

    def twilio_core_configured(self) -> bool:
        """Twilio SID + token + From — για αποστολή SMS (χωρίς να απαιτείται REMINDER_SMS_ENABLED)."""
        if not ((self.twilio_account_sid or "").strip() and (self.twilio_auth_token or "").strip()):
            return False
        return self.twilio_from_for_sms() is not None


@lru_cache
def get_settings() -> Settings:
    return Settings()
