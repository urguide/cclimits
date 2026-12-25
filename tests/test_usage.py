"""
Tests for API usage functions (mock both credentials and HTTP).
"""

import base64
import json
import subprocess
import time
from pathlib import Path
from unittest.mock import patch, MagicMock, call
import pytest
import cclimits
from cclimits import (
    get_grok_usage,
    NO_CREDS_ERROR,
    _is_transient_error,
    get_claude_usage,
    HttpResponse,
    backoff_remaining,
    DEFAULT_BACKOFF,
    MAX_BACKOFF,
    get_codex_usage,
    get_gemini_usage,
    get_antigravity_credentials,
    get_antigravity_usage,
    _normalize_antigravity_models,
    _earliest_antigravity_reset,
    get_zai_usage,
    zai_quota_rate,
    GEMINI_TIERS
)


class TestGetClaudeUsage:
    """Tests for get_claude_usage() function."""

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_successful_usage(self, mock_get, mock_creds):
        """Test successful Claude usage retrieval."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(200, {
            "five_hour": {
                "utilization": 45.5,
                "resets_at": "2025-01-02T10:30:00Z"
            },
            "seven_day": {
                "utilization": 72.3,
                "resets_at": "2025-01-08T00:00:00Z"
            },
            "seven_day_opus": {
                "utilization": 30.0
            }
        }, {})

        result = get_claude_usage()

        assert result["status"] == "ok"
        assert "45.5%" in result["five_hour"]["used"]
        assert "54.5%" in result["five_hour"]["remaining"]
        assert "72.3%" in result["seven_day"]["used"]
        assert "27.7%" in result["seven_day"]["remaining"]
        assert result["opus"]["used"] == "30.0%"

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_expired_token(self, mock_get, mock_creds):
        """Test handling expired token."""
        mock_creds.return_value = "expired-token"
        mock_get.return_value = HttpResponse(401, "Unauthorized", {})

        result = get_claude_usage()

        assert result["error"] == "Token expired"
        assert "re-authenticate" in result["hint"]

    @patch('cclimits.ensure_claude_token')
    def test_no_credentials(self, mock_creds):
        """Test when no credentials are found."""
        mock_creds.return_value = None

        result = get_claude_usage()

        assert result["error"] == "No credentials found"
        assert "authenticate first" in result["hint"]

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_http_error(self, mock_get, mock_creds):
        """Test HTTP error response."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(500, "Internal Server Error", {})

        result = get_claude_usage()

        assert result["error"] == "HTTP 500"
        assert "Internal Server Error" in result["details"][:50]

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_partial_data(self, mock_get, mock_creds):
        """Test when only partial data is returned."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(200, {
            "five_hour": {
                "utilization": 50.0,
                "resets_at": "2025-01-02T10:00:00Z"
            }
            # Missing seven_day data
        }, {})

        result = get_claude_usage()

        assert result["status"] == "ok"
        assert "five_hour" in result
        assert "seven_day" not in result


    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_429_makes_retry_after_the_next_allowed_probe(self, mock_get, mock_creds):
        """The endpoint's clock, not ours: a 429 has to buy silence, not a retry."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(
            429, {"error": {"type": "rate_limit_error"}}, {"retry-after": "1834"}
        )

        result = get_claude_usage()

        assert result["error"] == "HTTP 429"
        assert result["rate_limited"] is True
        assert 1800 <= result["retry_in"] <= 1834
        assert 1800 <= backoff_remaining("claude") <= 1834

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_429_retry_after_capped_at_one_hour(self, mock_get, mock_creds):
        """Claude Code's own ceiling: re-probing hourly re-records anyway."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(429, "nope", {"retry-after": "86400"})

        assert get_claude_usage()["retry_in"] == MAX_BACKOFF

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_429_without_retry_after_uses_default_window(self, mock_get, mock_creds):
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(429, "Too Many Requests", {})

        assert get_claude_usage()["retry_in"] == DEFAULT_BACKOFF

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_headerless_429_repeats_back_off_further(self, mock_get, mock_creds):
        """An endpoint that keeps refusing gets less traffic, not the same."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(429, "Too Many Requests", {})

        first = get_claude_usage()["retry_in"]
        second = get_claude_usage()["retry_in"]

        assert second == first * 2

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_success_clears_the_deadline(self, mock_get, mock_creds):
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(429, "Too Many Requests", {})
        get_claude_usage()
        assert backoff_remaining("claude") > 0

        mock_get.return_value = HttpResponse(200, {
            "five_hour": {"utilization": 10.0, "resets_at": "2025-01-02T10:30:00Z"}
        }, {})

        assert get_claude_usage()["status"] == "ok"
        assert backoff_remaining("claude") == 0


    def _write_expired_claude_credentials(self):
        """A credential file with a past `expiresAt`, as left by a failed refresh."""
        import json
        path = cclimits.CLAUDE_CRED_PATHS[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "expired-token",
            "refreshToken": "rt",
            "expiresAt": int((time.time() - 9 * 3600) * 1000),
        }}))

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_429_on_a_dead_token_is_reported_as_expired(self, mock_get, mock_creds):
        """Anthropic answers a logged-out token with 429, not 401.

        Without this the status line reads "outage" and keeps the last good
        percentages, so nine hours logged out looked like a healthy 98%.
        """
        mock_creds.return_value = "expired-token"
        self._write_expired_claude_credentials()
        mock_get.return_value = HttpResponse(429, {"error": {"type": "rate_limit_error"}}, {"retry-after": "3048"})

        result = get_claude_usage()

        assert result["error"] == "Token expired"
        assert result["token_status"] == "expired"
        assert result["http_status"] == 429
        assert "re-authenticate" in result["hint"]

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_dead_token_still_honours_the_rate_limit_window(self, mock_get, mock_creds):
        """The label changes; the endpoint's silence request still stands."""
        mock_creds.return_value = "expired-token"
        self._write_expired_claude_credentials()
        mock_get.return_value = HttpResponse(429, "nope", {"retry-after": "3048"})

        get_claude_usage()

        assert backoff_remaining("claude") > 0

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_any_failure_with_a_dead_token_is_labelled_expired(self, mock_get, mock_creds):
        mock_creds.return_value = "expired-token"
        self._write_expired_claude_credentials()
        mock_get.return_value = HttpResponse(500, "Internal Server Error", {})

        assert get_claude_usage()["token_status"] == "expired"

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_401_also_carries_the_status_the_renderers_key_on(self, mock_get, mock_creds):
        mock_creds.return_value = "expired-token"
        mock_get.return_value = HttpResponse(401, "Unauthorized", {})

        result = get_claude_usage()

        assert result["token_status"] == "expired"
        assert "http_status" not in result

    @patch('cclimits.ensure_claude_token')
    @patch('cclimits.http_request')
    def test_an_unknown_credential_expiry_stays_an_outage(self, mock_get, mock_creds):
        """Keychain and env tokens have no expiry field: unknown is not expired."""
        mock_creds.return_value = "test-token"
        mock_get.return_value = HttpResponse(500, "Internal Server Error", {})

        result = get_claude_usage()

        assert result["error"] == "HTTP 500"
        assert "token_status" not in result

