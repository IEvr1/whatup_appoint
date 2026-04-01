# WhatsApp Hair Salon Booking Bot (Cyprus)

FastAPI webhook για **WhatsApp** (μέσω **Manychat** ή **Meta Cloud API direct**), συνομιλία στα **Ελληνικά** με **OpenAI GPT-4o** (function calling), και κρατήσεις μέσω **Cal.com API v2**. Προορισμός ανάπτυξης: **Railway** (ή οποιοδήποτε PaaS με `Procfile`).

## Χαρακτηριστικά

- `POST /webhook` — υπάρχον endpoint για test chat / custom integrations.
- `POST /manychat/webhook` — endpoint ειδικά για Manychat External Request.
- `GET /meta/webhook` — webhook verification endpoint για Meta Cloud API.
- `POST /meta/webhook` — direct εισερχόμενα events από Meta Cloud API.
- `GET /health` — έλεγχος λειτουργίας με service και timestamp.
- Κατάσταση συνομιλίας **ανά αριθμό τηλεφώνου** σε **in-memory** λεξικό.
- Εργαλεία μοντέλου: `get_available_slots`, `create_booking`, `cancel_booking`, `get_reschedule_context`, `reschedule_booking`.

### Σημαντικό: κατάσταση στη μνήμη

Η κατάσταση συνομιλίας φυλάσεται **μόνο στη μνήμη της διεργασίας**. Σε **επανεκκίνηση** ή **νέο deploy** (π.χ. Railway) όλα τα ενεργά threads **χάνονται**. Σε επόμενη έκδοση προγραμματίζεται **Redis** (ή άλλο store) για μόνιμες συνεδρίες ανά τηλέφωνο.

### SMS υπενθυμίσεις (Twilio) και SQLite

Με `REMINDER_SMS_ENABLED=true` και ρυθμίσεις Twilio, οι υπενθυμίσεις αποθηκεύονται σε αρχείο SQLite (`REMINDER_DB_PATH`, προεπιλογή `data/reminders.db`). Στο **Railway**, το filesystem του container συχνά **δεν είναι μόνιμο**· χωρίς **persistent volume** στο mount path του αρχείου, οι προγραμματισμένες υπενθυμίσεις **χάνονται σε κάθε deploy**. Συνδέστε volume ή χρησιμοποιήστε εξωτερικό DB αν χρειάζεστε εγγύηση.

## Μεταβλητές περιβάλλοντος

| Μεταβλητή | Περιγραφή |
|-----------|------------|
| `OPENAI_API_KEY` | Κλειδί OpenAI |
| `OPENAI_MODEL` | Προεπιλογή: `gpt-4o` |
| `CALCOM_API_KEY` | Bearer token Cal.com (`cal_` ή `cal_live_`) |
| `CALCOM_EVENT_TYPE_ID_1` | Event type ID που εκτίθεται στο bot (τίτλος/διάρκεια από Cal.com) |
| `CALCOM_EVENT_TYPE_ID_2` | Δεύτερο bookable event type |
| `CALCOM_EVENT_TYPE_ID_3` | Τρίτο bookable event type |
| `TIMEZONE` | Προεπιλογή: `Asia/Nicosia` (εναλλακτικά `Europe/Nicosia`) |
| `DEFAULT_BOOKING_EMAIL` | Προαιρετικό σταθερό email για attendee στο Cal.com |
| `WHATSAPP_ACCESS_TOKEN` | Access token για Meta Graph API (direct mode) |
| `WHATSAPP_PHONE_NUMBER_ID` | Phone Number ID του WhatsApp sender (direct mode) |
| `WHATSAPP_VERIFY_TOKEN` | Verify token για `GET /meta/webhook` |
| `WHATSAPP_APP_SECRET` | App secret για validation του `X-Hub-Signature-256` |
| `WHATSAPP_GRAPH_API_VERSION` | Προεπιλογή: `v22.0` |
| `WHATSAPP_API_BASE_URL` | Προεπιλογή: `https://graph.facebook.com` |
| `DEBUG` | `true` για καταγραφή payload webhook |
| `REMINDER_SMS_ENABLED` | `true` για SMS υπενθυμίσεις μέσω Twilio |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | Twilio Programmable SMS |
| `TWILIO_ALPHANUMERIC_SENDER` | Προαιρετικό Alphanumeric Sender ID (1–11 ASCII letters/digits)· εμφανίζεται ως όνομα αποστολέα |
| `TWILIO_PHONE_NUMBER` | E.164 αριθμός αποστολέα· χρησιμοποιείται αν δεν ορίζεται έγκυρο alphanumeric |
| `BUSINESS_NAME_EL` / `BUSINESS_WHATSAPP_PHONE_DISPLAY` | Κείμενο στα SMS (επιχείρηση + τηλ. WhatsApp) |
| `REMINDER_DB_PATH` | Διαδρομή SQLite (προεπιλογή `data/reminders.db`) |
| `DEFAULT_SMS_COUNTRY_CODE` | Προεπιλογή `+357` για E.164 όταν λείπει `+` στο τηλέφωνο |

