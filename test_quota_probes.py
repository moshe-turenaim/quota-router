import contextlib
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import quota_probes as probes
import quota_router as router


FIXED_NOW = datetime(2027, 1, 1, 14, 0, 0, tzinfo=timezone.utc)
FIXED_NOW_ISO = "2027-01-01T14:00:00+00:00"
REQUIRED_BOARD_FIELDS = ("tool", "remaining", "reset", "status", "checked_at", "source")


def fixed_now():
    return FIXED_NOW


class QuotaProbesTests(unittest.TestCase):
    def assertValidBoardRecord(self, record):
        for field in REQUIRED_BOARD_FIELDS:
            self.assertIn(field, record)
        self.assertIn("reason", record)
        self.assertIn(record["status"], ("verified", "unverified"))
        self.assertTrue(record["checked_at"])
        if record["remaining"] == "unknown":
            self.assertEqual(record["status"], "unverified")
            self.assertTrue(record["reason"])
        if record["status"] == "unverified":
            self.assertTrue(record["reason"])

    # --- Verified adapter tests with fake responses ---

    def test_copilot_gh_cli_fake_quota_snapshots_response(self):
        fake_payload = {
            "id": 999999,
            "login": "synthetic-user-do-not-expose",
            "analytics_tracking_id": "secret-tracking-id-12345",
            "copilot_plan": "individual",
            "access_type_sku": "free_educational_quota",
            "quota_reset_date": "2027-02-01",
            "quota_reset_date_utc": "2027-02-01T00:00:00.000Z",
            "quota_snapshots": {
                "chat": {"unlimited": True, "percent_remaining": 100.0},
                "completions": {"unlimited": True, "percent_remaining": 100.0},
                "premium_interactions": {
                    "unlimited": False,
                    "remaining": 150,
                    "entitlement": 200,
                    "percent_remaining": 75.0,
                },
            },
        }
        seen_cmds = []

        def fake_run(args, timeout=10):
            seen_cmds.append(list(args))
            return 0, json.dumps(fake_payload), ""

        record = probes.probe_copilot(
            run_command_fn=fake_run,
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )

        self.assertValidBoardRecord(record)
        self.assertEqual(seen_cmds, [["gh", "api", "/copilot_internal/user"]])
        self.assertEqual(record["tool"], "copilot")
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "150/200 premium_interactions (75%)")
        self.assertEqual(record["reset"], "2027-02-01T00:00:00.000Z")
        self.assertEqual(record["checked_at"], FIXED_NOW_ISO)
        self.assertEqual(record["source"], "gh api /copilot_internal/user")
        self.assertIsNone(record["reason"])
        # Ensure PII / tracking fields from upstream payload are never included.
        serialized = json.dumps(record)
        self.assertNotIn("synthetic-user-do-not-expose", serialized)
        self.assertNotIn("secret-tracking-id-12345", serialized)
        self.assertEqual(record["details"]["buckets"]["premium_interactions"]["remaining"], 150)

    def test_copilot_zero_remaining_is_still_verified(self):
        fake_payload = {
            "copilot_plan": "individual",
            "quota_reset_date_utc": "2027-02-01T00:00:00.000Z",
            "quota_snapshots": {
                "premium_interactions": {
                    "unlimited": False,
                    "remaining": 0,
                    "entitlement": 200,
                    "percent_remaining": 0.0,
                },
            },
        }
        record = probes.probe_copilot(
            run_command_fn=lambda args, timeout=10: (0, json.dumps(fake_payload), ""),
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "0/200 premium_interactions (0%)")

    def test_copilot_limited_user_quotas_free_tier_shape(self):
        fake_payload = {
            "copilot_plan": "free",
            "limited_user_reset_date": "2027-02-01",
            "limited_user_quotas": {"chat": 42, "completions": 1850},
            "monthly_quotas": {"chat": 50, "completions": 2000},
        }
        record = probes.probe_copilot(
            run_command_fn=lambda args, timeout=10: (0, json.dumps(fake_payload), ""),
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "42/50 chat, 1850/2000 completions")
        self.assertEqual(record["reset"], "2027-02-01")

    def test_copilot_http_fallback_when_gh_missing_and_token_present(self):
        fake_payload = {
            "copilot_plan": "individual",
            "quota_reset_date_utc": "2027-02-01T00:00:00.000Z",
            "quota_snapshots": {
                "chat": {"unlimited": True},
                "completions": {"unlimited": True},
            },
        }
        seen_requests = []

        def fake_http_get(url, headers=None, timeout=10):
            seen_requests.append((url, dict(headers or {})))
            return 200, {}, json.dumps(fake_payload)

        record = probes.probe_copilot(
            http_get_fn=fake_http_get,
            which_fn=lambda _b: None,
            env={"GITHUB_TOKEN": "gho_fakeTestTokenShouldNeverLeak123"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "unlimited (chat, completions)")
        self.assertEqual(record["source"], "GET https://api.github.com/copilot_internal/user")
        self.assertEqual(len(seen_requests), 1)
        self.assertNotIn("gho_fakeTestTokenShouldNeverLeak123", json.dumps(record))

    def test_agy_usage_json_fake_response(self):
        fake_payload = {
            "email": "private-user@example.com",
            "session_id": "private-session-id",
            "plan_tier": "Free",
            "quota": {
                "gemini-weekly": {
                    "remaining_fraction": 0.9378,
                    "reset_time": "2027-01-08T07:50:32Z",
                    "reset_in_seconds": 560580,
                },
                "gemini-5h": {
                    "remaining_fraction": 0.65,
                    "reset_time": "2027-01-01T18:00:00Z",
                    "reset_in_seconds": 14400,
                },
            },
        }
        record = probes.probe_agy(
            run_command_fn=lambda args, timeout=10: (0, json.dumps(fake_payload), ""),
            which_fn=lambda b: "/usr/local/bin/agy" if b == "agy" else None,
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["tool"], "agy")
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "gemini-weekly: 93.8%, gemini-5h: 65%")
        # Earliest reset across active buckets is selected.
        self.assertEqual(record["reset"], "2027-01-01T18:00:00Z")
        self.assertEqual(record["source"], "agy usage --json")
        serialized = json.dumps(record)
        self.assertNotIn("private-user@example.com", serialized)
        self.assertNotIn("private-session-id", serialized)

    def test_agy_usage_json_list_buckets_and_reset_in_seconds(self):
        fake_payload = {
            "buckets": [
                {
                    "model_group": "gemini",
                    "percent_remaining": 80,
                    "reset_in_seconds": 3600,
                }
            ]
        }
        record = probes.probe_agy(
            run_command_fn=lambda args, timeout=10: (0, json.dumps(fake_payload), ""),
            which_fn=lambda b: "/usr/local/bin/agy" if b == "agy" else None,
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "gemini: 80%")
        self.assertEqual(record["reset"], "2027-01-01T15:00:00Z")

    def test_fcc_verifies_when_rate_limit_headers_present(self):
        def fake_http_get(url, headers=None, timeout=10):
            return (
                200,
                {
                    "X-RateLimit-Remaining-Requests": "39",
                    "X-RateLimit-Limit-Requests": "40",
                    "X-RateLimit-Reset-Requests": "45s",
                },
                '{"data": []}',
            )

        record = probes.probe_fcc(
            http_get_fn=fake_http_get,
            env={"NVIDIA_API_KEY": "nvapi-fakeKeyShouldNeverAppear"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(record)
        self.assertEqual(record["tool"], "fcc")
        self.assertEqual(record["status"], "verified")
        self.assertEqual(record["remaining"], "39/40 requests")
        self.assertEqual(record["reset"], "2027-01-01T14:00:45Z")
        self.assertNotIn("nvapi-fakeKeyShouldNeverAppear", json.dumps(record))

    # --- Unknown / no-read-only-source cases ---

    def test_providers_without_real_read_only_source_return_unknown_with_reason(self):
        for tool in ("gemini", "ember", "antigravity-cloud"):
            record = probes.probe_provider(tool, now_fn=fixed_now)
            self.assertValidBoardRecord(record)
            self.assertEqual(record["tool"], tool)
            self.assertEqual(record["remaining"], "unknown")
            self.assertIsNone(record["reset"])
            self.assertEqual(record["status"], "unverified")
            self.assertEqual(record["source"], "none")
            self.assertTrue(len(record["reason"]) > 15)

    def test_fcc_without_api_key_or_without_headers_returns_unknown(self):
        no_key = probes.probe_fcc(env={}, now_fn=fixed_now)
        self.assertValidBoardRecord(no_key)
        self.assertEqual(no_key["remaining"], "unknown")
        self.assertEqual(no_key["status"], "unverified")
        self.assertEqual(no_key["source"], "none")
        self.assertIn("NVIDIA_API_KEY", no_key["reason"])

        no_headers = probes.probe_fcc(
            http_get_fn=lambda url, headers=None, timeout=10: (200, {}, '{"data": []}'),
            env={"NVIDIA_API_KEY": "nvapi-testOnly"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(no_headers)
        self.assertEqual(no_headers["remaining"], "unknown")
        self.assertEqual(no_headers["status"], "unverified")
        self.assertIn("without x-ratelimit-* headers", no_headers["reason"])
        self.assertNotIn("nvapi-testOnly", json.dumps(no_headers))

    def test_copilot_and_agy_missing_tools_return_unknown(self):
        cop = probes.probe_copilot(which_fn=lambda _b: None, env={}, now_fn=fixed_now)
        self.assertValidBoardRecord(cop)
        self.assertEqual(cop["remaining"], "unknown")
        self.assertEqual(cop["status"], "unverified")

        agy = probes.probe_agy(which_fn=lambda _b: None, now_fn=fixed_now)
        self.assertValidBoardRecord(agy)
        self.assertEqual(agy["remaining"], "unknown")
        self.assertEqual(agy["status"], "unverified")
        self.assertIn("not installed", agy["reason"])

    def test_unknown_custom_engine_returns_unknown_with_reason(self):
        record = probes.probe_provider("mystery-engine", now_fn=fixed_now)
        self.assertValidBoardRecord(record)
        self.assertEqual(record["tool"], "mystery-engine")
        self.assertEqual(record["remaining"], "unknown")
        self.assertEqual(record["status"], "unverified")
        self.assertIn("mystery-engine", record["reason"])

    # --- Error cases and secret redaction ---

    def test_copilot_error_cases_and_secret_redaction(self):
        # Non-zero exit from gh CLI with a leaked token in stderr must be redacted.
        leaked_stderr = (
            "HTTP 401 Unauthorized: Authorization: Bearer gho_SuperSecret123456 "
            "token=github_pat_AnotherSecret999"
        )
        err_record = probes.probe_copilot(
            run_command_fn=lambda args, timeout=10: (1, "", leaked_stderr),
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(err_record)
        self.assertEqual(err_record["remaining"], "unknown")
        self.assertEqual(err_record["status"], "unverified")
        self.assertNotIn("gho_SuperSecret123456", err_record["reason"])
        self.assertNotIn("github_pat_AnotherSecret999", err_record["reason"])
        self.assertIn("[REDACTED", err_record["reason"])

        # Subprocess timeout.
        def raise_timeout(args, timeout=10):
            raise subprocess.TimeoutExpired(args, timeout)

        timeout_record = probes.probe_copilot(
            run_command_fn=raise_timeout,
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(timeout_record)
        self.assertEqual(timeout_record["remaining"], "unknown")
        self.assertIn("Timed out", timeout_record["reason"])

        # Malformed JSON.
        bad_json = probes.probe_copilot(
            run_command_fn=lambda args, timeout=10: (0, "{not valid json", ""),
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(bad_json)
        self.assertEqual(bad_json["remaining"], "unknown")
        self.assertIn("Invalid JSON", bad_json["reason"])

        # HTTP 403 and network error via HTTP fallback.
        http_403 = probes.probe_copilot(
            http_get_fn=lambda url, headers=None, timeout=10: (403, {}, "Forbidden"),
            which_fn=lambda _b: None,
            env={"GITHUB_TOKEN": "ghp_hiddenTokenValue"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(http_403)
        self.assertEqual(http_403["remaining"], "unknown")
        self.assertIn("HTTP 403", http_403["reason"])
        self.assertNotIn("ghp_hiddenTokenValue", json.dumps(http_403))

        def raise_url_error(url, headers=None, timeout=10):
            raise urllib.error.URLError("DNS lookup failed")

        net_err = probes.probe_copilot(
            http_get_fn=raise_url_error,
            which_fn=lambda _b: None,
            env={"GH_TOKEN": "ghp_hiddenTokenValue"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(net_err)
        self.assertEqual(net_err["remaining"], "unknown")
        self.assertIn("Network error", net_err["reason"])

    def test_agy_error_and_invalid_numeric_cases(self):
        # Non-zero exit code.
        failed = probes.probe_agy(
            run_command_fn=lambda args, timeout=10: (1, "", "not signed in"),
            which_fn=lambda b: "/usr/bin/agy" if b == "agy" else None,
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(failed)
        self.assertEqual(failed["remaining"], "unknown")
        self.assertIn("not signed in", failed["reason"])

        # Out-of-bounds fraction and NaN must be rejected, never reported as verified.
        bad_payload = {
            "quota": {
                "too-high": {"remaining_fraction": 1.5},
                "negative": {"remaining_fraction": -0.2},
                "disabled-bucket": {"remaining_fraction": 0.9, "disabled": True},
            }
        }
        invalid_nums = probes.probe_agy(
            run_command_fn=lambda args, timeout=10: (0, json.dumps(bad_payload), ""),
            which_fn=lambda b: "/usr/bin/agy" if b == "agy" else None,
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(invalid_nums)
        self.assertEqual(invalid_nums["remaining"], "unknown")
        self.assertEqual(invalid_nums["status"], "unverified")

    def test_fcc_http_429_and_network_error_redact_secrets(self):
        rate_limited = probes.probe_fcc(
            http_get_fn=lambda url, headers=None, timeout=10: (
                429,
                {"Retry-After": "60"},
                "rate limit exceeded",
            ),
            env={"NVIDIA_API_KEY": "nvapi-secretValue999"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(rate_limited)
        self.assertEqual(rate_limited["remaining"], "unknown")
        self.assertEqual(rate_limited["status"], "unverified")
        self.assertEqual(rate_limited["reset"], "2027-01-01T14:01:00Z")
        self.assertIn("HTTP 429", rate_limited["reason"])

        def raise_secret_error(url, headers=None, timeout=10):
            raise urllib.error.URLError("rejected key nvapi-secretValue999")

        net_err = probes.probe_fcc(
            http_get_fn=raise_secret_error,
            env={"NVIDIA_API_KEY": "nvapi-secretValue999"},
            now_fn=fixed_now,
        )
        self.assertValidBoardRecord(net_err)
        self.assertEqual(net_err["remaining"], "unknown")
        self.assertNotIn("nvapi-secretValue999", net_err["reason"])
        self.assertIn("[REDACTED_TOKEN]", net_err["reason"])

    # --- Full JSON document & quota_router CLI integration ---

    def test_probe_all_produces_single_board_json_for_all_seeded_engines(self):
        seeded_names = [e["name"] for e in router.ENGINE_SEEDS]
        fake_copilot = {
            "copilot_plan": "individual",
            "quota_reset_date_utc": "2027-02-01T00:00:00.000Z",
            "quota_snapshots": {
                "premium_interactions": {
                    "unlimited": False,
                    "remaining": 200,
                    "entitlement": 200,
                    "percent_remaining": 100.0,
                }
            },
        }
        report = probes.probe_all(
            providers=seeded_names,
            run_command_fn=lambda args, timeout=10: (0, json.dumps(fake_copilot), ""),
            which_fn=lambda b: "/usr/bin/gh" if b == "gh" else None,
            env={},
            now_fn=fixed_now,
        )

        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["checked_at"], FIXED_NOW_ISO)
        self.assertEqual([p["tool"] for p in report["providers"]], seeded_names)
        for item in report["providers"]:
            self.assertValidBoardRecord(item)
        by_tool = {p["tool"]: p for p in report["providers"]}
        self.assertEqual(by_tool["copilot"]["status"], "verified")
        for unverified_tool in ("fcc", "agy", "ember", "gemini", "antigravity-cloud"):
            self.assertEqual(by_tool[unverified_tool]["status"], "unverified")
            self.assertEqual(by_tool[unverified_tool]["remaining"], "unknown")

    def test_router_probe_cli_is_read_only_and_writes_board_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_path = root / "board" / "quota-board.json"
            missing_state = root / "engines.json"

            # Verify probe_quotas does not create engines.json when absent.
            report = router.probe_quotas(
                providers=["gemini", "ember", "antigravity-cloud"],
                state_path=missing_state,
                output_path=out_path,
                now_fn=fixed_now,
            )
            self.assertFalse(missing_state.exists())
            self.assertTrue(out_path.is_file())
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(written, report)
            self.assertEqual(
                [p["tool"] for p in written["providers"]],
                ["gemini", "ember", "antigravity-cloud"],
            )

            # Verify CLI entrypoint `quota_router.py probe` works end to end.
            stdout_buf = io.StringIO()
            cli_out = root / "cli-board.json"
            with contextlib.redirect_stdout(stdout_buf):
                rc = router.main(["probe", "--engine", "gemini", "--out", str(cli_out)])
            self.assertEqual(rc, 0)
            cli_doc = json.loads(stdout_buf.getvalue())
            self.assertEqual(len(cli_doc["providers"]), 1)
            self.assertEqual(cli_doc["providers"][0]["tool"], "gemini")
            self.assertEqual(cli_doc["providers"][0]["remaining"], "unknown")
            self.assertEqual(cli_doc["providers"][0]["status"], "unverified")
            self.assertEqual(json.loads(cli_out.read_text(encoding="utf-8")), cli_doc)

            # Invalid timeout returns exit code 2.
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                bad_rc = router.main(["probe", "--engine", "gemini", "--timeout", "0"])
            self.assertEqual(bad_rc, 2)


if __name__ == "__main__":
    unittest.main()