class TestGetCodexUsage:
    """Tests for get_codex_usage() function."""

    @patch('cclimits.get_openai_credentials')
    @patch('cclimits.http_get')
    def test_oauth_success(self, mock_get, mock_creds):
        """Test successful Codex usage via OAuth."""
        mock_creds.return_value = {
            "access_token": "test-oauth-token",
            "account_id": "test-account-id"
        }
        mock_get.return_value = (200, {
            "plan_type": "Plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 35.0,
                    "limit_window_seconds": 18000,
                    "reset_after_seconds": 7200
                },
                "secondary_window": {
                    "used_percent": 68.5,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 345600
                },
                "limit_reached": False
            },
            "code_review_rate_limit": {
                "primary_window": {
                    "used_percent": 15.0
                }
            }
        })

        result = get_codex_usage()

        assert result["status"] == "ok"
        assert result["auth"] == "OAuth (ChatGPT)"
        assert result["plan"] == "Plus"
        assert result["primary_window"]["used"] == "35.0%"
        assert result["secondary_window"]["used"] == "68.5%"
        assert result["code_review"]["used"] == "15.0%"

    @patch('cclimits.get_openai_credentials')
    @patch('cclimits.http_get')
    def test_weekly_only_in_primary_slot(self, mock_get, mock_creds):
        """Weekly-only accounts return the 7d window in the primary slot with
        secondary null (quotio#356) — it must classify as the 7d bucket, not
        be mislabeled 5h or dropped."""
        mock_creds.return_value = {
            "access_token": "test-oauth-token",
            "account_id": "test-account-id"
        }
        mock_get.return_value = (200, {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 6,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 555731
                },
                "secondary_window": None
            }
        })

        result = get_codex_usage()

        assert result["status"] == "ok"
        assert "primary_window" not in result
        assert result["secondary_window"]["used"] == "6%"
        assert result["secondary_window"]["window"] == "7d"

    @patch('cclimits.get_openai_credentials')
    @patch('cclimits.http_get')
    def test_windows_classified_by_duration_not_slot(self, mock_get, mock_creds):
        """Even if the API swaps slot order, each window is bucketed by its own
        limit_window_seconds (<=24h -> 5h, longer -> 7d)."""
        mock_creds.return_value = {
            "access_token": "test-oauth-token",
            "account_id": "test-account-id"
        }
        mock_get.return_value = (200, {
            "plan_type": "Plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 68.5,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 345600
                },
                "secondary_window": {
                    "used_percent": 35.0,
                    "limit_window_seconds": 18000,
                    "reset_after_seconds": 7200
                }
            }
        })

        result = get_codex_usage()

        assert result["primary_window"]["used"] == "35.0%"
        assert result["primary_window"]["window"] == "5h"
        assert result["secondary_window"]["used"] == "68.5%"
        assert result["secondary_window"]["window"] == "7d"

    @patch('cclimits.get_openai_credentials')
    @patch('cclimits.http_get')
    def test_api_key_validation(self, mock_get, mock_creds):
        """Test Codex usage with API key (no OAuth)."""
        mock_creds.return_value = {
            "api_key": "sk-test-api-key"
        }
        mock_get.return_value = (200, {"object": "list", "data": []})

        result = get_codex_usage()

        assert result["api_key_valid"] is True
        assert "API key valid but no subscription quota API" in result["note"]

    @patch('cclimits.get_openai_credentials')
    def test_no_credentials(self, mock_creds):
        """Test when no credentials are found."""
        mock_creds.return_value = {}

        result = get_codex_usage()

        assert result["error"] == "No credentials found"
        assert "codex login" in result["hint"]

    @patch('cclimits.get_openai_credentials')
    @patch('cclimits.http_get')
    def test_oauth_expired(self, mock_get, mock_creds):
        """Test expired OAuth token."""
        mock_creds.return_value = {
            "access_token": "expired-token",
            "account_id": "test-account-id"
        }
        mock_get.return_value = (401, "Unauthorized")

        result = get_codex_usage()

        assert result["token_status"] == "expired"
        assert "re-authenticate" in result["hint_refresh"]

    @pytest.mark.parametrize("status", [0, 429, 500, 503])
    def test_outage_is_not_an_authentication_failure(self, status):
        with patch('cclimits.ensure_codex_credentials', return_value={
            "access_token": "fake", "account_id": "fake", "api_key": "fake-key",
        }), patch('cclimits.http_get', return_value=(status, "upstream unavailable")):
            result = get_codex_usage()
        assert result["error"] == f"API error ({status})"
        assert _is_transient_error(result)

    def test_forbidden_is_not_transient(self):
        with patch('cclimits.ensure_codex_credentials', return_value={
            "access_token": "fake", "account_id": "fake",
        }), patch('cclimits.http_get', return_value=(403, "forbidden")):
            result = get_codex_usage()
        assert not _is_transient_error(result)
        assert "403" in result["error"]


