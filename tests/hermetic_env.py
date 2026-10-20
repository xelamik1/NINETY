"""Tests must not depend on the developer's own settings.

Alex's Windows user environment points NINETY at the real Supabase brain and sets an AI cap.
Older tests start worker processes that read those variables, so they are removed for the
whole test run here (imported by those test modules; imports happen before any test runs).
"""
import os

PERSONAL = ("NINETY_STORE", "NINETY_SECRET_FILE", "NINETY_AI_MONTHLY_CAP_USD", "NINETY_LOCAL_DB", "NINETY_AI_OFF")
for _name in PERSONAL:
    os.environ.pop(_name, None)
