"""Έλεγχοι κανόνων προγραμματισμού SMS υπενθυμίσεων."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.config import Settings, get_settings
from app.reminder_sms import compute_reminder_schedule, phone_to_e164


class TestTwilioFromForSms(unittest.TestCase):
    _base_env: dict[str, str] = {
        "OPENAI_API_KEY": "sk-test",
        "CALCOM_API_KEY": "cal_test",
        "CALCOM_EVENT_TYPE_ID_1": "1",
        "CALCOM_EVENT_TYPE_ID_2": "2",
        "CALCOM_EVENT_TYPE_ID_3": "3",
        # Αποφυγή φόρτωσης TWILIO_* από το πραγματικό .env όταν λείπει από patch
        "TWILIO_ALPHANUMERIC_SENDER": "",
    }

    def tearDown(self) -> None:
        get_settings.cache_clear()

    def test_alphanumeric_used_when_set(self) -> None:
        env = {
            **self._base_env,
            "TWILIO_ALPHANUMERIC_SENDER": "HairSalonCY",
            "TWILIO_PHONE_NUMBER": "+35799111111",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings()
            self.assertEqual(s.twilio_from_for_sms(), "HairSalonCY")

    def test_alphanumeric_truncated_to_11(self) -> None:
        env = {
            **self._base_env,
            "TWILIO_ALPHANUMERIC_SENDER": "VeryLongNameX",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings()
            self.assertEqual(s.twilio_from_for_sms(), "VeryLongNam")

    @patch("app.sheets.get_cached_snapshot")
    def test_phone_fallback_when_no_alphanumeric(self, mock_snap) -> None:
        mock_snap.return_value = SimpleNamespace(business_name_el="", business_name="")
        env = {
            **self._base_env,
            "BUSINESS_NAME_EL": "",
            "TWILIO_PHONE_NUMBER": "+35799222222",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings()
            self.assertEqual(s.twilio_from_for_sms(), "+35799222222")

    def test_alphanumeric_derived_from_greek_business_name(self) -> None:
        env = {
            **self._base_env,
            "BUSINESS_NAME_EL": "Κομμωτήριο Όμορφη",
            "TWILIO_PHONE_NUMBER": "+35799222222",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings()
            self.assertEqual(s.effective_twilio_alphanumeric_sender(), "KommoterioO")
            self.assertEqual(s.twilio_from_for_sms(), "KommoterioO")

    def test_env_alphanumeric_greek_transliterates_to_ascii(self) -> None:
        env = {
            **self._base_env,
            "TWILIO_ALPHANUMERIC_SENDER": "ΣαλονCY",
            "TWILIO_PHONE_NUMBER": "+35799111111",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings()
            self.assertEqual(s.twilio_from_for_sms(), "SalonCY")


class TestComputeReminderSchedule(unittest.TestCase):
    def test_lead_under_2_5h_empty(self) -> None:
        now = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
        booked = now
        appt = now + timedelta(hours=2)
        self.assertEqual(compute_reminder_schedule(booked, appt, now=now), [])

    def test_lead_between_2_5h_and_24h_only_second(self) -> None:
        now = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
        booked = now
        appt = now + timedelta(hours=10)
        out = compute_reminder_schedule(booked, appt, now=now)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "2_5h")
        self.assertEqual(out[0][1], appt - timedelta(hours=2, minutes=30))

    def test_lead_over_24h_both(self) -> None:
        now = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
        booked = now
        appt = now + timedelta(hours=48)
        out = compute_reminder_schedule(booked, appt, now=now)
        kinds = {k for k, _ in out}
        self.assertEqual(kinds, {"24h", "2_5h"})

    def test_24h_already_past_skipped(self) -> None:
        now = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
        booked = now - timedelta(hours=1)
        appt = now + timedelta(hours=6)
        out = compute_reminder_schedule(booked, appt, now=now)
        kinds = {k for k, _ in out}
        self.assertEqual(kinds, {"2_5h"})


class TestPhoneToE164(unittest.TestCase):
    def test_plus_preserved(self) -> None:
        self.assertEqual(phone_to_e164("+35799123456", "+357"), "+35799123456")

    def test_cyprus_digits(self) -> None:
        self.assertEqual(phone_to_e164("99123456", "+357"), "+35799123456")


if __name__ == "__main__":
    unittest.main()