class TestGetGeminiUsage:
    """Tests for get_gemini_usage() function."""

    @patch('cclimits.get_gemini_credentials')
    @patch('cclimits.http_post')
    @patch('cclimits.http_get')
    def test_oauth_success(self, mock_get, mock_post, mock_creds):
        """Test successful Gemini usage via OAuth."""
        mock_creds.return_value = {
            "access_token": "test-token",
            "expiry_date": "9999999999000"
        }
        # Mock multiple http_post calls and http_get calls
        mock_post.side_effect = [
            (200, {  # loadCodeAssist response
                "currentTier": {"name": "Free"},
                "cloudaicompanionProject": "test-project"
            }),
            (200, {  # retrieveUserQuota response
                "buckets": [
                    {
                        "modelId": "gemini-2.5-flash",
                        "remainingFraction": 0.65,
                        "resetTime": "2025-01-03T12:00:00Z"
                    }
                ]
            })
        ]
        mock_get.return_value = (200, {"ok": True})

        result = get_gemini_usage()

        assert result["status"] == "ok"
        assert result["auth"] == "OAuth (Google Account)"
        assert result["tier"] == "Free"
        assert "models" in result
        assert "gemini-2.5-flash" in result["models"]

    @patch('cclimits.get_gemini_credentials')
    @patch('cclimits.http_get')
    def test_api_key_user(self, mock_get, mock_creds):
        """Test Gemini usage with API key."""
        mock_creds.return_value = {
            "api_key": "test-api-key"
        }
        mock_get.return_value = (200, {
            "id": "123456",
            "email": "test@example.com"
        })

        result = get_gemini_usage()

        assert result["auth"] == "API Key"
        assert "aistudio.google.com" in result["hint"]

    @patch('cclimits.get_gemini_credentials')
    def test_no_credentials(self, mock_creds):
        """Test when no Gemini credentials are found."""
        mock_creds.return_value = None

        result = get_gemini_usage()

        assert result["error"] == "No credentials found"
        assert "GEMINI_API_KEY" in result["hint"]

    @pytest.mark.parametrize("status", [0, 401, 403, 429, 503])
    @pytest.mark.parametrize("stage", ["load", "quota"])
    def test_api_failure_is_visible_and_classified(self, status, stage, capsys):
        import cclimits
        responses = [(status, "unavailable")]
        if stage == "quota":
            responses.insert(0, (200, {"cloudaicompanionProject": "fake"}))
        with patch('cclimits.get_gemini_credentials', return_value={"access_token": "fake"}), \
                patch('cclimits.http_post', side_effect=responses), \
                patch('cclimits.http_get', return_value=(200, {"email": "fake@example.com"})):
            result = get_gemini_usage()
        assert result.get("status") != "ok"
        assert "error" in result or result.get("token_status") == "expired"
        assert _is_transient_error(result) == (status not in (401, 403))
        assert not cclimits._is_good_cache_entry(result)
        cclimits.print_oneline({"gemini": result}, compact=True)
        assert capsys.readouterr().out.strip() in ("Gemini:ERR", "Gemini:expired")

    @pytest.mark.parametrize("quota", [{}, {"buckets": []}, "not json"])
    def test_missing_quota_does_not_replace_good_cache(self, quota):
        import cclimits
        previous = {"status": "ok", "models": {"gemini-2.5-flash": {"used": "20%"}}}
        with patch('cclimits.get_gemini_credentials', return_value={"access_token": "fake"}), \
                patch('cclimits.http_post', side_effect=[
                    (200, {"cloudaicompanionProject": "fake"}), (200, quota),
                ]):
            result = get_gemini_usage()
        assert "error" in result
        assert cclimits.merge_cache_data({"gemini": previous}, {"gemini": result})["gemini"] == previous


