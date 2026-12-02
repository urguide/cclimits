"""
Tests for pure utility functions (no mocking required).
"""

import pytest
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import cclimits
from datetime import datetime, timedelta, timezone
from cclimits import format_reset_time, get_status_icon


class TestFormatResetTime:
    """Tests for format_reset_time() function."""

    def test_future_hours_and_minutes(self):
        """Test formatting future time with hours and minutes."""
        # Use UTC time to ensure consistency
        future_time = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30)).isoformat().replace("+00:00", "Z")
        result = format_reset_time(future_time)
        # Result should be "2h 30m" (or very close)
        assert "2h" in result or "1h" in result  # May be slightly off due to execution time

    def test_future_minutes_only(self):
        """Test formatting future time with minutes only."""
        future_time = (datetime.now(timezone.utc) + timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
        result = format_reset_time(future_time)
        # Should show minutes
        assert "m" in result

    def test_past_time(self):
        """Test formatting past time returns 'Now'."""
        past_time = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        result = format_reset_time(past_time)
        assert result == "Now"

    def test_none_input(self):
        """Test None input returns 'N/A'."""
        result = format_reset_time(None)
        assert result == "N/A"

    def test_empty_string(self):
        """Test empty string returns 'N/A'."""
        result = format_reset_time("")
        assert result == "N/A"

    def test_invalid_timestamp(self):
        """Test invalid timestamp returns truncated string or N/A."""
        result = format_reset_time("not-a-valid-timestamp")
        # Should return first 19 chars or "N/A"
        assert result == "not-a-valid-timesta" or result == "N/A"

    def test_iso_format_with_timezone(self):
        """Test ISO format with timezone offset."""
        future_time = (datetime.now(timezone.utc) + timedelta(hours=1, minutes=15)).isoformat().replace("+00:00", "Z")
        result = format_reset_time(future_time)
        # Should show time (may be slightly off due to execution)
        assert "m" in result or "h" in result or result == "Now"

    def test_milliseconds_precision(self):
        """Test timestamp with milliseconds."""
        future_time = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        result = format_reset_time(future_time)
        # Should show minutes
        assert "m" in result or result == "Now"


class TestGetStatusIcon:
    """Tests for get_status_icon() function."""

    def test_100_percent_usage(self):
        """Test exactly 100% usage returns cross emoji."""
        result = get_status_icon(100.0)
        assert result == "❌"

    def test_above_100_percent_usage(self):
        """Test above 100% usage returns cross emoji."""
        result = get_status_icon(105.5)
        assert result == "❌"

    def test_90_percent_usage(self):
        """Test 90% usage returns red circle."""
        result = get_status_icon(90.0)
        assert result == "🔴"

    def test_95_percent_usage(self):
        """Test 95% usage returns red circle."""
        result = get_status_icon(95.0)
        assert result == "🔴"

    def test_70_percent_usage(self):
        """Test 70% usage returns warning."""
        result = get_status_icon(70.0)
        assert result == "⚠️"

    def test_85_percent_usage(self):
        """Test 85% usage returns warning."""
        result = get_status_icon(85.0)
        assert result == "⚠️"

    def test_zero_percent_usage(self):
        """Test 0% usage returns checkmark."""
        result = get_status_icon(0.0)
        assert result == "✅"

    def test_low_percent_usage(self):
        """Test low percentage usage returns checkmark."""
        result = get_status_icon(25.5)
        assert result == "✅"

    def test_50_percent_usage(self):
        """Test 50% usage returns checkmark."""
        result = get_status_icon(50.0)
        assert result == "✅"

    def test_69_percent_usage(self):
        """Test 69% usage (just below warning threshold)."""
        result = get_status_icon(69.9)
        assert result == "✅"

    def test_floating_point_precision(self):
        """Test with floating point numbers."""
        result = get_status_icon(89.999)
        assert result == "⚠️"

    def test_negative_usage(self):
        """Test negative percentage (edge case)."""
        result = get_status_icon(-10.0)
        assert result == "✅"


class TestMergeCacheData:
    """Tests for merge_cache_data() cache-preservation logic."""

    def test_no_creds_error_keeps_previous_good_entry(self):
        from cclimits import merge_cache_data
        old = {"zai": {"status": "ok", "token_quota": {"percentage": 1}}}
        new = {"zai": {"error": "No credentials found"}}
        merged = merge_cache_data(old, new)
        assert merged["zai"]["status"] == "ok"

    def test_real_error_overwrites_previous_entry(self):
        from cclimits import merge_cache_data
        old = {"zai": {"status": "ok"}}
        new = {"zai": {"error": "Invalid API key", "hint": "Check key"}}
        merged = merge_cache_data(old, new)
        assert merged["zai"]["error"] == "Invalid API key"

    def test_transient_error_preserves_previous_good_entry(self):
        from cclimits import merge_cache_data
        old = {"zai": {"status": "ok", "token_quota": {"percentage": 1}}}
        new = {"zai": {"error": "API error (500)"}}
        merged = merge_cache_data(old, new)
        assert merged["zai"]["status"] == "ok"
        assert merged["zai"]["token_quota"]["percentage"] == 1

    def test_transient_error_overwrites_previous_error_entry(self):
        from cclimits import merge_cache_data
        old = {"zai": {"error": "API error (503)"}}
        new = {"zai": {"error": "API error (500)"}}
        merged = merge_cache_data(old, new)
        assert merged["zai"]["error"] == "API error (500)"

    def test_fresh_data_overwrites_old(self):
        from cclimits import merge_cache_data
        old = {"claude": {"status": "ok", "five_hour": {"used": "10%"}}}
        new = {"claude": {"status": "ok", "five_hour": {"used": "20%"}}}
        merged = merge_cache_data(old, new)
        assert merged["claude"]["five_hour"]["used"] == "20%"

    def test_partial_run_preserves_other_providers(self):
        from cclimits import merge_cache_data
        old = {"claude": {"status": "ok"}, "codex": {"status": "ok"}}
        new = {"zai": {"status": "ok"}}
        merged = merge_cache_data(old, new)
        assert set(merged) == {"claude", "codex", "zai"}

    def test_no_creds_over_no_creds_keeps_error(self):
        from cclimits import merge_cache_data
        old = {"zai": {"error": "No credentials found"}}
        new = {"zai": {"error": "No credentials found"}}
        merged = merge_cache_data(old, new)
        assert merged["zai"]["error"] == "No credentials found"

    def test_empty_or_invalid_old_cache(self):
        from cclimits import merge_cache_data
        assert merge_cache_data({}, {"zai": {"status": "ok"}}) == {"zai": {"status": "ok"}}
        assert merge_cache_data(None, {"zai": {"status": "ok"}}) == {"zai": {"status": "ok"}}


class TestFormatCacheAge:
    """Tests for format_cache_age()."""

    def test_seconds(self):
        from cclimits import format_cache_age
        assert format_cache_age(42) == "42s"

    def test_minutes(self):
        from cclimits import format_cache_age
        assert format_cache_age(185) == "3m"

    def test_hours(self):
        from cclimits import format_cache_age
        assert format_cache_age(7300) == "2h"


class TestReadCacheReturnsAge:
    """read_cache() returns (data, age_seconds) for fresh caches."""

    def test_fresh_cache_roundtrip(self):
        from cclimits import read_cache, write_cache
        assert write_cache({"zai": {"status": "ok"}})
        cached = read_cache(60)
        assert cached is not None
        data, ages = cached
        assert data["zai"]["status"] == "ok"
        assert isinstance(ages["zai"], int) and 0 <= ages["zai"] < 60

    def test_stale_cache_returns_none(self):
        import json, time
        from cclimits import read_cache, write_cache
        with patch('cclimits.time.time', return_value=time.time() - 120):
            write_cache({"zai": {"status": "ok"}})
        assert read_cache(60) is None


class TestAtomicCacheWrite:
    """write_cache must not leave a partial file or a stray temp file."""

    def test_no_tmp_file_left_behind(self):
        from cclimits import write_cache, get_cache_path
        assert write_cache({"zai": {"status": "ok"}})
        cache_file = get_cache_path()
        assert cache_file.exists()
        assert not cache_file.with_suffix(".json.tmp").exists()

    def test_concurrent_writers_preserve_every_update(self):
        barrier = Barrier(8)

        def write(index):
            barrier.wait(timeout=5)
            return cclimits.write_cache({str(index): {"status": "ok", "value": "x" * 10000}})

        with ThreadPoolExecutor(max_workers=8) as executor:
            assert all(executor.map(write, range(8)))
        data, _ = cclimits.read_cache(60)
        assert set(data) == {str(i) for i in range(8)}
        assert not list(cclimits.CACHE_DIR.glob("*.tmp"))

    def test_lock_failure_leaves_cache_untouched(self):
        assert cclimits.write_cache({"zai": {"status": "ok"}})
        before = cclimits.CACHE_FILE.read_text()
        with patch('cclimits.os.open', side_effect=PermissionError("denied")):
            assert not cclimits.write_cache({"codex": {"status": "ok"}})
        assert cclimits.CACHE_FILE.read_text() == before


class TestIsTransientError:
    """_is_transient_error classifies which failures qualify for stale fallback."""

    def test_no_creds_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "No credentials found"})

    def test_token_expired_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "Token expired"})
        assert not _is_transient_error({"token_status": "expired", "error": "some error"})

    def test_invalid_api_key_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "Invalid API key"})

    def test_forbidden_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "Forbidden"})

    def test_authentication_failed_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "Authentication failed"})

    def test_401_in_error_string_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "API error (HTTP 401)"})

    def test_403_in_error_string_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"error": "API error (HTTP 403)"})

    def test_500_is_transient(self):
        from cclimits import _is_transient_error
        assert _is_transient_error({"error": "API error (500)"})

    def test_connection_error_is_transient(self):
        from cclimits import _is_transient_error
        assert _is_transient_error({"error": "API error (0)"})
        assert _is_transient_error({"error": "HTTP 0"})

    def test_could_not_fetch_is_transient(self):
        from cclimits import _is_transient_error
        assert _is_transient_error({"error": "Could not fetch usage"})

    def test_generic_api_error_is_transient(self):
        from cclimits import _is_transient_error
        assert _is_transient_error({"error": "API error"})

    def test_no_error_key_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error({"status": "ok"})
        assert not _is_transient_error({})

    def test_non_dict_not_transient(self):
        from cclimits import _is_transient_error
        assert not _is_transient_error(None)
        assert not _is_transient_error("error")


