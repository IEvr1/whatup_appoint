"""
Κοινή διάταξη Google Sheet για WhatupAssist (onboarding + ανάγνωση runtime).

Χρησιμοποιείται από scripts/setup_google_sheet.py και app/sheets.py.
"""

from __future__ import annotations

# Ονόματα φύλλων (σταθερά — συμφωνούν με τα setup scripts)
SHEET_BUSINESS_INFO = "Business_Info"
SHEET_WORKING_HOURS = "Working_Hours"
SHEET_STAFF = "Staff"
SHEET_SERVICES = "Services"
SHEET_FAQ = "FAQ"
SHEET_BOT_SETTINGS = "Bot_Settings"

# Legacy (παλιά μονοφύλλα Config / Staff / Services)
SHEET_CONFIG_LEGACY = "Config"

ALL_SHEET_TABS = (
    SHEET_BUSINESS_INFO,
    SHEET_WORKING_HOURS,
    SHEET_STAFF,
    SHEET_SERVICES,
    SHEET_FAQ,
    SHEET_BOT_SETTINGS,
)


def spreadsheet_title(business_name: str) -> str:
    return f"{business_name.strip()} - WhatupAssist Config"


def initial_business_info_rows(business_name: str) -> list[list[str]]:
    return [
        ["business_name", "address", "phone", "email", "whatsapp", "description"],
        [
            business_name.strip(),
            "",
            "",
            "",
            "",
            "Περιγραφή επιχείρησης",
        ],
    ]


def initial_working_hours_rows() -> list[list[str]]:
    return [
        ["day", "hours"],
        ["monday", "09:00-19:00"],
        ["tuesday", "09:00-19:00"],
        ["wednesday", "09:00-19:00"],
        ["thursday", "09:00-19:00"],
        ["friday", "09:00-19:00"],
        ["saturday", "09:00-17:00"],
        ["sunday", "Κλειστά"],
    ]


def initial_staff_rows() -> list[list[str]]:
    return [
        ["name", "specialty", "working_days", "event_type_id", "schedule_id"],
        ["Μαρία", "Κομμώτρια", "Mon-Sat", "REPLACE_WITH_ID", "REPLACE_WITH_ID"],
    ]


def initial_services_rows() -> list[list[str]]:
    return [
        ["name", "description", "duration", "price_from", "price_to", "emoji"],
        ["Κούρεμα", "Κούρεμα και φορμάρισμα", "45", "15", "25", "✂️"],
        ["Βαφή/Highlights", "Βαφή και highlights", "120", "40", "80", "🎨"],
        ["Χτένισμα", "Χτένισμα και styling", "30", "20", "35", "💇"],
    ]


def initial_faq_rows() -> list[list[str]]:
    return [
        ["question", "answer"],
        ["Υπάρχει parking;", "Ναι υπάρχει δωρεάν parking"],
        ["Δέχεστε κάρτα;", "Ναι δεχόμαστε όλες τις κάρτες"],
        ["Πώς μπορώ να ακυρώσω;", "Στείλτε μας μήνυμα εδώ"],
    ]


def initial_bot_settings_rows() -> list[list[str]]:
    return [
        ["setting", "value"],
        ["tone", "friendly"],
        ["language", "greek"],
        ["admin_phones", "REPLACE_WITH_PHONE"],
        ["cache_minutes", "30"],
    ]