class TestGetAntigravityUsage:
    """Tests for Antigravity usage retrieval."""

    def test_cli_surface_exposes_argon_in_usage_and_detailed_output(self, monkeypatch, capsys):
        from cclimits import print_section

        monkeypatch.setattr("cclimits.get_antigravity_credentials", lambda: {"access_token": "test-token"})

        def post(url, headers, body):
            assert headers["User-Agent"].startswith("antigravity/cli/")
            if url.endswith(":loadCodeAssist"):
                return 200, {"cloudaicompanionProject": "test-project"}
            if url.endswith(":fetchAvailableModels"):
                assert body["project"] == "test-project"
                return 200, {"models": {"gemini-4-argon-high": {
                    "quotaInfo": {"remainingFraction": 0.38, "resetTime": "2030-01-04T00:00:00Z"}
                }}}
            assert url.endswith(":retrieveUserQuotaSummary")
            return 200, {"groups": [{
                "displayName": "Gemini Models",
                "buckets": [
                    {"window": "weekly", "remainingFraction": 0.5},
                    {"window": "5h", "remainingFraction": 0.38, "resetTime": "2030-01-04T00:00:00Z"},
                ],
            }]}

        monkeypatch.setattr("cclimits.http_post", post)
        result = get_antigravity_usage()
        assert result["models"][0]["remaining_pct"] == 38
        assert result["windows"]["group"] == "Gemini Models"
        assert result["windows"]["weekly"]["used_pct"] == 50
        print_section("Google Antigravity", result)
        output = capsys.readouterr().out
        assert "gemini-4-argon-high" in output
        assert "38%" in output
        assert "Weekly: 50% used" in output

    def test_normalize_models_sorts_by_remaining_quota(self):
        """Test Antigravity model normalization and tightest-first sorting."""
        result = _normalize_antigravity_models({
            "models": {
                "gemini-3-pro": {"quotaInfo": {"remainingFraction": 0.92, "resetTime": "2026-05-30T18:00:00Z"}},
                "claude-opus-4-5-thinking": {"quotaInfo": {"remainingFraction": 0.65, "resetTime": "2026-05-30T17:00:00Z"}},
            }
        })

        assert result[0]["name"] == "claude-opus-4-5-thinking"
        assert result[0]["remaining_pct"] == 65
        assert result[1]["remaining_pct"] == 92

    @patch('cclimits.get_antigravity_credentials')
    @patch('cclimits.http_post')
    def test_successful_usage(self, mock_post, mock_creds):
        """Test successful Antigravity two-step API flow."""
        mock_creds.return_value = {"access_token": "test-token", "source": "env"}
        mock_post.side_effect = [
            (200, {
                "cloudaicompanionProject": {"id": "test-project"},
                "currentTier": {"id": "free"},
            }),
            (200, {
                "models": {
                    "gemini-3-pro": {"quotaInfo": {"remainingFraction": 0.92, "resetTime": "2026-05-30T18:00:00Z"}},
                    "claude-sonnet-4-6": {"quotaInfo": {"remainingFraction": 0.71, "resetTime": "2026-05-30T18:00:00Z"}},
                }
            }),
            (200, {"groups": [
                {"displayName": "Gemini Models", "buckets": [
                    {"window": "5h", "remainingFraction": 0.6, "resetTime": "2026-05-30T18:00:00Z"},
                    {"window": "weekly", "remainingFraction": 0.9},
                ]},
                {"displayName": "Claude and GPT models", "buckets": [
                    {"window": "5h", "remainingFraction": 1.0},
                    {"window": "weekly", "remainingFraction": 1.0},
                ]},
            ]}),
        ]

        result = get_antigravity_usage()

        assert result["status"] == "ok"
        assert result["project_id"] == "test-project"
        assert result["subscription_tier"] == "free"
        assert result["summary"] == {
            "model_count": 2,
            "min_remaining_pct": 71,
            "avg_remaining_pct": 82,
            "next_reset_in": "Now",  # mock resetTime is in the past
        }
        assert result["models"][0]["name"] == "claude-sonnet-4-6"
        # Weekly window only exists in retrieveUserQuotaSummary; the binding
        # group (highest usage) is selected for the rolling/weekly display.
        assert result["windows"]["group"] == "Gemini Models"
        assert result["windows"]["five_hour"]["used_pct"] == 40
        assert result["windows"]["weekly"]["used_pct"] == 10

    @patch('cclimits.get_antigravity_credentials')
    @patch('cclimits.http_post')
    def test_summary_endpoint_absent_falls_back_to_per_model(self, mock_post, mock_creds):
        """A failed retrieveUserQuotaSummary must not fail the whole lookup."""
        mock_creds.return_value = {"access_token": "test-token"}
        mock_post.side_effect = [
            (200, {"cloudaicompanionProject": "p", "currentTier": {"id": "free"}}),
            (200, {"models": {"gemini-3-pro": {"quotaInfo": {"remainingFraction": 0.5, "resetTime": "2030-01-04T00:00:00Z"}}}}),
            (0, "Connection error"),  # summary endpoint unavailable
        ]
        result = get_antigravity_usage()
        assert result["status"] == "ok"
        assert "windows" not in result
        assert result["summary"]["min_remaining_pct"] == 50


    def test_earliest_reset_picks_soonest_and_skips_bad(self):
        """_earliest_antigravity_reset returns the soonest ISO time, ignoring empty/garbage."""
        earliest = _earliest_antigravity_reset([
            {"reset_time": "2026-05-30T18:00:00Z"},
            {"reset_time": "2026-05-30T17:00:00Z"},
            {"reset_time": ""},
            {"reset_time": "garbage"},
        ])
        assert earliest == "2026-05-30T17:00:00Z"
        assert _earliest_antigravity_reset([{"reset_time": ""}]) is None

    def test_normalize_groups_extracts_five_hour_and_weekly(self):
        from cclimits import _normalize_antigravity_groups
        groups = _normalize_antigravity_groups({"groups": [
            {"displayName": "Gemini Models", "buckets": [
                {"window": "weekly", "remainingFraction": 0.92, "resetTime": "2030-01-06T00:00:00Z"},
                {"window": "5h", "remainingFraction": 0.78, "resetTime": "2030-01-04T00:00:00Z"},
            ]},
            {"displayName": "Claude and GPT models", "buckets": [
                {"window": "weekly", "remainingFraction": 1.0},
                {"window": "5h", "remainingFraction": 1.0},
            ]},
        ]})
        assert [g["name"] for g in groups] == ["Gemini Models", "Claude and GPT models"]
        assert groups[0]["five_hour"]["used_pct"] == 22
        assert groups[0]["weekly"]["used_pct"] == 8
        assert groups[0]["max_used_pct"] == 22
        assert groups[1]["max_used_pct"] == 0

    def test_render_antigravity_both_shows_both_groups_five_hour_weekly(self):
        from cclimits import _render_antigravity, _compact_oneline
        data = {
            "status": "ok", "summary": {"model_count": 0, "min_remaining_pct": 0, "avg_remaining_pct": 0},
            "groups": [
                {"name": "Gemini Models",
                 "five_hour": {"used_pct": 22, "reset_time": "2030-01-04T00:00:00Z"},
                 "weekly": {"used_pct": 8, "reset_time": "2030-01-06T00:00:00Z"}, "max_used_pct": 22},
                {"name": "Claude and GPT models",
                 "five_hour": {"used_pct": 0, "reset_time": ""},
                 "weekly": {"used_pct": 0, "reset_time": ""}, "max_used_pct": 0},
            ],
            "windows": {"group": "Gemini Models",
                        "five_hour": {"used_pct": 22, "reset_time": "2030-01-04T00:00:00Z"},
                        "weekly": {"used_pct": 8, "reset_time": "2030-01-06T00:00:00Z"}},
            "models": [],
        }
        out = _render_antigravity(data, "both", False, show_resets=True)
        # Both group slots present, each "5h/weekly" usage with its own resets,
        # groups delimited by a bare "|" (no spaces).
        assert "22%/8%" in out
        assert "0%/0%" in out
        assert "|" in out and " / " not in out
        assert out.count("↻") == 1  # only the Gemini group has resets; Claude's absent pair is dropped
        assert "↻" not in _compact_oneline(out)  # both countdowns collapse, no raw glyph
        assert _compact_oneline(out).split(":", 1)[1] == "22%/8%(1131d/1133d)|0%/0%"

    def test_render_antigravity_no_windows_falls_back_to_models(self):
        from cclimits import _render_antigravity
        data = {
            "status": "ok", "summary": {"model_count": 1, "min_remaining_pct": 50, "avg_remaining_pct": 50},
            "models": [{"name": "gemini-3-pro", "remaining_pct": 50, "reset_time": ""}],
        }
        assert _render_antigravity(data, "5h", False) == "Antigravity: 50% (1 models) ✅"

    @patch('cclimits.get_antigravity_credentials')
    def test_no_credentials(self, mock_creds):
        """Test missing Antigravity credentials."""
        mock_creds.return_value = None

        result = get_antigravity_usage()

        assert result["error"] == "No credentials found"
        assert "ANTIGRAVITY_REFRESH_TOKEN" in result["hint"]

    def test_credentials_from_oauth_token_file(self, tmp_path, monkeypatch):
        """get_antigravity_credentials reads ~/.gemini/antigravity-cli/antigravity-oauth-token."""
        token_file = tmp_path / "antigravity-cli" / "antigravity-oauth-token"
        token_file.parent.mkdir(parents=True)
        token_file.write_text(json.dumps({
            "token": {
                "access_token": "ya29.test-access",
                "refresh_token": "1//test-refresh",
                "expiry": "2030-01-01T00:00:00Z",
            },
            "auth_method": "consumer",
        }))

        monkeypatch.delenv("ANTIGRAVITY_REFRESH_TOKEN", raising=False)
        monkeypatch.delenv("ANTIGRAVITY_ACCESS_TOKEN", raising=False)
        monkeypatch.setattr(
            "cclimits.ANTIGRAVITY_TOKEN_PATHS",
            [token_file],
        )

        creds = get_antigravity_credentials()

        assert creds is not None
        assert creds["source"] == "file"
        assert creds["access_token"] == "ya29.test-access"
        assert creds["refresh_token"] == "1//test-refresh"

    @pytest.mark.parametrize("platform,encoded", [("linux", False), ("darwin", False), ("darwin", True)])
    def test_credentials_from_keyring(self, monkeypatch, platform, encoded):
        """get_antigravity_credentials reads from the OS keyring when no file exists."""
        payload = json.dumps({
            "token": {
                "access_token": "ya29.keyring-access",
                "refresh_token": "1//keyring-refresh",
                "expiry": "2030-01-01T00:00:00Z",
            },
            "auth_method": "consumer",
        })
        if encoded:
            payload = "go-keyring-base64:" + base64.b64encode(payload.encode()).decode() + "\n"
        monkeypatch.setattr("cclimits.sys.platform", platform)
        monkeypatch.setattr(
            "cclimits.subprocess.run",
            MagicMock(return_value=subprocess.CompletedProcess([], 0, payload, "")),
        )

        creds = get_antigravity_credentials()

        assert creds is not None
        assert creds["source"] == "keyring"
        assert creds["access_token"] == "ya29.keyring-access"
        assert creds["refresh_token"] == "1//keyring-refresh"

    def test_invalid_keyring_encoding_falls_back_to_env(self, monkeypatch):
        monkeypatch.setattr("cclimits.sys.platform", "darwin")
        monkeypatch.setenv("ANTIGRAVITY_ACCESS_TOKEN", "env-access")
        cclimits.subprocess.run.return_value = subprocess.CompletedProcess(
            [], 0, "go-keyring-base64:not-valid!", ""
        )
        assert get_antigravity_credentials() == {"source": "env", "access_token": "env-access"}


