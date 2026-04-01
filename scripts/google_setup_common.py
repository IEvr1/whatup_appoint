"""Κοινά για setup scripts: credentials από GOOGLE_SERVICE_ACCOUNT_JSON."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

# Ρίζα project στο sys.path για `import app`
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def ensure_utf8_stdio() -> None:
    """Windows cp1252: επιτρέπει ελληνικά/Unicode στα print των scripts."""
    if sys.platform != "win32":
        return
    import io

    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        buf = getattr(stream, "buffer", None) if stream else None
        if buf is None:
            continue
        enc = (getattr(stream, "encoding", None) or "").lower()
        if enc in ("utf-8", "utf8"):
            continue
        try:
            setattr(
                sys,
                name,
                io.TextIOWrapper(buf, encoding="utf-8", errors="replace", line_buffering=name == "stdout"),
            )
        except Exception:
            pass


def _load_project_dotenv() -> None:
    """Φόρτωση .env από τη ρίζα (τα standalone scripts δεν χρησιμοποιούν pydantic Settings)."""
    env_path = _ROOT / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_path, override=False)
    except ImportError:
        # Ελάχιστο fallback χωρίς python-dotenv (μόνο απλές γραμμές KEY=VALUE)
        try:
            text = env_path.read_text(encoding="utf-8")
        except OSError:
            return
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v

# Scopes: Sheets δημιουργία/εγγραφή, Drive κοινή χρήση, Forms δομή
SETUP_SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/forms.body",
)


def load_service_account_credentials(scopes: tuple[str, ...] = SETUP_SCOPES) -> tuple[Any, dict[str, Any]]:
    _load_project_dotenv()
    raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if not raw:
        raise SystemExit(
            "Set GOOGLE_SERVICE_ACCOUNT_JSON in .env or environment "
            "(path to .json file or inline JSON starting with {)."
        )
    try:
        from google.oauth2 import service_account

        if raw.startswith("{"):
            info = json.loads(raw)
        else:
            p = Path(raw)
            if not p.is_absolute():
                p = _ROOT / raw
            with open(p, encoding="utf-8") as f:
                info = json.load(f)
        creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
        return creds, info
    except Exception as e:
        raise SystemExit(f"Failed to load service account: {e}") from e


def is_drive_storage_quota_error(exc: Any) -> bool:
    """True αν η Google απαντά ότι γέμισε ο Drive χώρος."""
    raw = getattr(exc, "content", None) or b""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    low = (text + str(exc)).lower()
    return "storage quota" in low or ("quota" in low and "exceeded" in low)


def print_google_http_error_body(exc: Any) -> None:
    """Εκτυπώνει το σώμα σφάλματος της Google (JSON) αν υπάρχει — βοηθά για διάγνωση 403."""
    raw = getattr(exc, "content", None) or b""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    if not text.strip():
        return
    print("\n--- Google API error body (for debugging) ---", flush=True)
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            err = data.get("error", data)
            if isinstance(err, dict):
                if err.get("message"):
                    print(f"message: {err['message']}", flush=True)
                for d in (err.get("details") or [])[:5]:
                    print(f"detail: {d}", flush=True)
            else:
                print(text[:2000], flush=True)
        else:
            print(text[:2000], flush=True)
    except json.JSONDecodeError:
        print(text[:2000], flush=True)
    print("---\n", flush=True)
    low = text.lower()
    if "storage quota" in low or ("quota" in low and "exceeded" in low):
        print(
            "Drive storage hint: This is usually full Google Drive storage (often the Google account "
            "that owns the folder, or pooled quota). Free up space in Drive, empty Trash, or add "
            "storage. Service-account-owned files also use Drive quota.\n",
            flush=True,
        )


def print_google_api_403_help(project_id: str, *, include_forms_api: bool = False) -> None:
    """Εκτυπώνει οδηγίες όταν το Google επιστρέφει 403 (APIs / project)."""
    pid = (project_id or "").strip()
    q = f"?project={pid}" if pid else ""
    forms_line = ""
    if include_forms_api:
        forms_line = (
            "  * Google Forms API\n"
            f"     https://console.cloud.google.com/apis/library/forms.googleapis.com{q}\n"
        )
    billing = f"https://console.cloud.google.com/billing/linkedaccount?project={pid}" if pid else ""
    print(
        "\nGoogle API returned 403 Forbidden (caller does not have permission).\n"
        "Without --drive-parent-folder-id, spreadsheets.create puts the file in the service "
        "account's own Drive. A 403 there is usually disabled APIs / billing / org policy.\n"
        "With --drive-parent-folder-id, the file is created INSIDE that folder via Drive API "
        "(files.create + parents). Share the folder with the service account email as Editor; "
        "a 403 on that path usually means the folder is not shared with the SA.\n"
        "Common fixes - use the SAME GCP project as in the service account JSON (project_id):\n"
        "  1) Enable APIs (then wait ~1-2 min):\n"
        "  * Google Sheets API\n"
        f"     https://console.cloud.google.com/apis/library/sheets.googleapis.com{q}\n"
        "  * Google Drive API\n"
        f"     https://console.cloud.google.com/apis/library/drive.googleapis.com{q}\n"
        f"{forms_line}"
        "  2) APIs & Services -> Enabled APIs - confirm Sheets + Drive appear in the list.\n"
        f"  3) Link billing to this project if required (many orgs need it):\n"
        f"     {billing}\n"
        "  4) IAM -> Service Accounts -> your SA -> Keys: if a key has \"restrictions\", "
        "try a new key without IP/HTTP restrictions for testing.\n"
        "  5) Org policy / VPC-SC can block service accounts — ask a GCP admin.\n",
        flush=True,
    )


def create_spreadsheet_in_drive_folder(
    drive_svc: Any,
    sheets_svc: Any,
    *,
    title: str,
    folder_id: str,
    sheet_tab_names: Sequence[str],
) -> tuple[str, dict[str, int]]:
    """
    Δημιουργεί spreadsheet απευθείας μέσα στον φάκελο (Drive files.create + parents).
    Ο φάκελος πρέπει να έχει κοινοποιηθεί στο service account (Editor).
    """
    names = tuple(sheet_tab_names)
    if len(names) < 1:
        raise ValueError("sheet_tab_names must not be empty")

    file_meta: dict[str, Any] = {
        "name": title,
        "mimeType": "application/vnd.google-apps.spreadsheet",
        "parents": [folder_id.strip()],
    }
    created_file = (
        drive_svc.files()
        .create(body=file_meta, fields="id", supportsAllDrives=True)
        .execute()
    )
    spreadsheet_id = created_file["id"]

    meta = (
        sheets_svc.spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title)")
        .execute()
    )
    current = meta.get("sheets") or []
    if not current:
        raise RuntimeError("Drive created spreadsheet has no sheets")

    requests: list[dict[str, Any]] = []
    first_sid = current[0]["properties"]["sheetId"]
    requests.append(
        {
            "updateSheetProperties": {
                "properties": {"sheetId": first_sid, "title": names[0]},
                "fields": "title",
            }
        }
    )
    for name in names[1:]:
        requests.append({"addSheet": {"properties": {"title": name}}})

    sheets_svc.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id, body={"requests": requests}
    ).execute()

    meta2 = (
        sheets_svc.spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title)")
        .execute()
    )
    sheet_id_by_title: dict[str, int] = {}
    for s in meta2.get("sheets", []):
        props = s.get("properties") or {}
        t = props.get("title")
        sid = props.get("sheetId")
        if t is not None and sid is not None:
            sheet_id_by_title[str(t)] = int(sid)
    return spreadsheet_id, sheet_id_by_title


def move_drive_file_to_folder(drive_svc: Any, file_id: str, folder_id: str) -> None:
    """
    Μετακινεί ένα Drive αρχείο κάτω από φάκελο (μετά τη δημιουργία).
    Ο φάκελος πρέπει να έχει κοινοποιηθεί στο service account (Editor / Content manager).
    """
    meta = (
        drive_svc.files()
        .get(fileId=file_id, fields="parents", supportsAllDrives=True)
        .execute()
    )
    parents = meta.get("parents") or []
    if not parents:
        raise RuntimeError("Drive file has no parents; cannot move.")
    remove = ",".join(parents)
    drive_svc.files().update(
        fileId=file_id,
        addParents=folder_id.strip(),
        removeParents=remove,
        fields="id,name,parents",
        supportsAllDrives=True,
    ).execute()


def share_drive_file(drive_svc: Any, file_id: str, email: str, role: str = "writer") -> None:
    """Προσθήκη permission (idempotent αν υπάρχει ήδη)."""
    body = {"type": "user", "role": role, "emailAddress": email.strip()}
    try:
        drive_svc.permissions().create(
            fileId=file_id, body=body, sendNotificationEmail=False
        ).execute()
    except Exception as e:
        err = str(e).lower()
        if "already exists" in err or "duplicate" in err or "409" in err:
            return
        raise