class TestApplyStaleFallback:
    """apply_stale_fallback replaces transient errors with stale good entries."""

    def test_transient_error_replaced_with_stale_good_entry(self):
        from cclimits import apply_stale_fallback
        results = {"zai": {"error": "API error (500)"}}
        cached = {"zai": {"status": "ok", "token_quota": {"percentage": 30}}}
        updated = apply_stale_fallback(results, cached, cached_age={"zai": 120})
        assert updated["zai"]["status"] == "ok"
        assert updated["zai"]["stale_fallback"] is True
        assert updated["zai"]["stale_age_seconds"] == 120

    def test_no_creds_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"zai": {"error": "No credentials found"}}
        cached = {"zai": {"status": "ok", "token_quota": {"percentage": 30}}}
        updated = apply_stale_fallback(results, cached, cached_age={"zai": 60})
        assert updated["zai"]["error"] == "No credentials found"
        assert "stale_fallback" not in updated["zai"]

    def test_expired_token_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"codex": {"token_status": "expired"}}
        cached = {"codex": {"status": "ok", "primary_window": {"used": "10%"}}}
        updated = apply_stale_fallback(results, cached, cached_age={"codex": 60})
        assert updated["codex"]["token_status"] == "expired"
        assert "stale_fallback" not in updated["codex"]

    def test_401_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"openrouter": {"error": "Invalid API key"}}
        cached = {"openrouter": {"status": "ok", "balance_usd": 10.0}}
        updated = apply_stale_fallback(results, cached, cached_age={"openrouter": 60})
        assert updated["openrouter"]["error"] == "Invalid API key"
        assert "stale_fallback" not in updated["openrouter"]

    def test_no_cached_entry_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"zai": {"error": "API error (500)"}}
        cached = {"claude": {"status": "ok"}}
        updated = apply_stale_fallback(results, cached, cached_age={"claude": 60})
        assert updated["zai"]["error"] == "API error (500)"

    def test_cached_entry_not_good_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"zai": {"error": "API error (500)"}}
        cached = {"zai": {"error": "Could not fetch usage"}}
        updated = apply_stale_fallback(results, cached, cached_age={"zai": 60})
        assert updated["zai"]["error"] == "API error (500)"

    def test_older_than_cap_not_replaced(self):
        from cclimits import apply_stale_fallback, STALE_CACHE_MAX_AGE
        results = {"zai": {"error": "API error (500)"}}
        cached = {"zai": {"status": "ok", "token_quota": {"percentage": 30}}}
        updated = apply_stale_fallback(results, cached, cached_age={"zai": STALE_CACHE_MAX_AGE})
        assert updated["zai"]["error"] == "API error (500)"

    def test_successful_entry_not_replaced(self):
        from cclimits import apply_stale_fallback
        results = {"zai": {"status": "ok", "token_quota": {"percentage": 50}}}
        cached = {"zai": {"status": "ok", "token_quota": {"percentage": 30}}}
        updated = apply_stale_fallback(results, cached, cached_age={"zai": 60})
        assert updated["zai"]["token_quota"]["percentage"] == 50
        assert "stale_fallback" not in updated["zai"]

    def test_mixed_results_only_transients_replaced(self):
        from cclimits import apply_stale_fallback
        results = {
            "zai": {"error": "API error (500)"},
            "claude": {"error": "No credentials found"},
            "codex": {"status": "ok", "primary_window": {"used": "10%"}},
        }
        cached = {
            "zai": {"status": "ok", "token_quota": {"percentage": 30}},
            "claude": {"status": "ok", "five_hour": {"used": "45%"}},
            "codex": {"status": "ok", "primary_window": {"used": "99%"}},
        }
        updated = apply_stale_fallback(results, cached, cached_age={key: 300 for key in cached})
        assert updated["zai"]["stale_fallback"] is True
        assert updated["zai"]["stale_age_seconds"] == 300
        assert updated["claude"]["error"] == "No credentials found"
        assert updated["codex"]["primary_window"]["used"] == "10%"


