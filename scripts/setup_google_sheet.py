#!/usr/bin/env python3
"""
Μία φορά ανά νέο πελάτη: δημιουργεί Google Spreadsheet με 6 φύλλα + παράδειγμα δεδομένων.

Χρήση:
  python scripts/setup_google_sheet.py --business "Glamour Hair Salon"
  python scripts/setup_google_sheet.py --business "Salon" --drive-parent-folder-id FOLDER_ID

Αν οριστεί --drive-parent-folder-id (ή GOOGLE_SETUP_DRIVE_FOLDER_ID στο .env), το αρχείο
δημιουργείται ΑΠΕΥΘΕΙΑΣ μέσα σε αυτόν τον φάκελο (Drive API files.create + parents).
Κοινοποιήστε τον φάκελο στο service account (client_email στο JSON) ως Editor.

Χωρίς φάκελο: χρησιμοποιείται spreadsheets.create στο Drive του service account.

Απαιτεί: GOOGLE_SERVICE_ACCOUNT_JSON, APIs: Sheets + Drive (στο GCP project).
"""

from __future__ import annotations

import argparse
import os

# isort: off
from google_setup_common import (  # noqa: E402
    create_spreadsheet_in_drive_folder,
    ensure_utf8_stdio,
    is_drive_storage_quota_error,
    load_service_account_credentials,
    print_google_api_403_help,
    print_google_http_error_body,
    share_drive_file,
)

from app.google_sheet_layout import (  # noqa: E402
    ALL_SHEET_TABS,
    initial_bot_settings_rows,
    initial_business_info_rows,
    initial_faq_rows,
    initial_services_rows,
    initial_staff_rows,
    initial_working_hours_rows,
    spreadsheet_title,
)


def main() -> None:
    ensure_utf8_stdio()
    p = argparse.ArgumentParser(
        description="Create WhatupAssist client Google Spreadsheet (six tabs + sample rows)."
    )
    p.add_argument("--business", required=True, help="Business name (used in spreadsheet title)")
    p.add_argument(
        "--share-with",
        default=os.environ.get("GOOGLE_SETUP_SHARE_EMAIL", "").strip() or None,
        help="Optional Google account email to grant writer (for linking Forms in UI)",
    )
    p.add_argument(
        "--drive-parent-folder-id",
        default=os.environ.get("GOOGLE_SETUP_DRIVE_FOLDER_ID", "").strip() or None,
        help=(
            "Drive folder ID (from URL .../folders/FOLDER_ID). "
            "File is created inside this folder via Drive API. Share folder with SA as Editor."
        ),
    )
    args = p.parse_args()
    business = args.business.strip()
    if not business:
        raise SystemExit("Empty --business")

    creds, info = load_service_account_credentials()
    sa_email = info.get("client_email", "")

    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)

    title = spreadsheet_title(business)
    folder_id = (args.drive_parent_folder_id or "").strip()

    if folder_id and sa_email:
        print(
            "Δημιουργία μέσα στον φάκελο Drive — ο φάκελος πρέπει να είναι κοινός με το service account "
            f"ως Editor:\n  {sa_email}\n",
            flush=True,
        )

    try:
        if folder_id:
            spreadsheet_id, sheet_id_by_title = create_spreadsheet_in_drive_folder(
                drive,
                sheets,
                title=title,
                folder_id=folder_id,
                sheet_tab_names=ALL_SHEET_TABS,
            )
        else:
            body = {
                "properties": {"title": title},
                "sheets": [{"properties": {"title": name}} for name in ALL_SHEET_TABS],
            }
            created = sheets.spreadsheets().create(body=body).execute()
            spreadsheet_id = created["spreadsheetId"]
            sheet_id_by_title = {
                s["properties"]["title"]: s["properties"]["sheetId"]
                for s in created.get("sheets", [])
            }

        def _values(tab: str, rows: list[list[str]]) -> dict:
            return {"range": f"'{tab}'!A1", "values": rows}

        data = [
            _values(ALL_SHEET_TABS[0], initial_business_info_rows(business)),
            _values(ALL_SHEET_TABS[1], initial_working_hours_rows()),
            _values(ALL_SHEET_TABS[2], initial_staff_rows()),
            _values(ALL_SHEET_TABS[3], initial_services_rows()),
            _values(ALL_SHEET_TABS[4], initial_faq_rows()),
            _values(ALL_SHEET_TABS[5], initial_bot_settings_rows()),
        ]
        sheets.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": data},
        ).execute()

        requests = []
        for tab in ALL_SHEET_TABS:
            sid = sheet_id_by_title.get(tab)
            if sid is not None:
                requests.append(
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": sid,
                                "gridProperties": {"frozenRowCount": 1},
                            },
                            "fields": "gridProperties.frozenRowCount",
                        }
                    }
                )
        if requests:
            sheets.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()
    except HttpError as e:
        if getattr(e.resp, "status", None) == 403:
            print_google_http_error_body(e)
            if not is_drive_storage_quota_error(e):
                print_google_api_403_help(info.get("project_id", ""), include_forms_api=False)
        raise SystemExit(1) from e

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    print()
    print("=== WhatupAssist — Spreadsheet δημιουργήθηκε ===")
    print(f"Τίτλος:     {title}")
    print(f"Sheet ID:   {spreadsheet_id}")
    print(f"URL:        {url}")
    if folder_id:
        print(f"Φάκελος:    {folder_id} (δημιουργία μέσα στον φάκελο μέσω Drive API)")
    print()
    print(f"Service account (για .env): {sa_email or '(άγνωστο)'}")
    if sa_email:
        print("Το bot διαβάζει το Sheet με το ίδιο JSON (ιδιοκτήτης αρχείου = service account).")
    if args.share_with:
        share_drive_file(drive, spreadsheet_id, args.share_with)
        print(f"Κοινοποιήθηκε (writer) σε: {args.share_with}")
    print()
    print("Επόμενα βήματα:")
    print(f"  1) Βάλτε στο .env: GOOGLE_SHEET_ID={spreadsheet_id}")
    print("  2) Συμπληρώστε Cal.com event_type_id / schedule_id στο φύλλο Staff, admin_phones στο Bot_Settings")
    print("  3) (Προαιρετικό) Φόρμα onboarding:")
    print(
        f'     python scripts/setup_google_form.py --business "{business}" '
        f"--sheet-id {spreadsheet_id}"
        + (f' --share-with "{args.share_with}"' if args.share_with else "")
    )
    print()


if __name__ == "__main__":
    main()