Αντιγράψτε `.env.example` → `.env` και συμπληρώστε τις τιμές.

### Χειροκίνητα στοιχεία επιχείρησης χωρίς Google Sheet

Αφήστε το `GOOGLE_SHEET_ID` κενό. Ορίστε στο `.env` τουλάχιστον `BUSINESS_NAME_EL`, `BUSINESS_WHATSAPP_PHONE_DISPLAY`, `ADMIN_PHONES` (βλ. `.env.example`). Το bot χρησιμοποιεί αυτά ως fallback όταν δεν φορτώνεται Sheet.

## Google Sheets (ρύθμιση νέου πελάτη)

Μία φορά ανά πελάτη, με **service account** JSON (ίδιο με `GOOGLE_SERVICE_ACCOUNT_JSON` στο `.env`). Στο GCP project πρέπει να είναι ενεργά τα APIs: **Google Sheets API**, **Google Drive API**, **Google Forms API** (μόνο για τη φόρμα).

```bash
pip install -r requirements.txt
set GOOGLE_SERVICE_ACCOUNT_JSON=path\to\service-account.json
python scripts/setup_google_sheet.py --business "Glamour Hair Salon"
```

Για δημιουργία **μέσα σε συγκεκριμένο φάκελο Drive** (π.χ. «Whatup Sheets»): αντιγράψτε το **folder ID** από το URL (`.../folders/FOLDER_ID`), κοινοποιήστε τον φάκελο στο **email του service account** (από το JSON) ως **Editor**, και ορίστε `GOOGLE_SETUP_DRIVE_FOLDER_ID` στο `.env` ή περάστε `--drive-parent-folder-id FOLDER_ID`. Το script τότε χρησιμοποιεί το Drive API ώστε το αρχείο να δημιουργείται απευθείας μέσα στον φάκελο (όχι μόνο μετακίνηση μετά).

Προαιρετικά κοινοποίηση σε λογαριασμό Google (writer) για να ανοίγει η φόρμα στο UI και να γίνεται σύνδεση απαντήσεων με το Sheet:

```bash
python scripts/setup_google_sheet.py --business "Glamour Hair Salon" --share-with owner@gmail.com
```

Μετά τη δημιουργία, αντιγράψτε το **Sheet ID** στο `.env` ως `GOOGLE_SHEET_ID`.

**Φόρμα onboarding** (ίδια λογική πεδίων με τα 6 φύλλα):

```bash
python scripts/setup_google_form.py --business "Glamour Hair Salon" --sheet-id YOUR_SPREADSHEET_ID
```