class TestGetZaiUsage:
    """Tests for get_zai_usage() function."""

    @patch('cclimits.get_zai_credentials')
    @patch('cclimits.http_get')
    def test_successful_usage(self, mock_get, mock_creds):
        """Test successful Z.AI usage retrieval."""
        mock_creds.return_value = "test-api-key"
        
        # Mock quota endpoint response
        def get_side_effect(url, headers, **kwargs):
            if "quota/limit" in url:
                return (200, {
                    "success": True,
                    "data": {
                        "limits": [
                            {
                                "type": "TOKENS_LIMIT",
                                "usage": 10000000,
                                "currentValue": 3500000,
                                "remaining": 6500000,
                                "percentage": 35.0,
                                "nextResetTime": 1704355200000
                            },
                            {
                                "type": "TIME_LIMIT",
                                "usage": 1000,
                                "currentValue": 250,
                                "remaining": 750
                            }
                        ]
                    }
                })
            elif "model-usage" in url:
                return (200, {
                    "success": True,
                    "data": {
                        "totalUsage": {
                            "totalModelCallCount": 1523,
                            "totalTokensUsage": 4500000
                        }
                    }
                })
            return (404, {})
        
        mock_get.side_effect = get_side_effect

        result = get_zai_usage()

        assert result["status"] == "ok"
        assert result["token_quota"]["used"] == 3500000
        assert result["token_quota"]["percentage"] == 35.0

    @patch('cclimits.get_zai_credentials')
    def test_no_credentials(self, mock_creds):
        """Test when no Z.AI credentials are found."""
        mock_creds.return_value = None

        result = get_zai_usage()

        assert result["error"] == "No credentials found"
        assert "ZAI_API_KEY" in result["hint"]
        assert "billing" in result["dashboard"]


