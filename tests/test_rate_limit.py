from __future__ import annotations

import unittest
import time
from codex_maxxer import rate_limit as rl

class TestRateLimitParsing(unittest.TestCase):
    def test_invalid_input(self) -> None:
        self.assertIsNone(rl._window_status_from_app_server_result({}))
        self.assertIsNone(rl._window_status_from_app_server_result(None)) # type: ignore
        self.assertIsNone(rl._window_status_from_app_server_result({"rateLimits": {}}))

    def test_only_primary_weekly(self) -> None:
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1784488560,
                },
                "secondary": None,
                "rateLimitReachedType": None,
            }
        }
        status = rl._window_status_from_app_server_result(payload)
        self.assertIsNotNone(status)
        self.assertEqual(status.window_minutes, 10080) # type: ignore
        self.assertEqual(status.reset_at, 1784488560) # type: ignore
        self.assertEqual(status.used_percent, 5) # type: ignore
        self.assertFalse(status.exhausted) # type: ignore

    def test_both_primary_weekly_and_secondary_5h(self) -> None:
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1784488560,
                },
                "secondary": {
                    "usedPercent": 20,
                    "windowDurationMins": 300,
                    "resetsAt": 1784400000,
                },
                "rateLimitReachedType": None,
            }
        }
        status = rl._window_status_from_app_server_result(payload)
        self.assertIsNotNone(status)
        self.assertEqual(status.window_minutes, 300) # type: ignore
        self.assertEqual(status.reset_at, 1784400000) # type: ignore
        self.assertEqual(status.used_percent, 20) # type: ignore

    def test_both_primary_5h_and_secondary_weekly(self) -> None:
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 20,
                    "windowDurationMins": 300,
                    "resetsAt": 1784400000,
                },
                "secondary": {
                    "usedPercent": 5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1784488560,
                },
                "rateLimitReachedType": "codexRateLimitsExhausted",
            }
        }
        status = rl._window_status_from_app_server_result(payload)
        self.assertIsNotNone(status)
        self.assertEqual(status.window_minutes, 300) # type: ignore
        self.assertEqual(status.reset_at, 1784400000) # type: ignore
        self.assertEqual(status.used_percent, 20) # type: ignore
        self.assertTrue(status.exhausted) # type: ignore

if __name__ == "__main__":
    unittest.main()