Το **Google Forms API** δεν επιτρέπει προγραμματική σύνδεση απαντήσεων με υπάρχον spreadsheet· μετά τη δημιουργία, από την επεξεργασία της φόρμας: **Απαντήσεις → Σύνδεση με υπολογιστικό φύλλο** και επιλέξτε το spreadsheet που δημιούργησε το script. Το bot διαβάζει τα δομημένα φύλλα `Business_Info`, `Working_Hours`, `Staff`, `Services`, `FAQ`, `Bot_Settings` (η παλιά διάταξη `Config` / `Staff` / `Services` εξακολουθεί να υποστηρίζεται).

## Cal.com

- Τα **ονόματα (τίτλοι)**, οι **διάρκειες** και τα εμφανιζόμενα **bookable event types** έρχονται από το **Cal.com API** (`GET /v2/event-types/{id}`)· δεν ορίζονται στο prompt της εφαρμογής.
- Στο `.env` ορίζετε μόνο ποια **event type IDs** εκτίθενται στο bot (`CALCOM_EVENT_TYPE_ID_1..3`).
- Για **slots**, το query `duration` χρησιμοποιεί το `lengthInMinutes` του αντίστοιχου event type από το Cal.com. Για **κράτηση**, μην στέλνετε `lengthInMinutes` αν το event type δεν έχει πολλαπλές επιλογές μήκους (αλλιώς 400).
- **Ακύρωση:** `POST /v2/bookings/{bookingUid}/cancel`. **Αλλαγή ραντεβού:** `POST /v2/bookings/{bookingUid}/reschedule` με νέο `start` (ISO UTC)· το **bookingUid** αποθηκεύεται στη συνομιλία μετά από επιτυχημένο `create_booking`.

## Manychat (External Request)

Χρησιμοποιήστε endpoint:

- `POST https://<your-railway-domain>/manychat/webhook`

### Payload normalization

Ο parser υποστηρίζει πολλαπλά schema variants και εξάγει πάντα `phone`, `text`, `first_name`:

- **phone:** `contact.phone` ή `phone` ή `subscriber.phone` ή `whatsapp`
- **text:** `message.text` ή `text` ή `input`
- **first_name:** `contact.first_name` ή `first_name` ή `name`

### Response format (Manychat v2)

Η απάντηση προς Manychat έχει πάντα αυτό το shape:

```json
{
  "version": "v2",
  "content": {
    "messages": [
      {
        "type": "text",
        "text": "Η απάντηση του bot εδώ"
      }
    ]
  }
}
```

### Manychat block setup

1. Προσθέστε **External Request** action στο flow.
2. Method: `POST`
3. URL: `https://<your-railway-domain>/manychat/webhook`
4. Headers: `Content-Type: application/json`
5. Body (JSON) π.χ.:

```json
{
  "contact": {
    "id": "{{contact.id}}",
    "phone": "{{contact.phone}}",
    "first_name": "{{contact.first_name}}",
    "last_name": "{{contact.last_name}}"
  },
  "message": {
    "text": "{{last_text_input}}"
  }
}
```

6. Στο επόμενο Message step, κάντε mapping το response field:
   - `text` από `content.messages[0]`

## Meta WhatsApp Cloud API (Direct)

### Webhook endpoints

- Verify endpoint (Meta challenge): `GET /meta/webhook`
- Incoming events endpoint: `POST /meta/webhook`

### Meta dashboard setup

1. Στο Meta App / WhatsApp product, ορίστε:
   - Callback URL: `https://<your-domain>/meta/webhook`
   - Verify token: ίδια τιμή με `WHATSAPP_VERIFY_TOKEN`
2. Subscribe τουλάχιστον στο field `messages`.
3. Βεβαιωθείτε ότι το phone number είναι συνδεδεμένο στο σωστό `WHATSAPP_PHONE_NUMBER_ID`.

### Security

- Το `POST /meta/webhook` κάνει validation της υπογραφής `X-Hub-Signature-256` με `WHATSAPP_APP_SECRET`.
- Αν η υπογραφή δεν ταιριάζει, επιστρέφεται `403`.