class TestReadCacheMaxAge:
    """read_cache(ttl, max_age=...) reads stale cache bounded by max_age."""

    def test_stale_within_max_age_returned(self):
        import json, time
        from cclimits import read_cache, write_cache
        with patch('cclimits.time.time', return_value=time.time() - 120):
            write_cache({"zai": {"status": "ok"}})
        # ttl=60 would normally miss, but max_age=300 allows it
        cached = read_cache(60, max_age=300)
        assert cached is not None
        data, ages = cached
        assert data["zai"]["status"] == "ok"
        assert 100 <= ages["zai"] <= 130

    def test_stale_beyond_max_age_returns_none(self):
        import json, time
        from cclimits import read_cache, write_cache
        with patch('cclimits.time.time', return_value=time.time() - 600):
            write_cache({"zai": {"status": "ok"}})
        assert read_cache(60, max_age=300) is None

    def test_max_age_none_uses_ttl(self):
        import json, time
        from cclimits import read_cache, write_cache
        with patch('cclimits.time.time', return_value=time.time() - 120):
            write_cache({"zai": {"status": "ok"}})
        # max_age=None: ttl=60 is the bound, 120 > 60 -> None
        assert read_cache(60) is None
        assert read_cache(60, max_age=None) is None

    def test_partial_refresh_preserves_other_providers_age(self):
        with patch('cclimits.time.time', return_value=1000):
            cclimits.write_cache({"claude": {"status": "ok"}})
        with patch('cclimits.time.time', return_value=1100):
            cclimits.write_cache({"codex": {"status": "ok"}})
            assert cclimits.read_cache(60) is None
            assert cclimits.read_cache(60, providers=["codex"])[1] == {"codex": 0}
            assert cclimits.read_cache(60, max_age=150)[1] == {"claude": 100, "codex": 0}

    @pytest.mark.parametrize("error", ["HTTP 503", "No credentials found"])
    def test_preserved_values_do_not_receive_new_timestamp(self, error):
        with patch('cclimits.time.time', return_value=1000):
            cclimits.write_cache({"claude": {"status": "ok"}})
        with patch('cclimits.time.time', return_value=1100):
            cclimits.write_cache({"claude": {"error": error}})
            assert cclimits.read_cache(60) is None
            assert cclimits.read_cache(60, max_age=150)[1] == {"claude": 100}

    def test_legacy_cache_is_invalidated_not_rejuvenated(self):
        cclimits.get_cache_path().write_text(json.dumps({
            "timestamp": time.time(), "data": {"claude": {"status": "ok"}},
        }))
        assert cclimits.read_cache(60) is None
        cclimits.write_cache({"codex": {"status": "ok"}})
        assert "claude" not in cclimits.read_cache(60)[0]

    @pytest.mark.parametrize("entry", [None, {}, {"timestamp": "bad", "data": {}},
                                        {"timestamp": float("nan"), "data": {}},
                                        {"timestamp": 1e30, "data": {}},
                                        {"timestamp": 1, "data": []}])
    def test_malformed_entry_is_a_cache_miss(self, entry):
        cclimits.get_cache_path().write_text(json.dumps({"version": 2, "entries": {"claude": entry}}))
        assert cclimits.read_cache(60) is None