class TestGeminiTiers:
    """Tests for GEMINI_TIERS constant."""

    def test_tiers_structure(self):
        """Test that GEMINI_TIERS has correct structure."""
        assert "3-Flash" in GEMINI_TIERS
        assert "Flash" in GEMINI_TIERS
        assert "Pro" in GEMINI_TIERS

    def test_flash_tier_models(self):
        """Test Flash tier model IDs."""
        flash_models = GEMINI_TIERS["Flash"]
        assert "gemini-2.5-flash" in flash_models
        assert "gemini-2.5-flash-lite" in flash_models
        assert "gemini-2.0-flash" in flash_models

    def test_pro_tier_models(self):
        """Test Pro tier model IDs."""
        pro_models = GEMINI_TIERS["Pro"]
        assert "gemini-2.5-pro" in pro_models
        assert "gemini-3-pro-preview" in pro_models

    def test_3_flash_tier_models(self):
        """Test 3-Flash tier model IDs."""
        flash3_models = GEMINI_TIERS["3-Flash"]
        assert "gemini-3-flash-preview" in flash3_models


class TestZaiQuotaRate:
    """Peak window is 06:00-10:00 UTC (14:00-18:00 UTC+8); computed client-side."""

    def test_peak_hours(self):
        from datetime import datetime, timezone
        rate = zai_quota_rate(datetime(2026, 7, 24, 7, 30, tzinfo=timezone.utc))
        assert rate["peak"] is True
        assert rate["multiplier"] == "3x"
        assert rate["changes_in"] == "2h 30m"

    def test_offpeak_promo_before_october(self):
        from datetime import datetime, timezone
        rate = zai_quota_rate(datetime(2026, 7, 24, 12, 0, tzinfo=timezone.utc))
        assert rate["peak"] is False
        assert rate["multiplier"] == "1x (promo)"
        assert rate["changes_in"] == "18h 0m"  # next 06:00 UTC

    def test_offpeak_after_promo_ends(self):
        from datetime import datetime, timezone
        rate = zai_quota_rate(datetime(2026, 10, 1, 3, 0, tzinfo=timezone.utc))
        assert rate["peak"] is False
        assert rate["multiplier"] == "2x"
        assert rate["changes_in"] == "3h 0m"

    def test_boundaries(self):
        from datetime import datetime, timezone
        assert zai_quota_rate(datetime(2026, 7, 24, 6, 0, tzinfo=timezone.utc))["peak"] is True
        assert zai_quota_rate(datetime(2026, 7, 24, 10, 0, tzinfo=timezone.utc))["peak"] is False
        assert zai_quota_rate(datetime(2026, 7, 24, 5, 59, tzinfo=timezone.utc))["peak"] is False


