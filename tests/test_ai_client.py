"""AI client + spend guard (roadmap P6.1). Fake transport: no network, no spend."""
import contextlib
import io
import json
import unittest
from ninety import __main__ as menu
from ninety.ai import client as ai
from ninety.settings import Settings
from ninety.store.local import LocalStore

KEY = "sk-" + "t" * 40           # fake, built at runtime


def reply(content, tokens_in=50, tokens_out=20, status=200):
    body = {"choices": [{"message": {"content": json.dumps(content) if not isinstance(content, str) else content}}],
            "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}}
    return status, json.dumps(body).encode()


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers, "body": json.loads(body), "timeout": timeout})
        return self.responses.pop(0) if self.responses else reply({"ok": True})


MESSAGES = [{"role": "user", "content": "hello"}]


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore()

    def tearDown(self):
        self.store.close()

    def client(self, cap=5.0, transport=None, env=None, key=KEY):
        settings = Settings(ai_monthly_cap_usd=cap, secrets={"DEEPSEEK_API_KEY": key} if key else {})
        return ai.AIClient(settings, self.store, transport=transport or FakeTransport(), environ=env or {},
                           sleep=lambda s: None)

    def test_ok_call_logs_reservation_and_final(self):
        t = FakeTransport(reply({"ok": True}, tokens_in=100, tokens_out=10))
        result = self.client(transport=t).complete_json(MESSAGES, role="check", max_tokens=30)
        self.assertEqual(result.content, {"ok": True})
        rows = sorted(self.store.select("ai_calls"), key=lambda r: r["call_id"])
        self.assertEqual([r["status"] for r in rows], ["reserved", "ok"])
        self.assertAlmostEqual(result.cost_usd, 100 * ai.PRICES["deepseek-chat"]["in"] + 10 * ai.PRICES["deepseek-chat"]["out"])
        self.assertAlmostEqual(ai.month_spend(self.store), result.cost_usd)    # final replaces the reservation
        sent = t.calls[0]
        self.assertEqual(sent["body"]["response_format"], {"type": "json_object"})
        self.assertEqual(sent["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, sent["url"])

    def test_cap_zero_means_off_and_nothing_sent(self):
        t = FakeTransport()
        with self.assertRaises(ai.BudgetExceeded):
            self.client(cap=0, transport=t).complete_json(MESSAGES, role="check")
        self.assertEqual((t.calls, self.store.select("ai_calls")), ([], []))

    def test_kill_switch(self):
        with self.assertRaises(ai.AIError):
            self.client(env={"NINETY_AI_OFF": "1"}).complete_json(MESSAGES, role="check")

    def test_cap_includes_worst_case_reservation(self):
        worst = ai.worst_case_cost("deepseek-chat", MESSAGES, 4000)
        t = FakeTransport()
        with self.assertRaises(ai.BudgetExceeded):
            self.client(cap=worst * 0.9, transport=t).complete_json(MESSAGES, role="x", max_tokens=4000)
        self.assertEqual(t.calls, [])
        self.client(cap=worst * 1.1).complete_json(MESSAGES, role="x", max_tokens=4000)

    def test_crashed_call_keeps_reservation_counted(self):
        self.store.insert("ai_calls", {"call_id": "ai:crashed", "provider": "deepseek", "model": "deepseek-chat",
                                       "cost_usd": 0.5, "status": "reserved"})
        self.assertAlmostEqual(ai.month_spend(self.store), 0.5)
        with self.assertRaises(ai.BudgetExceeded):
            self.client(cap=0.5).complete_json(MESSAGES, role="x")

    def spent(self, call_id, dollars, created):
        self.store.insert("ai_calls", {"call_id": call_id + "#final", "provider": "deepseek", "model": "deepseek-chat",
                                       "cost_usd": dollars, "status": "ok", "created_at": created.isoformat()})

    def test_daily_allowance_spreads_what_is_left(self):
        from datetime import datetime, timezone
        now = datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)                  # 4 days left incl. today
        self.spent("ai:a", 3.0, datetime(2026, 10, 5, tzinfo=timezone.utc))
        self.spent("ai:b", 0.25, datetime(2026, 10, 28, 9, tzinfo=timezone.utc))
        self.spent("ai:old", 9.0, datetime(2026, 9, 30, tzinfo=timezone.utc))      # last month: ignored
        share, today = ai.daily_allowance(self.store, 5.0, now)
        self.assertAlmostEqual(share, 2.0 / 4)
        self.assertAlmostEqual(today, 0.25)

    def test_low_priority_paced_normal_not(self):
        from datetime import datetime, timezone
        from unittest import mock
        import ninety.ai.client as client_module
        fixed = datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)       # a fixed day: on a month's last day the
        real = client_module.daily_allowance                             # whole remainder is today's share
        self.spent("ai:today", 4.0, fixed)                               # most of the cap used today already
        t = FakeTransport(reply({"ok": True}), reply({"ok": True}))
        with mock.patch.object(client_module, "daily_allowance", lambda store, cap: real(store, cap, fixed)), \
                self.assertRaisesRegex(ai.BudgetExceeded, "paced"):
            self.client(transport=t).complete_json(MESSAGES, role="x", max_tokens=30, priority="low")
        self.assertEqual(t.calls, [])                                # nothing sent
        self.client(transport=t).complete_json(MESSAGES, role="x", max_tokens=30)   # normal still allowed
        self.assertEqual(len(t.calls), 1)

    def test_retry_once_on_server_error_only(self):
        t = FakeTransport((503, b""), reply({"ok": True}))
        self.client(transport=t).complete_json(MESSAGES, role="x")
        self.assertEqual(len(t.calls), 2)
        t = FakeTransport((400, json.dumps({"error": {"message": "bad request " + KEY}}).encode()))
        with self.assertRaises(ai.AIError) as caught:
            self.client(transport=t).complete_json(MESSAGES, role="x")
        self.assertEqual(len(t.calls), 1)                  # 400 is not retried
        self.assertNotIn(KEY, str(caught.exception))       # key scrubbed from errors
        t = FakeTransport((503, b""), (503, b""), reply({"ok": True}))
        with self.assertRaises(ai.AIError):
            self.client(transport=t).complete_json(MESSAGES, role="x")
        self.assertEqual(len(t.calls), 2)                  # only one retry

    def test_ambiguous_failure_keeps_worst_case_counted(self):
        # AUDIT-3 F26: a timeout / 5xx may still have been billed: each attempt's reservation stays counted
        worst = ai.worst_case_cost("deepseek-chat", MESSAGES, 30)
        t = FakeTransport((0, b""), (503, b""))
        with self.assertRaises(ai.AIError):
            self.client(transport=t).complete_json(MESSAGES, role="x", max_tokens=30)
        self.assertAlmostEqual(ai.month_spend(self.store), 2 * worst)
        t = FakeTransport((400, b"{}"))
        with self.assertRaises(ai.AIError):
            self.client(transport=t).complete_json(MESSAGES, role="x", max_tokens=30)
        self.assertAlmostEqual(ai.month_spend(self.store), 2 * worst)      # a clear refusal costs nothing

    def test_reservation_is_counted_in_its_own_check(self):
        # AUDIT-3 F26: check-then-reserve let two callers both pass; now the call's own reservation is in the check
        worst = ai.worst_case_cost("deepseek-chat", MESSAGES, 30)
        self.store.insert("ai_calls", {"call_id": "ai:other", "provider": "deepseek", "model": "deepseek-chat",
                                       "cost_usd": worst, "status": "reserved"})       # a concurrent caller in flight
        t = FakeTransport()
        with self.assertRaises(ai.BudgetExceeded):
            self.client(cap=worst * 1.5, transport=t).complete_json(MESSAGES, role="x", max_tokens=30)
        self.assertEqual(t.calls, [])
        self.assertAlmostEqual(ai.month_spend(self.store), worst)          # the refused call's reservation released

    def test_non_json_reply_rejected_and_costed(self):
        t = FakeTransport(reply("not json at all"))
        with self.assertRaises(ai.AIError):
            self.client(transport=t).complete_json(MESSAGES, role="x")
        final = [r for r in self.store.select("ai_calls") if r["status"] == "failed"]
        self.assertEqual(len(final), 1)
        self.assertGreater(final[0]["cost_usd"], 0)        # tokens were still billed

    def test_cut_off_reply_named_as_such(self):
        status, body = reply('{"summary": "half a sent', tokens_out=700)
        data = json.loads(body)
        data["choices"][0]["finish_reason"] = "length"
        t = FakeTransport((status, json.dumps(data).encode()))
        with self.assertRaisesRegex(ai.AIError, "cut off at max_tokens=700"):
            self.client(transport=t).complete_json(MESSAGES, role="x", max_tokens=700)

    def test_missing_key_and_bad_max_tokens(self):
        with self.assertRaises(ai.AIError):
            self.client(key=None).complete_json(MESSAGES, role="x")
        with self.assertRaises(ai.AIError):
            self.client().complete_json(MESSAGES, role="x", max_tokens=99999)


class CommandsTest(unittest.TestCase):
    def test_ai_spend_and_check_refused_cleanly_when_off(self):
        store = LocalStore()
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                menu.main(["ai-spend"], settings=Settings(), store=store)
                code = menu.main(["ai-check"], settings=Settings(), store=store)
            self.assertIn("OFF (cap is 0)", out.getvalue())
            self.assertEqual(code, 1)
            self.assertIn("FAILED: AI monthly cap is 0", out.getvalue())
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