class TestParseRetryAfter:
    """Retry-After is the whole basis for the backoff window, both header forms."""

    @pytest.mark.parametrize("value,expected", [
        ("3048", 3048),
        ("0", 0),
        (" 12 ", 12),
        (12, 12),
        ("garbage", None),
        ("", None),
        (None, None),
        (True, None),
    ])
    def test_delta_seconds_and_junk(self, value, expected):
        assert cclimits.parse_retry_after(value) == expected

    def test_http_date_form(self):
        when = datetime.now(timezone.utc) + timedelta(minutes=20)
        header = when.strftime("%a, %d %b %Y %H:%M:%S GMT")

        assert 1100 <= cclimits.parse_retry_after(header) <= 1200

    def test_http_date_already_past_is_not_negative(self):
        header = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")

        assert cclimits.parse_retry_after(header) == 0


class TestRateLimitBackoff:
    """The deadline is state: recorded, honoured, and dropped on success."""

    def test_server_window_is_applied(self):
        assert cclimits.note_backoff("claude", 1234) == 1234
        assert 1200 <= cclimits.backoff_remaining("claude") <= 1234

    def test_window_is_clamped_to_the_bounds(self):
        assert cclimits.note_backoff("claude", 1) == cclimits.MIN_BACKOFF
        assert cclimits.note_backoff("claude", 999_999) == cclimits.MAX_BACKOFF

    def test_missing_header_starts_at_the_default(self):
        assert cclimits.note_backoff("claude") == cclimits.DEFAULT_BACKOFF

    def test_repeated_failure_without_a_header_doubles(self):
        assert cclimits.note_backoff("claude") == cclimits.DEFAULT_BACKOFF
        assert cclimits.note_backoff("claude") == cclimits.DEFAULT_BACKOFF * 2
        assert cclimits.note_backoff("claude") == cclimits.DEFAULT_BACKOFF * 4

    def test_doubling_stops_at_the_cap(self):
        for _ in range(6):
            waited = cclimits.note_backoff("claude")
        assert waited == cclimits.MAX_BACKOFF

    def test_success_clears_it(self):
        cclimits.note_backoff("claude", 600)
        cclimits.clear_backoff("claude")

        assert cclimits.backoff_remaining("claude") == 0

    def test_unknown_and_expired_providers_are_open(self):
        assert cclimits.backoff_remaining("claude") == 0
        cclimits._write_backoff({"claude": {"until": time.time() - 5, "seconds": 300}})

        assert cclimits.backoff_remaining("claude") == 0

    def test_providers_are_gated_independently(self):
        cclimits.note_backoff("claude", 900)

        assert cclimits.backoff_remaining("claude") > 0
        assert cclimits.backoff_remaining("codex") == 0

    def test_file_is_line_oriented_for_the_tmux_wrapper(self):
        """bin/cclimits-tmux parses `provider epoch seconds` with `read` alone."""
        cclimits.note_backoff("claude", 900)

        fields = cclimits.BACKOFF_FILE.read_text().split()

        assert fields[0] == "claude"
        assert int(fields[1]) > time.time()
        assert fields[2] == "900"
        assert cclimits.BACKOFF_FILE.stat().st_mode & 0o077 == 0

    def test_expired_entries_stop_accruing_after_one_window(self):
        now = time.time()
        cclimits._write_backoff({
            "claude": {"until": now - 4000, "seconds": 1800},   # lapsed, history dead
            "codex": {"until": now - 60, "seconds": 1800},      # lapsed, still history
        })

        cclimits.note_backoff("grok", 60)

        gates = cclimits._read_backoff()
        assert "claude" not in gates
        assert "codex" in gates

    def test_lapsed_history_still_seeds_the_next_window(self):
        now = time.time()
        cclimits._write_backoff({"claude": {"until": now - 60, "seconds": 600}})

        assert cclimits.note_backoff("claude") == 1200

    def test_malformed_lines_are_ignored_not_fatal(self):
        cclimits.BACKOFF_FILE.parent.mkdir(parents=True, exist_ok=True)
        cclimits.BACKOFF_FILE.write_text(
            "not-a-line\n"
            "claude soon\n"
            "codex 99999999999999 abc\n"
            "-1 -2\n"
        )

        assert cclimits.backoff_remaining("claude") == 0
        assert cclimits._read_backoff()["codex"]["seconds"] == 0

    def test_opt_out_disables_gating_entirely(self, monkeypatch):
        monkeypatch.setenv("CCLIMITS_NO_BACKOFF", "1")

        assert cclimits.note_backoff("claude", 600) == 0
        assert cclimits.backoff_remaining("claude") == 0
        assert not cclimits.BACKOFF_FILE.exists()

    def test_gated_result_qualifies_for_the_stale_fallback(self):
        """If it didn't read as transient, the status line would lose its numbers."""
        result = cclimits.rate_limited_result(900)

        assert result["retry_in"] == 900
        assert cclimits._is_transient_error(result) is True