class TestZaiSparseQuota:
    """Z.AI TOKENS_LIMIT often has only percentage + nextResetTime — no fake zeros."""

    @patch('cclimits.get_zai_credentials')
    @patch('cclimits.http_get')
    def test_percentage_only_omits_counts(self, mock_get, mock_creds):
        mock_creds.return_value = "test-api-key"

        def get_side_effect(url, headers, **kwargs):
            if "quota/limit" in url:
                return (200, {
                    "success": True,
                    "data": {
                        "level": "max",
                        "limits": [
                            {"type": "TOKENS_LIMIT", "percentage": 1, "nextResetTime": 9999999999999},
                            {"type": "TIME_LIMIT", "usage": 4000, "currentValue": 0, "remaining": 4000},
                        ]
                    }
                })
            return (500, {})

        mock_get.side_effect = get_side_effect
        result = get_zai_usage()

        assert result["status"] == "ok"
        assert result["plan"] == "max"
        assert result["token_quota"]["percentage"] == 1
        for absent in ("limit", "used", "remaining"):
            assert absent not in result["token_quota"]
        assert result["mcp_quota"] == {"limit": 4000, "used": 0, "remaining": 4000}
        assert result["quota_rate"]["multiplier"] in ("3x", "2x", "1x (promo)")

    @patch('cclimits.get_zai_credentials')
    @patch('cclimits.http_get')
    def test_all_endpoints_down_reports_error(self, mock_get, mock_creds):
        """Network/API failure must surface as an explicit error, not a silent empty dict."""
        mock_creds.return_value = "test-api-key"
        mock_get.return_value = (0, None)

        result = get_zai_usage()

        assert result["error"] == "Could not fetch usage"
        assert "status" not in result


def _grok_jwt(exp: float) -> str:
    """Unsigned JWT carrying just an ``exp`` claim (only the payload is read)."""
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{seg({'alg': 'none'})}.{seg({'exp': int(exp), 'tier': 1})}.sig"