### Message flow (direct mode)

1. Meta στέλνει event στο `POST /meta/webhook`.
2. Η εφαρμογή εξάγει user phone + text από `entry[].changes[].value.messages[]`.
3. Καλεί `run_turn(phone, text, settings)`.
4. Στέλνει απάντηση πίσω με Graph API endpoint:
   - `/{WHATSAPP_GRAPH_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages`

### Idempotency / retries

Ο webhook handler κρατά προσωρινά τα πρόσφατα `message_id` στη μνήμη (TTL) και αγνοεί duplicates για αποφυγή διπλών απαντήσεων σε retries.

## Τοπική εκτέλεση

```bash
cd WhatupAssist
python -m venv .venv
.venv\Scripts\activate   # Windows
pip install -r requirements.txt
set OPENAI_API_KEY=...
set CALCOM_API_KEY=...
set CALCOM_EVENT_TYPE_ID_1=...
set CALCOM_EVENT_TYPE_ID_2=...
set CALCOM_EVENT_TYPE_ID_3=...
python -m uvicorn app.main:app --reload --port 8000
```

### Δοκιμή health

```bash
curl -s http://127.0.0.1:8000/health
```

### Δοκιμή webhook (παράδειγμα)

```bash
curl -s -X POST http://127.0.0.1:8000/webhook ^
  -H "Content-Type: application/json" ^
  -d "{\"phone\": \"+35799123456\", \"message\": \"Γεια σας, θέλω κούρεμα\"}"
```

(Στο PowerShell χρησιμοποιήστε `curl.exe` ή δημιουργήστε αρχείο JSON.)

### Δοκιμή Meta webhook verify (ngrok/local)

1. Τρέξτε app: `python -m uvicorn app.main:app --reload --port 8000`
2. Εκθέστε δημόσιο URL με ngrok: `ngrok http 8000`
3. Στο Meta dashboard βάλτε callback:
   - `https://<ngrok-domain>/meta/webhook`
4. Verify token στο dashboard = `WHATSAPP_VERIFY_TOKEN`
5. Αν το verify περάσει, το `GET /meta/webhook` επιστρέφει `hub.challenge`.

### End-to-end checklist (ngrok -> production)

- [ ] Webhook verify επιτυχές σε ngrok URL
- [ ] Εισερχόμενο WhatsApp text φτάνει στο `POST /meta/webhook`
- [ ] Δημιουργείται bot απάντηση από `run_turn`
- [ ] Η απάντηση αποστέλλεται στον χρήστη μέσω Graph API
- [ ] Duplicate event δεν προκαλεί duplicate reply
- [ ] Μετά το deploy σε Railway, επανάληψη των παραπάνω με production URL

## Railway

1. Συνδέστε το repo / ανεβάστε το project.
2. Ορίστε τις μεταβλητές περιβάλλοντος (ίδιες με παραπάνω). Η Railway ορίζει `PORT` αυτόματα.
3. Το `Procfile` εκκινεί: `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}`.

Webhook URL format σε Railway:

- `https://<your-railway-domain>/manychat/webhook`
- `https://<your-railway-domain>/meta/webhook`

Το `/webhook` παραμένει διαθέσιμο για το HTML test chat και custom κλήσεις.

### Cutover strategy (Manychat -> Direct Meta)

1. Phase A: κρατήστε ενεργά και τα δύο (`/manychat/webhook` + `/meta/webhook`).
2. Phase B: μεταφέρετε το production traffic στο direct Meta endpoint.
3. Phase C: παρακολούθηση logs για 24-72 ώρες.
4. Phase D: αφαιρέστε Manychat-specific flow όταν σταθεροποιηθεί.

## Άδεια

Έργο ιδιωτικού/εσωτερικού σκοπού — προσαρμόστε την άδεια αν χρειάζεται.
