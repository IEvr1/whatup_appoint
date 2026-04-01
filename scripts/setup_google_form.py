#!/usr/bin/env python3
"""
Δημιουργία Google Form onboarding ευθυγραμμισμένο με τα φύλλα του setup_google_sheet.py.

Τα ονόματα ερωτήσεων (τίτλοι) είναι τεχνικά κλειδιά (π.χ. business_name, staff_1_name) ώστε
η καρτέλα απαντήσεων στο Sheets να είναι ευανάγνωστη μετά τη σύνδεση από το UI.

Χρήση:
  python scripts/setup_google_form.py --business "Glamour Hair Salon" --sheet-id <SPREADSHEET_ID>
  python scripts/setup_google_form.py --business "Salon" --sheet-id xxx --share-with owner@gmail.com

Η σύνδεση απαντήσεων με υπάρχον spreadsheet γίνεται από το Google Forms UI (το API δεν το υποστηρίζει).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
_ROOT = _SCRIPTS.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from google_setup_common import (  # noqa: E402
    ensure_utf8_stdio,
    is_drive_storage_quota_error,
    load_service_account_credentials,
    print_google_api_403_help,
    print_google_http_error_body,
    share_drive_file,
)


def _text_q(title: str, *, paragraph: bool = False, required: bool = False) -> dict:
    return {
        "title": title,
        "questionItem": {
            "question": {
                "required": required,
                "textQuestion": {"paragraph": paragraph},
            }
        },
    }


def _text_header(title: str, description: str = "") -> dict:
    item: dict = {"title": title, "textItem": {}}
    if description:
        item["description"] = description
    return item


def _page_break(title: str, description: str = "") -> dict:
    item: dict = {"title": title, "pageBreakItem": {}}
    if description:
        item["description"] = description
    return item


def build_form_requests() -> list[dict]:
    """Σειρά createItem requests (ίδια λογική πεδία με τα φύλλα Business_Info, Working_Hours, ...)."""
    req: list[dict] = []

    def add(item: dict) -> None:
        idx = len(req)
        req.append({"createItem": {"item": item, "location": {"index": idx}}})

    add(
        _text_header(
            "Τμήμα 1 — Στοιχεία Επιχείρησης",
            "Αντιστοιχεί στο φύλλο Business_Info (στήλες business_name … description).",
        )
    )
    for key, hint in [
        ("business_name", "Επωνυμία επιχείρησης"),
        ("address", "Διεύθυνση"),
        ("phone", "Τηλέφωνο"),
        ("email", "Email"),
        ("whatsapp", "WhatsApp (εμφάνιση / αριθμός)"),
        ("description", "Σύντομη περιγραφή"),
    ]:
        add(_text_q(f"{key} — {hint}", paragraph=(key == "description")))

    add(_page_break("Τμήμα 2 — Ώρες Λειτουργίας", "Μία τιμή ανά μέρα (φύλλο Working_Hours)."))
    for day in (
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    ):
        add(_text_q(f"{day} — ώρες (π.χ. 09:00-19:00 ή Κλειστά)"))

    add(_page_break("Τμήμα 3 — Προσωπικό", "Έως 3 υπάλληλοι → φύλλο Staff."))
    for i in (1, 2, 3):
        add(_text_q(f"staff_{i}_name — Όνομα υπαλλήλου {i}"))
        add(_text_q(f"staff_{i}_specialty — Ειδικότητα {i}"))
        add(_text_q(f"staff_{i}_working_days — Ημέρες {i} (π.χ. Mon-Sat)"))
        add(_text_q(f"staff_{i}_event_type_id — Cal.com event type ID {i}"))
        add(_text_q(f"staff_{i}_schedule_id — Cal.com schedule ID {i}"))

    add(_page_break("Τμήμα 4 — Υπηρεσίες", "Έως 8 υπηρεσίες → φύλλο Services."))
    for i in range(1, 9):
        add(_text_q(f"service_{i}_name — Όνομα υπηρεσίας {i}"))
        add(_text_q(f"service_{i}_description — Περιγραφή {i}", paragraph=True))
        add(_text_q(f"service_{i}_duration — Διάρκεια λεπτά {i}"))
        add(_text_q(f"service_{i}_price_from — Τιμή από € {i}"))
        add(_text_q(f"service_{i}_price_to — Τιμή έως € {i}"))
        add(_text_q(f"service_{i}_emoji — Emoji {i} (π.χ. ✂️)"))

    add(_page_break("Τμήμα 5 — FAQ", "Έως 10 ζεύγη → φύλλο FAQ."))
    for i in range(1, 11):
        add(_text_q(f"faq_{i}_question — Ερώτηση {i}", paragraph=True))
        add(_text_q(f"faq_{i}_answer — Απάντηση {i}", paragraph=True))

    add(_page_break("Τμήμα 6 — Ρυθμίσεις Bot", "Φύλλο Bot_Settings (setting/value)."))
    add(_text_q("tone — Τόνος (π.χ. friendly)"))
    add(_text_q("language — Γλώσσα (π.χ. greek)"))
    add(_text_q("admin_phones — Τηλέφωνα διαχειριστών (κόμμα)"))
    add(_text_q("cache_minutes — Λεπτά cache (π.χ. 30)"))

    return req


def main() -> None:
    ensure_utf8_stdio()
    p = argparse.ArgumentParser(
        description="Create WhatupAssist onboarding Google Form (aligned with setup_google_sheet tabs)."
    )
    p.add_argument("--business", required=True, help="Business name (form title)")
    p.add_argument("--sheet-id", required=True, help="Spreadsheet ID from setup_google_sheet.py")
    p.add_argument(
        "--share-with",
        default=os.environ.get("GOOGLE_SETUP_SHARE_EMAIL", "").strip() or None,
        help="Optional email for writer access (open form editor + link responses to sheet)",
    )
    args = p.parse_args()
    business = args.business.strip()
    sheet_id = args.sheet_id.strip()
    if not business or not sheet_id:
        raise SystemExit("Empty --business or --sheet-id")

    creds, info = load_service_account_credentials()
    sa_email = info.get("client_email", "")

    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    forms = build("forms", "v1", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)

    form_title = f"{business} - WhatupAssist Onboarding"
    try:
        created = forms.forms().create(body={"info": {"title": form_title}}, unpublished=False).execute()
        form_id = created["formId"]

        requests = build_form_requests()
        # Διόρθωση δεικτών: κάθε νέο item στο τέλος της τρέχουσας λίστας
        for i, r in enumerate(requests):
            r["createItem"]["location"]["index"] = i

        forms.forms().batchUpdate(
            formId=form_id,
            body={"includeFormInResponse": True, "requests": requests},
        ).execute()

        final = forms.forms().get(formId=form_id).execute()
    except HttpError as e:
        if getattr(e.resp, "status", None) == 403:
            print_google_http_error_body(e)
            if not is_drive_storage_quota_error(e):
                print_google_api_403_help(info.get("project_id", ""), include_forms_api=True)
        raise SystemExit(1) from e
    responder = final.get("responderUri") or f"https://docs.google.com/forms/d/{form_id}/viewform"
    edit_url = f"https://docs.google.com/forms/d/{form_id}/edit"
    sheet_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"

    if args.share_with:
        share_drive_file(drive, form_id, args.share_with)

    print()
    print("=== WhatupAssist — Google Form δημιουργήθηκε ===")
    print(f"Τίτλος:        {form_title}")
    print(f"Form ID:       {form_id}")
    print(f"URL απάντησης: {responder}")
    print(f"URL επεξεργασίας: {edit_url}")
    print()
    print(f"Target Sheet ID: {sheet_id}")
    print(f"Sheet URL:       {sheet_url}")
    print()
    print(f"Service account: {sa_email or '(άγνωστο)'}")
    if args.share_with:
        print(f"Κοινοποιήθηκε (writer) σε: {args.share_with}")
    print()
    print("Σύνδεση απαντήσεων με το Sheet (υποχρεωτικά από το UI — δεν υποστηρίζεται από το API):")
    print("  1) Ανοίξτε το «URL επεξεργασίας» με λογαριασμό που έχει Editor στη φόρμα και στο spreadsheet.")
    print("  2) Καρτέλα «Απαντήσεις» → εικονίδιο φύλλου Google / «Σύνδεση με υπολογιστικό φύλλο».")
    print("  3) Επιλέξτε «Επιλογή υπάρχοντος υπολογιστικού φύλλου» και το spreadsheet παραπάνω.")
    print("     Θα προστεθεί νέο φύλλο (π.χ. «Απαντήσεις φόρμας») με στήλες = τίτλοι ερωτήσεων.")
    print()
    print("Μετά την υποβολή από πελάτη: αντιγράψτε τιμές από τη γραμμή απαντήσεων στα φύλλα")
    print("Business_Info, Working_Hours, Staff, Services, FAQ, Bot_Settings (δομή 1:1 με setup_google_sheet).")
    print()


if __name__ == "__main__":
    main()
