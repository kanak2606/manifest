import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from notetrace_backend.auth import sign_token
from notetrace_backend.database import execute, init_db
from notetrace_backend.main import app
from notetrace_backend.routers import agy as agy_router


class TestAgyRouter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def _auth_headers(self):
        # Use existing user if present, else create a test user without wiping real data
        from notetrace_backend.database import query_one

        user = query_one("SELECT id, username, role FROM users LIMIT 1")
        if not user:
            uid = execute(
                "INSERT INTO users (username, password_hash, role) VALUES ('agy_tester', 'x', 'admin')"
            )
            user = {"id": uid, "username": "agy_tester", "role": "admin"}
        token = sign_token(user)
        return {"Authorization": f"Bearer {token}"}

    def test_agy_quota_aggregation_and_remove_guard(self):
        headers = self._auth_headers()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_profiles = Path(tmpdir)
            ws1 = tmp_profiles / "user1@gmail.com"
            ws2 = tmp_profiles / "user2@gmail.com"
            ws1.mkdir()
            ws2.mkdir()

            mod = agy_router._load_check_module()
            orig_root = mod.PROFILES_ROOT
            orig_cache = mod.CLIENT_CACHE_PATH
            try:
                mod.PROFILES_ROOT = tmp_profiles
                mod.CLIENT_CACHE_PATH = tmp_profiles / ".oauth_client.json"

                def fake_check(ws, cid, csec, debug=False):
                    if ws.name == "user1@gmail.com":
                        return {
                            "workspace": ws.name,
                            "email": ws.name,
                            "tier": "Google AI Pro",
                            "isPaid": True,
                            "credits": 50,
                            "quotas": [
                                {
                                    "group": "Gemini Models",
                                    "bucketId": "gemini-weekly",
                                    "window": "Weekly limit",
                                    "remainingFraction": 0.75,
                                    "percentLeft": 75.0,
                                    "resetIn": "4d 2h",
                                    "resetAt": "Thu, 10 Dec 2026 03:00 PM",
                                    "resetTime": "2026-12-10T09:30:00Z",
                                    "description": "",
                                }
                            ],
                        }
                    return {
                        "workspace": ws.name,
                        "email": ws.name,
                        "tier": "Antigravity Starter Quota",
                        "isPaid": True,
                        "credits": None,
                        "quotas": [
                            {
                                "group": "Gemini Models",
                                "bucketId": "gemini-weekly",
                                "window": "Weekly limit",
                                "remainingFraction": 0.0,
                                "percentLeft": 0.0,
                                "resetIn": "2h 10m",
                                "resetAt": "Sun, 06 Dec 2026 03:10 PM",
                                "resetTime": "2026-12-06T09:40:00Z",
                                "description": "",
                            }
                        ],
                    }

                with (
                    patch.object(mod, "get_primary_oauth_pair", return_value=("cid", "csec")),
                    patch.object(mod, "fetch_usd_to_inr", return_value=(93.0, "test")),
                    patch.object(mod, "check_workspace_quota", side_effect=fake_check),
                ):
                    res = self.client.get("/api/agy/quota", headers=headers)
                    self.assertEqual(res.status_code, 200)
                    body = res.json()
                    self.assertEqual(body["summary"]["totalCount"], 2)
                    self.assertEqual(body["summary"]["activeCount"], 1)
                    self.assertEqual(body["summary"]["exhaustedCount"], 1)
                    self.assertEqual(body["summary"]["usdToInr"], 93.0)
                    self.assertGreater(body["summary"]["estUsd"], 0)
                    self.assertGreater(body["summary"]["remainingUsd"], 0)
                    self.assertGreater(body["summary"]["remTokensM"], 0)
                    self.assertGreater(body["summary"]["fullWeekTokensM"], body["summary"]["remTokensM"])
                    self.assertEqual(body["summary"]["avgPercentLeft"], 37.5)
                    self.assertIn("fetchedAt", body)

                # Path traversal must be rejected
                bad_del = self.client.delete("/api/agy/accounts/.oauth_client.json", headers=headers)
                self.assertEqual(bad_del.status_code, 400)

                # Valid workspace deletion works inside temp root only
                ok_del = self.client.delete("/api/agy/accounts/user2@gmail.com", headers=headers)
                self.assertEqual(ok_del.status_code, 200)
                self.assertFalse(ws2.exists())
                self.assertTrue(ws1.exists())
            finally:
                mod.PROFILES_ROOT = orig_root
                mod.CLIENT_CACHE_PATH = orig_cache

    def test_agy_paste_url_validation_and_exchange(self):
        headers = self._auth_headers()
        mod = agy_router._load_check_module()

        bad = self.client.post(
            "/api/agy/accounts/paste-url",
            json={"url": "http://localhost:12345/no-code"},
            headers=headers,
        )
        self.assertEqual(bad.status_code, 400)

        with patch.object(mod, "exchange_code_and_save_workspace", return_value=True) as mock_ex:
            ok = self.client.post(
                "/api/agy/accounts/paste-url",
                json={"url": "http://localhost:54321/?code=4/test-auth-code&scope=openid"},
                headers=headers,
            )
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(ok.json()["ok"])
            mock_ex.assert_called_once_with("4/test-auth-code", "http://localhost:54321")

    def test_agy_analytics_cumulative_cycles_and_snapshots(self):
        headers = self._auth_headers()
        execute("DELETE FROM agy_pool_cycles")
        execute("DELETE FROM agy_daily_snapshots")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_profiles = Path(tmpdir)
            ws1 = tmp_profiles / "acct1@gmail.com"
            ws1.mkdir()

            mod = agy_router._load_check_module()
            orig_root = mod.PROFILES_ROOT
            orig_cache = mod.CLIENT_CACHE_PATH
            try:
                mod.PROFILES_ROOT = tmp_profiles
                mod.CLIENT_CACHE_PATH = tmp_profiles / ".oauth_client.json"

                cycle_state = {
                    "reset": "2026-12-03T09:00:00Z",
                    "gem_left": 50.0,
                    "claude_left": 75.0,
                }

                def fake_check(ws, cid, csec, debug=False):
                    return {
                        "workspace": ws.name,
                        "email": ws.name,
                        "tier": "Google AI Pro",
                        "isPaid": True,
                        "credits": 100,
                        "quotas": [
                            {
                                "group": "Gemini Models",
                                "bucketId": "gemini-weekly",
                                "window": "Weekly limit",
                                "remainingFraction": cycle_state["gem_left"] / 100.0,
                                "percentLeft": cycle_state["gem_left"],
                                "resetIn": "3d 1h",
                                "resetAt": "Thu, 03 Dec 2026 02:30 PM",
                                "resetTime": cycle_state["reset"],
                                "description": "",
                            },
                            {
                                "group": "Claude & GPT-OSS",
                                "bucketId": "claude-weekly",
                                "window": "Weekly limit",
                                "remainingFraction": cycle_state["claude_left"] / 100.0,
                                "percentLeft": cycle_state["claude_left"],
                                "resetIn": "3d 1h",
                                "resetAt": "Thu, 03 Dec 2026 02:30 PM",
                                "resetTime": cycle_state["reset"],
                                "description": "",
                            },
                        ],
                    }

                with (
                    patch.object(mod, "get_primary_oauth_pair", return_value=("cid", "csec")),
                    patch.object(mod, "fetch_usd_to_inr", return_value=(90.0, "test")),
                    patch.object(mod, "check_workspace_quota", side_effect=fake_check),
                ):
                    r1 = self.client.get("/api/agy/analytics?days=14", headers=headers)
                    self.assertEqual(r1.status_code, 200, r1.text)
                    b1 = r1.json()
                    self.assertEqual(len(b1["dailyHistory"]), 14)
                    self.assertEqual(len(b1["poolBreakdown"]), 2)
                    a1 = b1["accounts"][0]
                    c1_usd = a1["thisWeekUsd"]
                    self.assertGreater(c1_usd, 0)
                    self.assertAlmostEqual(a1["totalUsdTillNow"], c1_usd, places=2)
                    self.assertEqual(a1["cyclesCount"], 1)

                    # Jitter within same cycle (~45s difference) must NOT double-count
                    cycle_state["reset"] = "2026-12-03T09:00:45Z"
                    r2 = self.client.get("/api/agy/analytics?days=14", headers=headers)
                    self.assertEqual(r2.status_code, 200, r2.text)
                    a2 = r2.json()["accounts"][0]
                    self.assertEqual(a2["cyclesCount"], 1)
                    self.assertAlmostEqual(a2["totalUsdTillNow"], c1_usd, places=2)

                    # New weekly cycle next week accumulates on top of cycle 1
                    cycle_state["reset"] = "2026-12-10T09:00:00Z"
                    cycle_state["gem_left"] = 60.0
                    cycle_state["claude_left"] = 100.0
                    r3 = self.client.get("/api/agy/analytics?days=14", headers=headers)
                    self.assertEqual(r3.status_code, 200, r3.text)
                    b3 = r3.json()
                    a3 = b3["accounts"][0]
                    self.assertEqual(a3["cyclesCount"], 2)
                    self.assertGreater(a3["totalUsdTillNow"], a3["thisWeekUsd"])
                    self.assertAlmostEqual(
                        a3["totalUsdTillNow"],
                        round(c1_usd + a3["thisWeekUsd"], 2),
                        places=2,
                    )
                    self.assertAlmostEqual(
                        b3["allTime"]["totalUsdTillNow"],
                        a3["totalUsdTillNow"],
                        places=2,
                    )
            finally:
                mod.PROFILES_ROOT = orig_root
                mod.CLIENT_CACHE_PATH = orig_cache

    def test_agy_depleting_active_account_detection(self):
        headers = self._auth_headers()
        execute("DELETE FROM app_config WHERE key = 'agy_active_tracker'")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_profiles = Path(tmpdir)
            ws1 = tmp_profiles / "acct_a@gmail.com"
            ws2 = tmp_profiles / "acct_b@gmail.com"
            ws1.mkdir()
            ws2.mkdir()

            mod = agy_router._load_check_module()
            orig_root = mod.PROFILES_ROOT
            orig_cache = mod.CLIENT_CACHE_PATH
            try:
                mod.PROFILES_ROOT = tmp_profiles
                mod.CLIENT_CACHE_PATH = tmp_profiles / ".oauth_client.json"

                state = {
                    "a_pct": 100.0,
                    "b_pct": 100.0,
                }

                def fake_check(ws, cid, csec, debug=False):
                    pct = state["a_pct"] if ws.name == "acct_a@gmail.com" else state["b_pct"]
                    return {
                        "workspace": ws.name,
                        "email": ws.name,
                        "tier": "Antigravity Starter Quota",
                        "isPaid": False,
                        "credits": None,
                        "quotas": [
                            {
                                "group": "Gemini Models",
                                "bucketId": "gemini-weekly",
                                "window": "Weekly limit",
                                "remainingFraction": pct / 100.0,
                                "percentLeft": pct,
                                "resetIn": "6d 12h",
                                "resetAt": "Sun, 13 Dec 04:00 PM",
                                "resetTime": "2026-12-13T10:30:00Z",
                                "description": "",
                            }
                        ],
                    }

                with (
                    patch.object(mod, "get_primary_oauth_pair", return_value=("cid", "csec")),
                    patch.object(mod, "fetch_usd_to_inr", return_value=(93.0, "test")),
                    patch.object(mod, "check_workspace_quota", side_effect=fake_check),
                ):
                    # Poll 1: baseline 100%/100%
                    r1 = self.client.get("/api/agy/quota", headers=headers)
                    self.assertEqual(r1.status_code, 200)
                    self.assertIsNone(r1.json()["activeAccount"])

                    # Poll 2: acct_b depletes from 100% -> 72%
                    state["b_pct"] = 72.0
                    r2 = self.client.get("/api/agy/quota", headers=headers)
                    self.assertEqual(r2.status_code, 200)
                    act2 = r2.json()["activeAccount"]
                    self.assertIsNotNone(act2)
                    self.assertEqual(act2["workspace"], "acct_b@gmail.com")
                    self.assertEqual(act2["percentLeft"], 72.0)
                    self.assertEqual(act2["mode"], "depleting")

                    # Poll 3: user switches to acct_a and acct_a depletes 100% -> 88.5%
                    state["a_pct"] = 88.5
                    r3 = self.client.get("/api/agy/quota", headers=headers)
                    self.assertEqual(r3.status_code, 200)
                    act3 = r3.json()["activeAccount"]
                    self.assertEqual(act3["workspace"], "acct_a@gmail.com")
                    self.assertEqual(act3["percentLeft"], 88.5)
                    self.assertEqual(act3["mode"], "depleting")

                    # Manual pin endpoint sets active explicitly
                    pin = self.client.post("/api/agy/active", json={"workspace": "acct_b@gmail.com"}, headers=headers)
                    self.assertEqual(pin.status_code, 200)
                    self.assertEqual(pin.json()["activeAccount"]["mode"], "manual")
                    self.assertEqual(pin.json()["activeAccount"]["percentLeft"], 72.0)
                    self.assertFalse(pin.json()["activeAccount"]["hasFiveHour"])

                    # Switch to Pro account with 5-hour + 7-day windows
                    ws3 = tmp_profiles / "pro_acct@gmail.com"
                    ws3.mkdir()
                    def fake_check_with_pro(ws, cid, csec, debug=False):
                        if ws.name == "pro_acct@gmail.com":
                            return {
                                "workspace": ws.name,
                                "email": ws.name,
                                "tier": "Google AI Pro",
                                "isPaid": True,
                                "credits": 100,
                                "quotas": [
                                    {
                                        "group": "Gemini Models",
                                        "bucketId": "gemini-weekly",
                                        "window": "Weekly limit",
                                        "remainingFraction": 0.90,
                                        "percentLeft": 90.0,
                                        "resetIn": "5d 1h",
                                        "resetAt": "Fri, 11 Dec 05:00 PM",
                                        "resetTime": "2026-12-11T11:30:00Z",
                                        "description": "",
                                    },
                                    {
                                        "group": "Gemini Models",
                                        "bucketId": "gemini-5h",
                                        "window": "5-hour limit",
                                        "remainingFraction": 0.72,
                                        "percentLeft": 72.0,
                                        "resetIn": "3h 20m",
                                        "resetAt": "Sun, 06 Dec 11:40 PM",
                                        "resetTime": "2026-12-06T18:10:00Z",
                                        "description": "",
                                    },
                                ],
                            }
                        return fake_check(ws, cid, csec, debug)

                    with patch.object(mod, "check_workspace_quota", side_effect=fake_check_with_pro):
                        # First poll registers pro_acct at 90% / 72%
                        self.client.get("/api/agy/quota", headers=headers)
                        pin_pro = self.client.post("/api/agy/active", json={"workspace": "pro_acct@gmail.com"}, headers=headers)
                        self.assertEqual(pin_pro.status_code, 200)
                        pro_act = pin_pro.json()["activeAccount"]
                        self.assertTrue(pro_act["hasFiveHour"])
                        self.assertEqual(pro_act["sevenDayLeft"], 90.0)
                        self.assertEqual(pro_act["fiveHourLeft"], 72.0)
                        self.assertEqual(pro_act["fiveHourUsed"], 28.0)
            finally:
                mod.PROFILES_ROOT = orig_root
                mod.CLIENT_CACHE_PATH = orig_cache


if __name__ == "__main__":
    unittest.main()