class TestBlockedProviderResult:
    """What a provider in its backoff window is allowed to say."""

    def test_nothing_cached_is_just_rate_limited(self):
        result = cclimits.blocked_result("claude", 600)

        assert result["error"] == "Rate limited"
        assert result["retry_in"] == 600

    def test_a_dead_credential_outranks_the_window_covering_it(self):
        cclimits.write_cache({"claude": {
            "error": "Token expired", "token_status": "expired", "hint": "Run 'claude'",
        }})

        result = cclimits.blocked_result("claude", 600)

        assert result["error"] == "Token expired"
        assert result["token_status"] == "expired"

    @pytest.mark.parametrize("error", [
        "Token expired", cclimits.NO_CREDS_ERROR, "Invalid API key", "Authentication failed",
    ])
    def test_stable_configuration_errors_qualify(self, error):
        assert cclimits._stable_credential_error({"error": error}) is True

    @pytest.mark.parametrize("data", [
        {"error": "HTTP 429"}, {"error": "HTTP 503"}, {"error": "API error (400)"},
        {"status": "ok"}, "not a dict", None,
    ])
    def test_outages_and_successes_do_not(self, data):
        assert cclimits._stable_credential_error(data) is False

    def test_a_day_old_credential_error_is_history_not_state(self):
        cclimits._write_backoff({})
        cache_file = cclimits.get_cache_path()
        cache_file.write_text(json.dumps({"version": 2, "entries": {"claude": {
            "timestamp": time.time() - 30 * 3600,
            "data": {"error": "Token expired", "token_status": "expired"},
        }}}))

        assert cclimits.blocked_result("claude", 600)["error"] == "Rate limited"