class TestGetGrokUsage:
    """Tests for Grok Build's internal credits/billing API."""

    def _creds(self, exp_offset=3600):
        return {"access_token": _grok_jwt(time.time() + exp_offset),
                "entry": {"user_id": "user-123", "email": "user@example.com"},
                "source": "grok-cli"}

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_successful_weekly_credits(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds(exp_offset=7200)
        mock_get.return_value = (200, {
            "config": {
                "creditUsagePercent": 55.0,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "start": "2099-08-09T07:30:57Z",
                    "end": "2099-08-16T07:30:57Z",
                },
                "productUsage": [
                    {"product": "GrokBuild", "usagePercent": 53.0},
                    {"product": "GrokChat", "usagePercent": 2.0},
                    {"product": "GrokImagine"},
                ],
                "onDemandCap": {"val": 1200},
                "onDemandUsed": {"val": 250},
                "prepaidBalance": {"val": 500},
                "isUnifiedBillingUser": True,
                "topUpMethod": "TOP_UP_METHOD_SAVED_PAYMENT_METHOD",
            },
            "onDemandEnabled": True,
            "subscriptionTier": "SuperGrok",
        })

        result = get_grok_usage()

        assert result["status"] == "ok"
        assert result["plan"] == "SuperGrok"
        assert result["account"] == "user@example.com"
        assert result["credit_usage"]["percentage"] == 55.0
        assert result["credit_usage"]["period"] == "7d"
        assert result["credit_usage"]["resets_in"] != "N/A"
        assert result["product_usage"] == [
            {"product": "GrokBuild", "percentage": 53.0},
            {"product": "GrokChat", "percentage": 2.0},
            {"product": "GrokImagine", "percentage": 0.0},
        ]
        assert result["prepaid_balance_usd"] == 5.0
        assert result["on_demand_cap_usd"] == 12.0
        assert result["on_demand_used_usd"] == 2.5
        assert result["on_demand_enabled"] is True
        assert result["unified_billing"] is True
        assert result["token_expires_in"].endswith("m")

        url, headers = mock_get.call_args_list[0].args
        assert url.endswith("/billing?format=credits")
        assert headers["X-XAI-Token-Auth"] == "xai-grok-cli"
        assert headers["x-userid"] == "user-123"
        assert headers["x-grok-client-mode"] == "interactive"
        assert "x-grok-client-version" in headers

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_settings_endpoint_enriches_raw_billing_response(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds()
        mock_get.side_effect = [
            (200, {"config": {"creditUsagePercent": 42.5}}),
            (200, {
                "subscription_tier_display": "SuperGrok",
                "on_demand_enabled": True,
            }),
        ]

        result = get_grok_usage()

        assert result["account"] == "user@example.com"
        assert result["plan"] == "SuperGrok"
        assert result["on_demand_enabled"] is True
        assert mock_get.call_args_list[1].args[0].endswith("/settings")

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_user_endpoint_enriches_env_token(self, mock_get, mock_creds):
        mock_creds.return_value = {"access_token": "opaque", "entry": {}, "source": "GROK_ACCESS_TOKEN"}
        mock_get.side_effect = [
            (200, {
                "config": {"creditUsagePercent": 42.5},
                "subscriptionTier": "SuperGrok",
                "onDemandEnabled": False,
            }),
            (200, {
                "email": "server@example.com",
                "hasGrokCodeAccess": True,
                "teamName": "Acme",
                "userBlockedReason": "payment_required",
            }),
        ]

        result = get_grok_usage()

        assert result["account"] == "server@example.com"
        assert result["cli_access"] is True
        assert result["team"] == "Acme"
        assert result["blocked_reason"] == "payment_required"

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_monthly_period_and_legacy_percent_fallback(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds()
        mock_get.return_value = (200, {"config": {
            "monthlyLimit": {"val": 10000},
            "used": {"val": 2750},
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_MONTHLY",
                "end": "2099-09-01T00:00:00Z",
            },
        }, "subscriptionTier": "SuperGrok"})

        result = get_grok_usage()

        assert result["credit_usage"]["percentage"] == 27.5
        assert result["credit_usage"]["period"] == "monthly"

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_new_weekly_period_without_percent_reports_zero(self, mock_get, mock_creds):
        """Grok omits creditUsagePercent immediately after the weekly reset."""
        mock_creds.return_value = self._creds()
        mock_get.return_value = (200, {"config": {
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": "2099-08-16T07:30:57Z",
                "end": "2099-08-23T07:30:57Z",
            },
            "prepaidBalance": {"val": 0},
            "onDemandCap": {"val": 0},
            "onDemandUsed": {"val": 0},
        }, "subscriptionTier": "SuperGrok"})

        result = get_grok_usage()

        assert result["credit_usage"]["percentage"] == 0.0
        assert result["credit_usage"]["period"] == "7d"
        assert result["credit_usage"]["resets_in"] != "N/A"

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_missing_usage_percent_still_reports_account(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds()
        mock_get.return_value = (200, {"config": {}, "subscriptionTier": "SuperGrok"})

        result = get_grok_usage()

        assert result["status"] == "ok"
        assert "credit_usage" not in result

    @patch('cclimits.get_grok_credentials', return_value=None)
    def test_no_credentials(self, mock_creds):
        result = get_grok_usage()

        # Must be the exact shared literal so --oneline shows the key icon
        assert result["error"] == NO_CREDS_ERROR
        assert "grok login" in result["hint"]

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_expired_token_short_circuits(self, mock_get, mock_creds):
        """An expired JWT is reported locally — no pointless HTTP round trip."""
        mock_creds.return_value = self._creds(exp_offset=-60)

        result = get_grok_usage()

        assert result["token_status"] == "expired"
        assert result["error"] == "Token expired"
        mock_get.assert_not_called()

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_unauthorized(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds()
        mock_get.return_value = (401, "unauthorized")

        assert get_grok_usage()["error"] == "Invalid API key"

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_forbidden(self, mock_get, mock_creds):
        mock_creds.return_value = self._creds()
        mock_get.return_value = (403, "forbidden")

        assert get_grok_usage()["error"] == "Forbidden"

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_server_error_is_transient(self, mock_get, mock_creds):
        """Generic failures keep the 'API error (N)' shape so stale fallback applies."""
        mock_creds.return_value = self._creds()
        mock_get.return_value = (503, "upstream down")

        result = get_grok_usage()

        assert result["error"] == "API error (503)"
        assert _is_transient_error(result) is True

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_auth_errors_are_not_transient(self, mock_get, mock_creds):
        """401/403 must suppress stale fallback — re-login is required, not a retry."""
        mock_creds.return_value = self._creds()
        mock_get.return_value = (401, "unauthorized")

        assert _is_transient_error(get_grok_usage()) is False

    @patch('cclimits.get_grok_credentials')
    @patch('cclimits.http_get')
    def test_opaque_token_still_queries(self, mock_get, mock_creds):
        """A non-JWT token (env var) has no exp claim; don't treat that as expired."""
        mock_creds.return_value = {"access_token": "opaque", "entry": {}, "source": "GROK_ACCESS_TOKEN"}
        mock_get.return_value = (200, {
            "config": {"creditUsagePercent": 10},
            "subscriptionTier": "GrokPro",
        })

        result = get_grok_usage()

        assert result["status"] == "ok"
        assert "token_expires_in" not in result
