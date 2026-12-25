#!/usr/bin/env python3
"""
AI CLI Usage Checker
Fetches remaining quota/usage for Claude Code, Codex, Gemini, Z.AI, OpenRouter,
Kimi, Google Antigravity, Synthetic.new, and Grok (xAI)
"""

from __future__ import annotations
import base64
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple

# Optional: use requests if available, fallback to urllib
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    requests = None
    HAS_REQUESTS = False

# Always import urllib modules for fallback
import urllib.request
import urllib.error
import urllib.parse




GEMINI_TIERS = {
    "3-Flash": ["gemini-3-flash-preview"],
    "Flash": ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"],
    "Pro": ["gemini-2.5-pro", "gemini-3-pro-preview"],
}

ANTIGRAVITY_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
ANTIGRAVITY_CLIENT_SECRET = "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"
# Match the CLI surface: the legacy desktop UA omits Argon's quota models.
ANTIGRAVITY_USER_AGENT = "antigravity/cli/1.4.8"
ANTIGRAVITY_ENDPOINTS = [
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
    "https://autopush-cloudcode-pa.sandbox.googleapis.com",
]
ANTIGRAVITY_TOKEN_PATHS = [
    Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
    Path.home() / ".config" / "antigravity-cli" / "antigravity-oauth-token",
]
ANTIGRAVITY_KEYRING_SERVICE = "gemini"
ANTIGRAVITY_KEYRING_ACCOUNT = "antigravity"

COLORS = {
    'green': '\033[32m',
    'yellow': '\033[33m',
    'red': '\033[31m',
    'bold_red': '\033[1;31m',
    'reset': '\033[0m'
}

# Cache configuration
CACHE_DIR = Path.home() / ".cache" / "cclimits"
CACHE_FILE = CACHE_DIR / "usage.json"
# Rate-limit deadlines, shared with bin/cclimits-tmux — see "Rate-limit Backoff".
BACKOFF_FILE = CACHE_DIR / "backoff"
DEFAULT_CACHE_TTL = 60  # seconds
STALE_CACHE_MAX_AGE = 24 * 60 * 60  # 24h — don't serve stale fallback data older than this

# OAuth token refresh configuration.
#
# These client IDs are *public* OAuth clients shipped in plaintext inside the
# vendor CLIs themselves (Claude Code's bundle, the codex binary); they are
# identifiers, not secrets.  Codex's is only a fallback — the live value is
# read out of the user's own access-token JWT when possible.
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_OAUTH_SCOPE = "openid profile email"

# Claude Code guards its own refresh with proper-lockfile at
# <config-dir>/.oauth_refresh.lock (a directory, stolen once its mtime is 60s
# stale).  Taking the same lock is how cclimits stays mutually exclusive with
# the CLI itself — see claude_refresh_lock().
CLAUDE_REFRESH_LOCK_NAME = ".oauth_refresh.lock"
CLAUDE_REFRESH_LOCK_STALE = 60.0

# Treat a token as expired this many seconds early, so we don't hand the API a
# token that dies mid-flight.
TOKEN_EXPIRY_SKEW = 60
# Longest we'll wait for another process to finish its own refresh before
# giving up and using the token we already have.  The tmux status line calls
# us synchronously, so this has to stay short.
TOKEN_LOCK_TIMEOUT = 3.0


def get_cache_path() -> Path:
    """Get cache file path, creating directory if needed"""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except (OSError, PermissionError):
        pass  # Silently fail if we can't create directory
    return CACHE_FILE

def _read_cache_entries() -> dict:
    """Read versioned entries; legacy global timestamps cannot establish freshness."""
    try:
        with open(get_cache_path(), 'r') as f:
            stored = json.load(f)
        if not isinstance(stored, dict) or stored.get("version") != 2:
            return {}
        entries = stored.get("entries")
        if not isinstance(entries, dict):
            return {}
        return {
            key: entry for key, entry in entries.items()
            if isinstance(entry, dict) and isinstance(entry.get("data"), dict)
            and isinstance(entry.get("timestamp"), (int, float))
            and math.isfinite(entry["timestamp"])
            and 0 <= entry["timestamp"] <= time.time()
        }
    except (ValueError, OSError, TypeError, OverflowError):
        return {}


def read_cache(ttl: int, max_age: int | None = None,
               providers: list[str] | None = None) -> tuple[dict, dict] | None:
    """Return data and per-provider ages; a normal hit requires all selected entries.

    Stale-fallback reads instead return only entries younger than max_age.
    """
    entries = _read_cache_entries()
    selected = providers if providers is not None else list(entries)
    data, ages = {}, {}
    now = time.time()
    bound = max_age if max_age is not None else ttl
    for key in selected:
        entry = entries.get(key)
        age = now - entry["timestamp"] if entry else float("inf")
        if 0 <= age < bound:
            data[key] = entry["data"]
            ages[key] = int(age)
        elif max_age is None:
            return None
    if not data:
        return None
    return data, ages

NO_CREDS_ERROR = "No credentials found"

# Error strings that signal a config/auth problem the user must fix, not a
# transient outage.  These are excluded from stale-cache fallback.
_NON_TRANSIENT_ERRORS = frozenset({
    NO_CREDS_ERROR,
    "Token expired",
    "Invalid API key",
    "Forbidden",
    "Authentication failed",
})


def _is_transient_error(data: object) -> bool:
    """True if *data* is a transient fetch error (network blip, HTTP 5xx,
    generic ``API error`` / ``Could not fetch usage``) suitable for
    stale-cache fallback.  Config issues the user must fix — missing
    credentials, expired tokens, 401/invalid-key, 403/forbidden — are NOT
    transient.
    """
    if not isinstance(data, dict) or "error" not in data:
        return False
    if data.get("token_status") == "expired":
        return False
    err = data.get("error")
    if not isinstance(err, str):
        return False
    if err in _NON_TRANSIENT_ERRORS:
        return False
    if "401" in err or "403" in err:
        return False
    return True


def _is_good_cache_entry(data: object) -> bool:
    """A cached entry is 'good' if it carries a successful status."""
    return (isinstance(data, dict) and data.get("status") in ("ok", "authenticated")
            and "error" not in data and data.get("token_status") != "expired")


def format_cache_age(seconds: int) -> str:
    """Format cache age compactly: 42s, 3m, 2h"""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"

def merge_cache_data(old: dict, new: dict) -> dict:
    """Merge new results over previous cache, keeping earlier good entries
    for providers this run couldn't check or hit a transient error on
    (missing credentials in this environment shouldn't erase data cached
    from an environment that has them; a network blip shouldn't either)."""
    merged = dict(old) if isinstance(old, dict) else {}
    for key, value in new.items():
        prev = merged.get(key)
        if isinstance(value, dict) and isinstance(prev, dict):
            if value.get("error") == NO_CREDS_ERROR and prev.get("error") != NO_CREDS_ERROR:
                continue
            if _is_transient_error(value) and _is_good_cache_entry(prev):
                continue
        merged[key] = value
    return merged

def write_cache(data: dict) -> bool:
    """Merge under a lock, retaining each preserved entry's original timestamp."""
    try:
        cache_file = get_cache_path()
        with credential_lock(cache_file) as acquired:
            if not acquired:
                return False
            entries = _read_cache_entries()
            old_data = {key: entry["data"] for key, entry in entries.items()}
            merged = merge_cache_data(old_data, data)
            now = time.time()
            for key, value in merged.items():
                if key not in old_data or value is not old_data[key]:
                    entries[key] = {"timestamp": now, "data": value}
            write_json_secure(cache_file, {"version": 2, "entries": entries})
        return True
    except (OSError, PermissionError, TypeError):
        return False


def apply_stale_fallback(results: dict, cached_data: dict, cached_age: dict,
                         max_age: int = STALE_CACHE_MAX_AGE) -> dict:
    """Replace transient-error entries with stale-but-good cached entries.

    A substituted entry is annotated with ``stale_age_seconds`` and
    ``stale_fallback = True`` so output renderers can label it.  Entries
    whose cached age meets or exceeds *max_age*, or whose live error is
    non-transient (no creds, expired token, 401/invalid key), are left
    unchanged.
    """
    updated = dict(results)
    for key, data in results.items():
        age = cached_age.get(key, max_age)
        if 0 <= age < max_age and _is_transient_error(data):
            cached_entry = cached_data.get(key)
            if isinstance(cached_entry, dict) and _is_good_cache_entry(cached_entry):
                stale = dict(cached_entry)
                stale["stale_age_seconds"] = age
                stale["stale_fallback"] = True
                updated[key] = stale
    return updated


### Rate-limit Backoff

# The vendor usage endpoints throttle far below what a status line wants.
# Anthropic's is the worst: `/api/oauth/usage` locks a token out after a handful
# of requests and then answers 429 with a `Retry-After` measured in tens of
# minutes, so a client that simply retries on its usual interval never leaves
# the block — it re-enters it one cycle later, forever.  Claude Code backs off
# for the full `Retry-After` (capped at an hour); a poller that ignores the
# header is then the only thing keeping the lockout alive.
#
# The deadline is therefore treated as state rather than as a log line:
# `get_claude_usage()` records what the server asked for, `main()` refuses to
# fetch a provider still inside its window (the stale-cache fallback serves the
# last good reading in the meantime), and bin/cclimits-tmux skips the refresh
# outright once every provider in view is gated.
#
# The file is line-oriented, not JSON, because the tmux wrapper has to read it
# with nothing but `read` and an integer compare:
#
#     claude 1796182520 900     provider, epoch of next allowed probe, seconds
#
# Losing an entry — crash, wiped cache, a concurrent writer — is always safe: it
# costs one extra request, never a wrong number.

DEFAULT_BACKOFF = 300   # a 429 that carries no Retry-After still means "not now"
MIN_BACKOFF = 30        # a server-supplied 0 must not become a tight loop
MAX_BACKOFF = 3600      # Claude Code's own ceiling; re-probing after it re-records


def backoff_enabled() -> bool:
    """False when the user has opted out of rate-limit backoff.

    These endpoints are shared with the vendor CLI itself, and someone polling
    from several machines may prefer live 429s to guaranteed-stale numbers, so
    ``CCLIMITS_NO_BACKOFF=1`` restores the fetch-on-every-run behaviour.
    """
    return os.environ.get("CCLIMITS_NO_BACKOFF", "").strip().lower() not in (
        "1", "true", "yes", "on",
    )


def parse_retry_after(value: object) -> int | None:
    """Seconds from a ``Retry-After`` header, delta-seconds or HTTP-date form.

    Returns None when the header is absent or unparseable, which is what tells
    the caller to fall back to its own doubling schedule.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return int(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))


def _read_backoff() -> dict:
    """provider -> {"until": epoch, "seconds": int}; malformed lines are dropped.

    Expired entries are returned too: the caller decides what is live, and
    discarding them here would throw away the doubling history the next failure
    grows from.
    """
    gates: dict[str, dict] = {}
    try:
        with open(BACKOFF_FILE) as f:
            lines = f.read().splitlines()
    except OSError:
        return gates
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            until = float(parts[1])
        except ValueError:
            continue
        try:
            seconds = int(float(parts[2])) if len(parts) > 2 else 0
        except ValueError:
            seconds = 0
        if until > 0:
            gates[parts[0]] = {"until": until, "seconds": max(0, seconds)}
    return gates


def _write_backoff(gates: dict) -> bool:
    """Locked, atomic rewrite, dropping long-expired entries.

    An entry is kept as doubling history for one further window after it lapses;
    past that the chain it seeded has decayed anyway, so it leaves the file
    instead of accumulating forever.
    """
    now = time.time()
    live = {k: v for k, v in gates.items() if v["until"] + v["seconds"] > now}
    try:
        get_cache_path()
        with credential_lock(BACKOFF_FILE) as acquired:
            if not acquired:
                return False
            fd, name = tempfile.mkstemp(
                prefix=BACKOFF_FILE.name + ".", suffix=".tmp", dir=BACKOFF_FILE.parent
            )
            try:
                with os.fdopen(fd, "w") as f:
                    for key in sorted(live):
                        f.write(f"{key} {int(live[key]['until'])} {int(live[key]['seconds'])}\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(name, 0o600)
                os.replace(name, BACKOFF_FILE)
            finally:
                Path(name).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def note_backoff(key: str, seconds: int | None = None) -> int:
    """Block *key* for *seconds* and return the delay actually applied.

    Without a server-supplied figure — a 429 with no ``Retry-After``, or a proxy
    that strips it — the window doubles from the previous one, so an endpoint
    that keeps refusing is probed less each time rather than harder.
    """
    if not backoff_enabled():
        return 0
    gates = _read_backoff()
    previous = gates.get(key, {}).get("seconds", 0)
    if seconds is None:
        wait = max(DEFAULT_BACKOFF, previous * 2) if previous else DEFAULT_BACKOFF
    else:
        wait = seconds
    wait = min(MAX_BACKOFF, max(MIN_BACKOFF, int(wait)))
    gates[key] = {"until": time.time() + wait, "seconds": wait}
    _write_backoff(gates)
    return wait


def clear_backoff(key: str) -> None:
    """Drop *key*'s deadline after a fetch that worked."""
    gates = _read_backoff()
    if gates.pop(key, None) is not None:
        _write_backoff(gates)


def backoff_remaining(key: str) -> int:
    """Whole seconds until *key* may be queried again; 0 means query it now."""
    if not backoff_enabled():
        return 0
    gate = _read_backoff().get(key)
    if not gate:
        return 0
    return max(0, math.ceil(gate["until"] - time.time()))


def rate_limited_result(remaining: int) -> dict:
    """Stand-in for a provider whose backoff window is still open.

    Deliberately an ordinary transient error: that is what lets the stale-cache
    fallback serve the last good reading, and what tells bin/cclimits-tmux to
    keep the previous line instead of accepting this as a fresh value.
    """
    return {
        "error": "Rate limited",
        "hint": f"Endpoint asked not to be polled for another {format_cache_age(remaining)}",
        "rate_limited": True,
        "retry_in": remaining,
    }


def _stable_credential_error(data: object) -> bool:
    """True for a failure only the user can fix, not a passing outage."""
    if not isinstance(data, dict):
        return False
    if data.get("token_status") == "expired":
        return True
    error = data.get("error")
    return isinstance(error, str) and error in _NON_TRANSIENT_ERRORS


def blocked_result(key: str, remaining: int) -> dict:
    """What to show for a provider that may not be queried right now.

    A credential problem outranks the rate-limit window currently covering it.
    Reported as "Rate limited" it reads as transient, which lets the stale
    fallback print old percentages and the tmux wrapper keep the previous line —
    exactly how a logged-out account stayed on screen as healthy numbers.
    Only a cached reading within STALE_CACHE_MAX_AGE qualifies; older is history
    rather than current state.
    """
    entry = _read_cache_entries().get(key)
    if isinstance(entry, dict) and time.time() - entry["timestamp"] < STALE_CACHE_MAX_AGE:
        data = entry["data"]
        if _stable_credential_error(data):
            return dict(data)
    return rate_limited_result(remaining)


### OpenRouter Functions

def get_openrouter_credentials() -> str | None:
    """Get OpenRouter API key from environment variables"""
    for var in ["OPENROUTER_API_KEY", "OPENROUTER_KEY"]:
        if key := os.environ.get(var):
            return key
    return None


def get_openrouter_usage() -> dict:
    """Fetch OpenRouter account balance/credits"""
    key = get_openrouter_credentials()
    if not key:
        return {
            "error": "No credentials found",
            "hint": "Set OPENROUTER_API_KEY environment variable"
        }

    headers = {"Authorization": f"Bearer {key}"}
    status, data = http_get("https://openrouter.ai/api/v1/credits", headers)

    if status == 200 and isinstance(data, dict) and "data" in data:
        credits_data = data["data"]
        total_credits = float(credits_data.get("total_credits", 0))
        total_usage = float(credits_data.get("total_usage", 0))
        balance = total_credits - total_usage

        result = {
            "status": "ok",
            "balance_usd": balance,
            "total_credits_usd": total_credits,
            "total_usage_usd": total_usage,
            "dashboard_url": "https://openrouter.ai/credits"
        }
        return result
    elif status == 401:
        return {"error": "Invalid API key", "hint": "Check OPENROUTER_API_KEY"}
    elif status == 403:
        return {"error": "Forbidden", "hint": "Account may be suspended"}
    else:
        error_msg = data if isinstance(data, str) else str(data)
        return {"error": f"API error ({status})", "hint": error_msg}


class HttpResponse(NamedTuple):
    """Status code, decoded body, and response headers.

    Headers exist because a 429 is only actionable through ``Retry-After``, and
    throwing them away at this layer is what made every earlier poller re-probe
    a locked endpoint.  Callers that don't care keep using the two-tuple
    `http_get` / `http_post` wrappers.
    """
    status: int
    data: dict | str
    headers: dict


def _response_headers(resp) -> dict:
    """Response headers as a lower-cased plain dict.

    Both clients look headers up case-insensitively and neither is convenient to
    hold onto (`requests` has its own dict type, urllib an email.Message), so the
    hand-off is normalised here once.  Mocked responses without real headers
    simply yield ``{}``.
    """
    try:
        return {str(k).lower(): v for k, v in dict(resp.headers).items()}
    except (AttributeError, TypeError, ValueError):
        return {}


def http_request(url: str, headers: dict, body: dict | None = None) -> HttpResponse:
    """Make an HTTP request and keep the response headers; a body makes it a POST.

    Errors stay values instead of raising: status 0 with the reason in `data`
    means no answer came back at all.
    """
    if HAS_REQUESTS and requests is not None:
        try:
            if body is None:
                resp = requests.get(url, headers=headers, timeout=10)
            else:
                resp = requests.post(url, headers=headers, json=body, timeout=10)
            try:
                return HttpResponse(resp.status_code, resp.json(), _response_headers(resp))
            except Exception:
                return HttpResponse(resp.status_code, resp.text, _response_headers(resp))
        except Exception as e:
            return HttpResponse(0, f"Connection error: {e}", {})

    req = urllib.request.Request(
        url,
        headers=headers,
        data=None if body is None else json.dumps(body).encode('utf-8'),
        method='GET' if body is None else 'POST',
    )
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        data = resp.read().decode('utf-8')
        try:
            return HttpResponse(resp.status, json.loads(data), _response_headers(resp))
        except ValueError:
            return HttpResponse(resp.status, data, _response_headers(resp))
    except urllib.error.HTTPError as e:
        return HttpResponse(e.code, e.reason, _response_headers(e))
    except Exception as e:
        return HttpResponse(0, str(e), {})


def http_get(url: str, headers: dict) -> tuple[int, dict | str]:
    """Make HTTP GET request, return (status_code, response_data)"""
    response = http_request(url, headers)
    return response.status, response.data


def http_post(url: str, headers: dict, body: dict) -> tuple[int, dict | str]:
    """Make HTTP POST request, return (status_code, response_data)"""
    response = http_request(url, headers, body)
    return response.status, response.data


def format_reset_time(iso_time: str | None) -> str:
    """Format ISO timestamp to human-readable relative time"""
    if not iso_time:
        return "N/A"
    try:
        # Parse ISO format
        reset_dt = datetime.fromisoformat(iso_time.replace('Z', '+00:00'))
        now = datetime.now(reset_dt.tzinfo)
        delta = reset_dt - now

        if delta.total_seconds() < 0:
            return "Now"

        days, remainder = divmod(int(delta.total_seconds()), 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60

        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"
    except:
        return iso_time[:19] if iso_time else "N/A"


def token_refresh_enabled() -> bool:
    """False when the user has opted out of writing to CLI credential files.

    Refreshing means writing another program's credential file, so there has
    to be an off switch: ``CCLIMITS_NO_TOKEN_REFRESH=1`` restores the old
    read-only behaviour (an expired token simply reports as expired).
    """
    return os.environ.get("CCLIMITS_NO_TOKEN_REFRESH", "").strip().lower() not in (
        "1", "true", "yes", "on",
    )


@contextlib.contextmanager
def staged_json_write(path: Path, initial: dict | None = None):
    """Prepare a private sibling file before an irreversible token exchange."""
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temp_path = Path(name)
    keep = False
    try:
        with os.fdopen(fd, "w") as f:
            if initial is not None:
                json.dump(initial, f, indent=2)
                f.flush()
                os.fsync(f.fileno())

            def commit(data):
                nonlocal keep
                payload = json.dumps(data, indent=2)
                try:
                    f.seek(0)
                    f.write(payload)
                    f.truncate()
                    f.flush()
                    os.fsync(f.fileno())
                    f.close()
                    os.replace(temp_path, path)
                except OSError as exc:
                    # Preserve recovery data after rotation, even if fsync or
                    # rename failed. A write error may leave incomplete JSON.
                    keep = True
                    raise OSError(f"Could not save {path}; check recovery data at {temp_path}: {exc}") from exc

            yield commit
    finally:
        if not keep:
            temp_path.unlink(missing_ok=True)


def write_json_secure(path: Path, data: dict) -> None:
    """Atomically write JSON using a unique 0600 temporary file."""
    with staged_json_write(path) as commit:
        commit(data)


@contextlib.contextmanager
def credential_lock(path: Path):
    """Serialize read/modify/write against other cclimits processes.

    Yields True when the lock was acquired, False when it wasn't within
    TOKEN_LOCK_TIMEOUT, or when locking is unsupported or fails. Used by
    credential refresh and cache merging; neither may write without a lock.

    This only coordinates cclimits with itself: neither Claude Code nor codex
    takes a file lock on their credential files, so a genuinely simultaneous
    refresh by the vendor CLI is still possible.  Callers re-read the file
    under the lock to keep that window as small as possible.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield False
        return

    try:
        fd = os.open(path.with_name(path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    except (OSError, PermissionError):
        # Never rotate a token unless we can coordinate and persist it safely.
        yield False
        return

    acquired = False
    deadline = time.monotonic() + TOKEN_LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
            break
        except OSError:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)

    try:
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


@contextlib.contextmanager
def claude_refresh_lock(cred_path: Path):
    """Hold Claude Code's *own* OAuth refresh lock while we refresh.

    Anthropic rotates the refresh token on every exchange, so two concurrent
    refreshes leave the loser holding a retired token.  Claude Code guards
    against that with a proper-lockfile directory next to its credentials;
    creating the same directory makes cclimits and the CLI mutually exclusive
    instead of merely racing politely.

    Yields True if we may refresh, False if Claude Code holds the lock right
    now — in which case the caller should stand down, because the CLI is about
    to write a fresh token anyway.
    """
    lock_dir = cred_path.parent / CLAUDE_REFRESH_LOCK_NAME
    owned = False
    proceed = False
    deadline = time.monotonic() + TOKEN_LOCK_TIMEOUT
    while True:
        try:
            os.mkdir(lock_dir, 0o700)
            owned = proceed = True
            break
        except FileExistsError:
            pass
        except OSError:
            break

        try:
            stale = (time.time() - lock_dir.stat().st_mtime) > CLAUDE_REFRESH_LOCK_STALE
        except OSError:
            stale = False  # vanished between mkdir and stat — just retry
        if stale:
            # proper-lockfile considers a lock this old abandoned and steals
            # it; matching that keeps a crashed CLI from blocking us forever.
            try:
                os.rmdir(lock_dir)
            except OSError:
                pass
        if time.monotonic() >= deadline:
            break
        if not stale:
            time.sleep(0.1)

    try:
        yield proceed
    finally:
        if owned:
            try:
                os.rmdir(lock_dir)
            except OSError:
                pass


def jwt_claims(token: str | None) -> dict | None:
    """Decode a JWT payload without verifying it.

    Used only to read non-secret bookkeeping claims (``exp``, ``client_id``,
    account id) out of a token we already hold; the server still validates it.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims if isinstance(claims, dict) else None
    except Exception:
        return None


def _is_expired(expiry_epoch: float | None) -> bool:
    """True if *expiry_epoch* (seconds since epoch) is past, or nearly so."""
    if not expiry_epoch:
        return False
    return time.time() >= (expiry_epoch - TOKEN_EXPIRY_SKEW)


CLAUDE_CRED_PATHS = [
    Path.home() / ".claude" / ".credentials.json",  # Actual location
    Path.home() / ".claude" / "credentials.json",
    Path.home() / ".config" / "claude" / "credentials.json",
]


def get_claude_credentials() -> str | None:
    """Get Claude Code OAuth token from the highest-priority source."""
    return _get_claude_credential_source()[0]


def _get_claude_credential_source() -> tuple[str | None, Path | None]:
    """Return the selected token and its writable file, if it came from one."""

    # Method 1: macOS Keychain
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                creds = json.loads(result.stdout.strip())
                # Handle nested structure: claudeAiOauth.accessToken
                oauth = creds.get("claudeAiOauth", creds)
                if token := oauth.get("accessToken"):
                    return token, None
        except:
            pass

    # Method 2: Linux credentials file (actual location)
    if found := _read_claude_cred_file():
        return found[2]["accessToken"], found[0]

    # Method 3: Environment variable
    return os.environ.get("CLAUDE_ACCESS_TOKEN"), None


def _read_claude_cred_file(path: Path | None = None) -> tuple[Path, dict, dict] | None:
    """Return (path, whole_file, oauth_section) for Claude's credential file.

    The file is either ``{"claudeAiOauth": {...}}`` (what Claude Code writes)
    or a flat object; ``oauth_section`` is the dict holding the token either
    way, so callers can mutate it in place and write ``whole_file`` back.
    """
    for cred_path in ([path] if path is not None else CLAUDE_CRED_PATHS):
        if not cred_path.exists():
            continue
        try:
            creds = json.loads(cred_path.read_text())
        except (json.JSONDecodeError, OSError, PermissionError, ValueError):
            continue
        if not isinstance(creds, dict):
            continue
        oauth = creds.get("claudeAiOauth") if isinstance(creds.get("claudeAiOauth"), dict) else creds
        if oauth.get("accessToken"):
            return cred_path, creds, oauth
    return None


def refresh_claude_token(refresh_token: str) -> dict | None:
    """Exchange a Claude refresh token for a new access token.

    Mirrors what Claude Code itself sends (JSON body, oauth beta header).
    Returns the raw token response, or None on any failure.
    """
    headers = {
        "Content-Type": "application/json",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "cclimits",
    }
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CLAUDE_OAUTH_CLIENT_ID,
    }
    status, data = http_post(CLAUDE_TOKEN_URL, headers, body)
    if status == 200 and isinstance(data, dict) and data.get("access_token"):
        return data
    return None


def ensure_claude_token(force: bool = False) -> str | None:
    """Return a usable Claude access token, refreshing it if it has expired.

    Nothing else refreshes this file while Claude Code isn't running, so an
    overnight gap used to leave every lookup 401ing.  When the stored token is
    past ``expiresAt`` (or *force* is set, after the API rejected it anyway)
    we redeem the refresh token and write the result back to Claude's own
    credential file, so Claude Code picks it up too.

    Falls back to the plain stored token whenever refresh isn't possible:
    opted out, no refresh token, macOS Keychain storage, or a failed exchange.
    """
    token, cred_path = _get_claude_credential_source()
    if not token or cred_path is None or not token_refresh_enabled():
        return token

    found = _read_claude_cred_file(cred_path)
    if not found:
        return token
    cred_path, _, oauth = found

    expires_at = oauth.get("expiresAt")
    expiry_epoch = expires_at / 1000 if isinstance(expires_at, (int, float)) else None
    if not force and not _is_expired(expiry_epoch):
        return token

    with credential_lock(cred_path) as acquired:
        if not acquired:
            return token

        with claude_refresh_lock(cred_path) as clear:
            if not clear:
                # Claude Code is mid-refresh; whatever it writes wins.
                found = _read_claude_cred_file(cred_path)
                return found[2].get("accessToken") if found else token

            # Re-read holding both locks: another cclimits process — or Claude
            # Code, which we just waited out — may have refreshed already.
            found = _read_claude_cred_file(cred_path)
            if not found:
                return token
            cred_path, creds, oauth = found
            current = oauth.get("accessToken")

            expires_at = oauth.get("expiresAt")
            expiry_epoch = expires_at / 1000 if isinstance(expires_at, (int, float)) else None
            if force:
                # Someone already replaced the token we were rejected on.
                if current and current != token:
                    return current
            elif not _is_expired(expiry_epoch):
                return current or token

            refresh_token = oauth.get("refreshToken")
            if not refresh_token:
                return current or token

            new_tokens = None
            try:
                with staged_json_write(cred_path, creds) as commit:
                    new_tokens = refresh_claude_token(refresh_token)
                    if not new_tokens:
                        return current or token

                    oauth["accessToken"] = new_tokens["access_token"]
                    expires_in = new_tokens.get("expires_in")
                    if isinstance(expires_in, (int, float)):
                        oauth["expiresAt"] = int((time.time() + expires_in) * 1000)
                    if new_tokens.get("refresh_token"):
                        oauth["refreshToken"] = new_tokens["refresh_token"]
                        rt_expires_in = new_tokens.get("refresh_token_expires_in")
                        if isinstance(rt_expires_in, (int, float)):
                            oauth["refreshTokenExpiresAt"] = int((time.time() + rt_expires_in) * 1000)
                    commit(creds)
            except (OSError, PermissionError, TypeError) as e:
                print(f"Warning: Could not refresh/save Claude token: {e}", file=sys.stderr)

            return new_tokens["access_token"] if new_tokens else current or token


def claude_token_expired() -> bool:
    """True when the Claude credential we are about to use is past its own expiry.

    A dead token is the one failure only the user can fix, and this endpoint
    announces it as a plain 429 — Cloudflare-served, no `anthropic-ratelimit-*`
    headers — so nothing in the response distinguishes "logged out" from "you
    polled too hard".  Reading the expiry ourselves is what lets the status line
    say `expired` instead of holding nine-hour-old percentages on screen.

    Sources that carry no expiry (macOS Keychain entries, `CLAUDE_ACCESS_TOKEN`)
    answer False: unknown is not expired.  Tokens that came from elsewhere are
    never judged by a file they didn't come from.
    """
    token, cred_path = _get_claude_credential_source()
    if not token or cred_path is None:
        return False
    found = _read_claude_cred_file(cred_path)
    if not found:
        return False
    expires_at = found[2].get("expiresAt")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return False
    return _is_expired(expires_at / 1000)


def _claude_usage_request(token: str) -> HttpResponse:
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json",
    }
    return http_request("https://api.anthropic.com/api/oauth/usage", headers)


def _claude_expired(status: int | None = None) -> dict:
    """No usage to report because the credential itself is dead."""
    result = {"error": "Token expired", "token_status": "expired",
              "hint": "Run 'claude' to re-authenticate"}
    if status not in (None, 401):
        # Keep what the endpoint actually said: 429-on-a-dead-token is the case
        # that hid behind an outage for nine hours, and it should stay visible.
        result["http_status"] = status
    return result


def get_claude_usage() -> dict:
    """Fetch Claude Code usage from Anthropic API"""
    token = ensure_claude_token()
    if not token:
        return {"error": "No credentials found", "hint": "Run 'claude' and authenticate first"}

    response = _claude_usage_request(token)
    status, data = response.status, response.data

    if status == 401:
        # Rejected despite looking unexpired — revoked, clock skew, or a copy
        # that went stale between read and use.  Force one refresh and retry.
        retry_token = ensure_claude_token(force=True)
        if retry_token and retry_token != token:
            response = _claude_usage_request(retry_token)
            status, data = response.status, response.data

    if status == 200 and isinstance(data, dict):
        clear_backoff("claude")
        result: dict = {"status": "ok"}

        if "five_hour" in data and data["five_hour"]:
            result["five_hour"] = {
                "used": f"{data['five_hour'].get('utilization', 0):.1f}%",
                "remaining": f"{100 - data['five_hour'].get('utilization', 0):.1f}%",
                "resets_in": format_reset_time(data['five_hour'].get('resets_at')),
            }

        if "seven_day" in data and data["seven_day"]:
            result["seven_day"] = {
                "used": f"{data['seven_day'].get('utilization', 0):.1f}%",
                "remaining": f"{100 - data['seven_day'].get('utilization', 0):.1f}%",
                "resets_in": format_reset_time(data['seven_day'].get('resets_at')),
            }

        if "seven_day_opus" in data and data["seven_day_opus"]:
            result["opus"] = {
                "used": f"{data['seven_day_opus'].get('utilization', 0):.1f}%",
            }

        return result
    elif status == 429:
        # This endpoint locks a token out for tens of minutes and says exactly
        # how long, so its clock wins.  Recording the deadline is what lets
        # `main()` stop asking instead of re-entering the block next poll.
        wait = note_backoff("claude", parse_retry_after(response.headers.get("retry-after")))
        if claude_token_expired():
            return _claude_expired(status)
        return {
            "error": "HTTP 429",
            "details": str(data)[:200],
            "rate_limited": True,
            "retry_in": wait,
        }
    elif status == 401 or claude_token_expired():
        # Any rejection with an expired credential in hand is a login problem,
        # whether or not the endpoint had the courtesy to say 401.  Marking it
        # `token_status: expired` also keeps it out of the stale fallback and out
        # of the tmux last-good merge, so a logged-out account stops rendering as
        # healthy numbers it hasn't had for hours.
        return _claude_expired(status)
    else:
        return {"error": f"HTTP {status}", "details": str(data)[:200]}


CODEX_AUTH_PATHS = [
    Path.home() / ".codex" / "auth.json",
    Path.home() / ".config" / "codex" / "auth.json",
]


def get_openai_credentials() -> dict:
    """Get OpenAI API key and OAuth token from environment or config"""
    result = {}

    # Environment variable
    if key := os.environ.get("OPENAI_API_KEY"):
        result["api_key"] = key

    # Codex auth file (actual location: ~/.codex/auth.json)
    for auth_path in CODEX_AUTH_PATHS:
        if auth_path.exists():
            try:
                auth = json.loads(auth_path.read_text())
                # Get API key if stored
                if "api_key" not in result and (key := auth.get("OPENAI_API_KEY")):
                    result["api_key"] = key
                # Get OAuth tokens and account ID
                if tokens := auth.get("tokens"):
                    if token := tokens.get("access_token"):
                        result["access_token"] = token
                    if account_id := tokens.get("account_id"):
                        result["account_id"] = account_id
            except:
                pass

    return result


def _read_codex_auth_file(path: Path | None = None) -> tuple[Path, dict, dict] | None:
    """Return (path, whole_file, tokens_section) for Codex's auth.json.

    Picks the last path that actually holds an OAuth access token, matching
    get_openai_credentials()'s last-one-wins read order.
    """
    found = None
    for auth_path in ([path] if path is not None else CODEX_AUTH_PATHS):
        if not auth_path.exists():
            continue
        try:
            auth = json.loads(auth_path.read_text())
        except (json.JSONDecodeError, OSError, PermissionError, ValueError):
            continue
        if not isinstance(auth, dict):
            continue
        tokens = auth.get("tokens")
        if isinstance(tokens, dict) and tokens.get("access_token"):
            found = (auth_path, auth, tokens)
    return found


def refresh_codex_token(refresh_token: str, client_id: str = CODEX_OAUTH_CLIENT_ID) -> dict | None:
    """Exchange a Codex refresh token for a new access token.

    Mirrors what the codex CLI sends.  Returns the raw token response, or None
    on any failure.
    """
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "cclimits",
    }
    body = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": CODEX_OAUTH_SCOPE,
    }
    status, data = http_post(CODEX_TOKEN_URL, headers, body)
    if status == 200 and isinstance(data, dict) and data.get("access_token"):
        return data
    return None


def ensure_codex_credentials(force: bool = False) -> dict:
    """Like get_openai_credentials(), but refreshes an expired OAuth token.

    Same problem and same fix as Claude, with two Codex-specific wrinkles:

    * auth.json records no expiry, so the deadline comes from the access
      token's own ``exp`` JWT claim (Codex tokens last ~10 days, so this
      fires far less often than Claude's 8h one).
    * OpenAI **rotates** the refresh token on every exchange, so writing the
      response back is mandatory — refreshing without persisting would strand
      the codex CLI on a refresh token the server has already retired.
    """
    creds = get_openai_credentials()
    if not creds.get("access_token") or not token_refresh_enabled():
        return creds

    found = _read_codex_auth_file()
    if not found:
        return creds
    auth_path, _, tokens = found

    claims = jwt_claims(tokens.get("access_token"))
    expiry_epoch = claims.get("exp") if isinstance(claims, dict) else None
    if not isinstance(expiry_epoch, (int, float)):
        expiry_epoch = None
    # Without a parseable expiry, only a rejected request justifies a refresh.
    if not force and not _is_expired(expiry_epoch):
        return creds

    with credential_lock(auth_path) as acquired:
        if not acquired:
            return creds

        found = _read_codex_auth_file(auth_path)
        if not found:
            return creds
        auth_path, auth, tokens = found
        current = tokens.get("access_token")

        claims = jwt_claims(current)
        expiry_epoch = claims.get("exp") if isinstance(claims, dict) else None
        if not isinstance(expiry_epoch, (int, float)):
            expiry_epoch = None
        if force:
            if current and current != creds.get("access_token"):
                return _codex_creds_from_tokens(creds, tokens)
        elif not _is_expired(expiry_epoch):
            return _codex_creds_from_tokens(creds, tokens)

        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            return _codex_creds_from_tokens(creds, tokens)

        # Prefer the client_id the user's own token was issued to.
        client_id = CODEX_OAUTH_CLIENT_ID
        if isinstance(claims, dict) and isinstance(claims.get("client_id"), str):
            client_id = claims["client_id"]

        try:
            with staged_json_write(auth_path, auth) as commit:
                new_tokens = refresh_codex_token(refresh_token, client_id)
                if not new_tokens:
                    return _codex_creds_from_tokens(creds, tokens)

                tokens["access_token"] = new_tokens["access_token"]
                if new_tokens.get("id_token"):
                    tokens["id_token"] = new_tokens["id_token"]
                    id_claims = jwt_claims(new_tokens["id_token"]) or {}
                    auth_claims = id_claims.get("https://api.openai.com/auth")
                    if isinstance(auth_claims, dict) and auth_claims.get("chatgpt_account_id"):
                        tokens["account_id"] = auth_claims["chatgpt_account_id"]
                if new_tokens.get("refresh_token"):
                    tokens["refresh_token"] = new_tokens["refresh_token"]
                auth["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                commit(auth)
        except (OSError, PermissionError, TypeError) as e:
            print(f"Warning: Could not refresh/save Codex token: {e}", file=sys.stderr)

        return _codex_creds_from_tokens(creds, tokens)


def _codex_creds_from_tokens(creds: dict, tokens: dict) -> dict:
    """Overlay the on-disk token pair onto a get_openai_credentials() dict."""
    updated = dict(creds)
    if tokens.get("access_token"):
        updated["access_token"] = tokens["access_token"]
    if tokens.get("account_id"):
        updated["account_id"] = tokens["account_id"]
    return updated


def _codex_usage_request(creds: dict) -> tuple[int, dict | str]:
    headers = {
        "Authorization": f"Bearer {creds['access_token']}",
        "chatgpt-account-id": creds["account_id"],
        "User-Agent": "codex-cli",
        "Content-Type": "application/json",
    }
    return http_get("https://chatgpt.com/backend-api/wham/usage", headers)


def get_codex_usage() -> dict:
    """Fetch Codex usage via ChatGPT backend API"""
    creds = ensure_codex_credentials()

    if not creds.get("access_token") and not creds.get("api_key"):
        return {"error": "No credentials found", "hint": "Run 'codex login' or set OPENAI_API_KEY"}

    result = {}

    # Try the ChatGPT backend usage API (requires OAuth token + account ID)
    if creds.get("access_token") and creds.get("account_id"):
        status, data = _codex_usage_request(creds)

        if status == 401:
            retry = ensure_codex_credentials(force=True)
            if retry.get("access_token") and retry.get("account_id") \
                    and retry["access_token"] != creds["access_token"]:
                creds = retry
                status, data = _codex_usage_request(creds)

        if status == 200 and isinstance(data, dict):
            result["status"] = "ok"
            result["auth"] = "OAuth (ChatGPT)"

            # Plan type
            if plan := data.get("plan_type"):
                result["plan"] = plan

            # Rate-limit windows. OpenAI does NOT guarantee primary=5h /
            # secondary=7d by slot position — free/reset accounts return a
            # single window, sometimes the weekly one in the primary slot
            # (quotio#356). Classify each window by its own duration instead:
            # <=24h -> session (5h) bucket, anything longer -> weekly (7d).
            if rate_limit := data.get("rate_limit", {}):
                for raw in (rate_limit.get("primary_window"),
                            rate_limit.get("secondary_window")):
                    if not raw:
                        continue
                    win_secs = raw.get("limit_window_seconds", 0)
                    used = raw.get("used_percent", 0)
                    reset_secs = raw.get("reset_after_seconds", 0)
                    resets_in = None
                    if win_secs and win_secs <= 86400:
                        key = "primary_window"
                        window_label = f"{win_secs // 3600}h"
                        if reset_secs > 0:
                            hours, remainder = divmod(reset_secs, 3600)
                            minutes = remainder // 60
                            resets_in = f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
                    else:
                        key = "secondary_window"
                        window_label = f"{win_secs // 86400}d" if win_secs else "7d"
                        if reset_secs > 0:
                            days, remainder = divmod(reset_secs, 86400)
                            hours = remainder // 3600
                            resets_in = f"{days}d {hours}h" if days > 0 else f"{hours}h"
                    entry = {
                        "used": f"{used}%",
                        "remaining": f"{100 - used}%",
                        "window": window_label,
                    }
                    if resets_in:
                        entry["resets_in"] = resets_in
                    result[key] = entry

                # Limit status
                if rate_limit.get("limit_reached"):
                    result["limit_reached"] = True

            # Code review quota (separate)
            if review_limit := data.get("code_review_rate_limit", {}):
                if review_primary := review_limit.get("primary_window"):
                    result["code_review"] = {
                        "used": f"{review_primary.get('used_percent', 0)}%",
                    }

            return result

        elif status == 401:
            result["token_status"] = "expired"
            result["hint_refresh"] = "Run 'codex login' to re-authenticate"
        else:
            return {"error": f"API error ({status})", "details": str(data)[:200]}

    # Fallback: Try basic API key validation
    if creds.get("api_key"):
        headers = {
            "Authorization": f"Bearer {creds['api_key']}",
            "Content-Type": "application/json",
        }
        status, data = http_get("https://api.openai.com/v1/models", headers)
        if status == 200:
            result["auth"] = result.get("auth", "API Key")
            result["api_key_valid"] = True
            result["note"] = "API key valid but no subscription quota API"
            result["hint"] = "Check usage at https://platform.openai.com/usage"
            return result
        if not result:
            return {"error": f"API error ({status})", "details": str(data)[:200]}

    if result:
        return result

    return {
        "error": "Authentication failed",
        "hint": "Run 'codex login' to re-authenticate"
    }


def _extract_oauth_from_file(path: Path) -> tuple[str, str] | None:
    """Extract CLIENT_ID and CLIENT_SECRET from oauth2.js file"""
    try:
        content = path.read_text()
        import re
        id_match = re.search(r'CLIENT_ID\s*=\s*["\']([^"\']+)["\']', content)
        secret_match = re.search(r'CLIENT_SECRET\s*=\s*["\']([^"\']+)["\']', content)
        if id_match and secret_match:
            return id_match.group(1), secret_match.group(1)
    except:
        pass
    return None


def get_gemini_oauth_creds() -> tuple[str, str] | None:
    """
    Get Gemini OAuth client credentials.
    These are public credentials for installed apps from the Gemini CLI.
    Source: @google/gemini-cli-core npm package
    """
    # Try environment variables first
    client_id = os.environ.get("GEMINI_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("GEMINI_OAUTH_CLIENT_SECRET")
    if client_id and client_secret:
        return client_id, client_secret

    import glob

    # Method 1: Find via `which gemini` and resolve to installation
    try:
        proc = subprocess.run(
            ["which", "gemini"],
            capture_output=True, text=True, timeout=5
        )
        if proc.returncode == 0 and proc.stdout.strip():
            gemini_bin = Path(proc.stdout.strip())
            # Resolve symlinks to get actual installation path
            resolved = gemini_bin.resolve()
            # Navigate up to find node_modules, then down to oauth2.js
            # Typical structure: .../node_modules/@google/gemini-cli/bin/cli.js
            #                 or .../node_modules/.bin/gemini -> ../gemini-cli/...
            current = resolved.parent
            for _ in range(10):  # Walk up max 10 levels
                # Check if we're in a node_modules structure
                oauth_path = current / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"
                if oauth_path.exists():
                    if result := _extract_oauth_from_file(oauth_path):
                        return result
                # Also check if gemini-cli has it nested
                oauth_path2 = current / "node_modules" / "@google" / "gemini-cli" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"
                if oauth_path2.exists():
                    if result := _extract_oauth_from_file(oauth_path2):
                        return result
                # Move up one directory
                parent = current.parent
                if parent == current:
                    break
                current = parent
    except:
        pass

    # Method 2: Use npm root -g to find global node_modules
    try:
        proc = subprocess.run(
            ["npm", "root", "-g"],
            capture_output=True, text=True, timeout=10
        )
        if proc.returncode == 0 and proc.stdout.strip():
            npm_global = Path(proc.stdout.strip())
            for oauth_path in [
                npm_global / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js",
                npm_global / "@google" / "gemini-cli" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js",
            ]:
                if oauth_path.exists():
                    if result := _extract_oauth_from_file(oauth_path):
                        return result
    except:
        pass

    # Method 3: Fallback to common paths with globs
    fallback_patterns = [
        # npx cache
        str(Path.home() / ".npm" / "_npx" / "*" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
        str(Path.home() / ".npm" / "_npx" / "*" / "node_modules" / "@google" / "gemini-cli" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
        # nvm
        str(Path.home() / ".nvm" / "versions" / "node" / "*" / "lib" / "node_modules" / "@google" / "gemini-cli" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
        str(Path.home() / ".nvm" / "versions" / "node" / "*" / "lib" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
        # Global installs
        "/usr/local/lib/node_modules/@google/gemini-cli/node_modules/@google/gemini-cli-core/dist/src/code_assist/oauth2.js",
        "/usr/local/lib/node_modules/@google/gemini-cli-core/dist/src/code_assist/oauth2.js",
        # Homebrew (macOS)
        "/opt/homebrew/lib/node_modules/@google/gemini-cli/node_modules/@google/gemini-cli-core/dist/src/code_assist/oauth2.js",
        # Yarn global
        str(Path.home() / ".config" / "yarn" / "global" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
        # pnpm global
        str(Path.home() / ".local" / "share" / "pnpm" / "global" / "*" / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js"),
    ]

    for pattern in fallback_patterns:
        for path in glob.glob(pattern):
            if result := _extract_oauth_from_file(Path(path)):
                return result

    return None


def refresh_gemini_token(refresh_token: str) -> dict | None:
    """Refresh Gemini OAuth token using refresh_token"""
    creds = get_gemini_oauth_creds()
    if not creds:
        return None

    client_id, client_secret = creds
    body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    try:
        if requests is not None:
            resp = requests.post(
                "https://oauth2.googleapis.com/token",
                data=body,
                timeout=10
            )
            if resp.status_code == 200:
                return resp.json()
        else:
            data = urllib.parse.urlencode(body).encode('utf-8')
            req = urllib.request.Request(
                "https://oauth2.googleapis.com/token",
                data=data,
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode('utf-8'))
    except Exception:
        pass
    return None


def get_gemini_credentials() -> dict | None:
    """Get Gemini API key or OAuth token, auto-refreshing if expired"""
    result = {}
    oauth_path = None

    # API key from environment
    if key := os.environ.get("GEMINI_API_KEY"):
        result["api_key"] = key
    if key := os.environ.get("GOOGLE_API_KEY"):
        result["api_key"] = key

    # OAuth credentials from Gemini CLI (actual location: ~/.gemini/oauth_creds.json)
    oauth_paths = [
        Path.home() / ".gemini" / "oauth_creds.json",
        Path.home() / ".config" / "gemini" / "oauth_creds.json",
    ]
    for path in oauth_paths:
        if path.exists():
            oauth_path = path
            try:
                oauth = json.loads(path.read_text())
                if token := oauth.get("access_token"):
                    result["access_token"] = token
                if expiry := oauth.get("expiry_date"):
                    result["expiry_date"] = expiry
                if refresh := oauth.get("refresh_token"):
                    result["refresh_token"] = refresh
                result["oauth_path"] = path
            except:
                pass
            break

    # Auto-refresh if token is expired and we have a refresh_token
    if result.get("refresh_token") and result.get("expiry_date"):
        try:
            expiry_ts = int(result["expiry_date"]) / 1000  # Convert ms to seconds
            expiry_dt = datetime.fromtimestamp(expiry_ts)
            now = datetime.now()

            if now >= expiry_dt:
                # Token expired, try to refresh
                new_tokens = refresh_gemini_token(result["refresh_token"])
                if new_tokens and "access_token" in new_tokens:
                    result["access_token"] = new_tokens["access_token"]
                    result["token_refreshed"] = True

                    # Calculate new expiry (expires_in is in seconds)
                    expires_in = new_tokens.get("expires_in", 3600)
                    new_expiry_ms = int((now.timestamp() + expires_in) * 1000)
                    result["expiry_date"] = new_expiry_ms

                    # Save updated credentials to file
                    if oauth_path:
                        try:
                            # Read existing file to preserve all fields
                            oauth_data = json.loads(oauth_path.read_text())
                            oauth_data["access_token"] = new_tokens["access_token"]
                            oauth_data["expiry_date"] = new_expiry_ms

                            write_json_secure(oauth_path, oauth_data)
                        except Exception as e:
                            # Log warning but continue - in-memory token still works
                            print(f"Warning: Could not save refreshed OAuth token: {e}", file=sys.stderr)
                            pass
        except:
            pass

    # Check for gcloud auth
    try:
        proc = subprocess.run(
            ["gcloud", "config", "get-value", "project"],
            capture_output=True, text=True, timeout=5
        )
        if proc.returncode == 0 and proc.stdout.strip():
            result["gcp_project"] = proc.stdout.strip()
    except:
        pass

    return result if result else None


def get_gemini_usage() -> dict:
    """Fetch Gemini usage via Cloud Code Assist API"""
    creds = get_gemini_credentials()
    if not creds:
        return {
            "error": "No credentials found",
            "hint": "Set GEMINI_API_KEY or run 'gemini' to authenticate"
        }

    result = {}

    # Check if token was auto-refreshed
    if creds.get("token_refreshed"):
        result["token_refreshed"] = True

    # If we have OAuth token from Gemini CLI, use the Cloud Code Assist API
    if "access_token" in creds:
        token = creds["access_token"]
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        # Check token expiry (field is "expiry_date" in ms)
        if expiry := creds.get("expiry_date"):
            try:
                expiry_ts = int(expiry) / 1000  # Convert ms to seconds
                expiry_dt = datetime.fromtimestamp(expiry_ts)
                now = datetime.now()
                if expiry_dt > now:
                    delta = expiry_dt - now
                    total_secs = int(delta.total_seconds())
                    hours, remainder = divmod(total_secs, 3600)
                    minutes = remainder // 60
                    if hours > 0:
                        result["token_expires_in"] = f"{hours}h {minutes}m"
                    else:
                        result["token_expires_in"] = f"{minutes}m"
                else:
                    result["token_status"] = "expired"
                    result["hint_refresh"] = "Run 'gemini' to refresh token"
                    return result
            except:
                pass

        # Step 1: Get project ID via loadCodeAssist API
        load_body = {
            "metadata": {
                "ideType": "IDE_UNSPECIFIED",
                "platform": "PLATFORM_UNSPECIFIED",
                "pluginType": "GEMINI"
            }
        }
        status, data = http_post(
            "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
            headers,
            load_body
        )

        if status == 200 and isinstance(data, dict):
            result["auth"] = "OAuth (Google Account)"
            result["status"] = "authenticated"

            # Extract tier info
            if tier := data.get("currentTier", {}):
                result["tier"] = tier.get("name", tier.get("id", "unknown"))

            # Get project ID for quota lookup
            project_id = data.get("cloudaicompanionProject")
            if not project_id:
                result["error"] = "Could not fetch usage"
                result["note"] = "Quota project was not returned"

            if project_id:
                # Step 2: Get quota via retrieveUserQuota API
                quota_status, quota_data = http_post(
                    "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota",
                    headers,
                    {"project": project_id}
                )

                if quota_status == 401:
                    result["token_status"] = "expired"
                    result["hint_refresh"] = "Run 'gemini' to refresh token"
                elif quota_status != 200:
                    result["error"] = f"API error ({quota_status})"
                else:
                    result["error"] = "Could not fetch usage"

                if quota_status == 200 and isinstance(quota_data, dict):
                    buckets = quota_data.get("buckets", [])
                    if isinstance(buckets, list) and buckets:
                        result["models"] = {}
                        for bucket in buckets:
                            model_id = bucket.get("modelId", "unknown")
                            remaining = bucket.get("remainingFraction", 0)
                            reset_time = bucket.get("resetTime")

                            # Convert to percentage used
                            used_pct = round((1 - remaining) * 100, 1)
                            remaining_pct = round(remaining * 100, 1)

                            result["models"][model_id] = {
                                "used": f"{used_pct}%",
                                "remaining": f"{remaining_pct}%",
                            }
                            if reset_time:
                                result["models"][model_id]["resets_in"] = format_reset_time(reset_time)
                        result.pop("error", None)
                        result["status"] = "ok"

        elif status == 401:
            result["token_status"] = "expired"
            result["hint_refresh"] = "Run 'gemini' to refresh token"
        else:
            result["error"] = f"API error ({status})"
            # Fallback: verify token with userinfo API
            status, data = http_get("https://www.googleapis.com/oauth2/v1/userinfo", headers)
            if status == 200 and isinstance(data, dict):
                result["auth"] = "OAuth (Google Account)"
                result["account"] = data.get("email", "authenticated")
                result["status"] = "authenticated"
                result["note"] = "Quota API failed, token may have limited scopes"
            elif status == 401:
                result["token_status"] = "expired"
                result["hint_refresh"] = "Run 'gemini' to refresh token"

    # Fallback info for API key users
    if "api_key" in creds and "auth" not in result:
        result["auth"] = "API Key"
        result["hint"] = "API key doesn't support quota API. Check https://aistudio.google.com"

    if result:
        if "status" not in result:
            result["status"] = "authenticated" if result.get("auth") else "unknown"
        return result

    return {
        "error": "Could not fetch usage",
        "hint": "Check https://aistudio.google.com for quota status"
    }


def get_zai_credentials() -> str | None:
    """Get Z.AI API key from environment"""
    # Check various env var names
    for var in ["ZAI_API_KEY", "ZAI_KEY", "ZHIPU_API_KEY", "ZHIPUAI_API_KEY"]:
        if key := os.environ.get(var):
            return key
    return None


# Z.AI peak window (docs.z.ai/devpack/faq): 14:00-18:00 UTC+8 = 06:00-10:00 UTC.
# GLM-5.2 / GLM-5-Turbo consume 3x quota during peak, 2x off-peak
# (promo: 1x off-peak through 2026-09-30). Not exposed by any API endpoint.
ZAI_PEAK_START_UTC = 6
ZAI_PEAK_END_UTC = 10
ZAI_OFFPEAK_PROMO_END = (2026, 9, 30)


def zai_quota_rate(now: datetime | None = None) -> dict:
    """Compute Z.AI peak/off-peak status and quota multiplier client-side."""
    now = now or datetime.now(timezone.utc)
    is_peak = ZAI_PEAK_START_UTC <= now.hour < ZAI_PEAK_END_UTC

    if is_peak:
        multiplier = "3x"
        boundary = now.replace(hour=ZAI_PEAK_END_UTC, minute=0, second=0, microsecond=0)
    else:
        promo = (now.year, now.month, now.day) <= ZAI_OFFPEAK_PROMO_END
        multiplier = "1x (promo)" if promo else "2x"
        boundary = now.replace(hour=ZAI_PEAK_START_UTC, minute=0, second=0, microsecond=0)
        if now.hour >= ZAI_PEAK_START_UTC:
            boundary += __import__("datetime").timedelta(days=1)

    hours, remainder = divmod(int((boundary - now).total_seconds()), 3600)
    return {
        "peak": is_peak,
        "multiplier": multiplier,
        "changes_in": f"{hours}h {remainder // 60}m",
    }


def get_zai_usage() -> dict:
    """Fetch Z.AI usage from their monitor API"""
    api_key = get_zai_credentials()

    if not api_key:
        return {
            "error": "No credentials found",
            "hint": "Set ZAI_API_KEY environment variable",
            "dashboard": "https://z.ai/billing"
        }

    result = {}
    headers = {
        "Authorization": api_key,  # Without Bearer for api.z.ai endpoints
        "Content-Type": "application/json",
    }

    # Get quota limits (the key endpoint!)
    status, data = http_get("https://api.z.ai/api/monitor/usage/quota/limit", headers)
    if status == 200 and isinstance(data, dict) and data.get("success"):
        result["status"] = "ok"
        if plan := data.get("data", {}).get("level"):
            result["plan"] = plan
        limits = data.get("data", {}).get("limits", [])

        for limit in limits:
            limit_type = limit.get("type")
            if limit_type == "TOKENS_LIMIT":
                # The API often returns only percentage + nextResetTime here;
                # raw token counts appear only when the API provides them
                result["token_quota"] = {
                    "percentage": limit.get("percentage", 0),
                }
                for src, dst in (("usage", "limit"), ("currentValue", "used"), ("remaining", "remaining")):
                    if src in limit:
                        result["token_quota"][dst] = limit[src]

                # Parse reset time
                if reset_ts := limit.get("nextResetTime"):
                    try:
                        reset_dt = datetime.fromtimestamp(reset_ts / 1000)
                        now = datetime.now()
                        delta = reset_dt - now
                        if delta.total_seconds() > 0:
                            hours, remainder = divmod(int(delta.total_seconds()), 3600)
                            minutes = remainder // 60
                            result["token_quota"]["resets_in"] = f"{hours}h {minutes}m"
                    except:
                        pass

            elif limit_type == "TIME_LIMIT":
                # Monthly quota for MCP tools (Web Search / Web Reader / Zread),
                # separate from the 5h GLM token pool
                total = limit.get("usage", 0)
                used = limit.get("currentValue", 0)
                remaining = limit.get("remaining", 0)

                result["mcp_quota"] = {
                    "limit": total,
                    "used": used,
                    "remaining": remaining,
                }

                if tools := limit.get("usageDetails"):
                    result["mcp_quota"]["tools"] = {
                        t["modelCode"]: t["usage"] for t in tools
                        if t.get("modelCode") is not None
                    }

                if reset_ts := limit.get("nextResetTime"):
                    try:
                        delta = datetime.fromtimestamp(reset_ts / 1000) - datetime.now()
                        if delta.total_seconds() > 0:
                            days, remainder = divmod(int(delta.total_seconds()), 86400)
                            hours = remainder // 3600
                            result["mcp_quota"]["resets_in"] = f"{days}d {hours}h"
                    except:
                        pass

    # Get historical usage (last 7 days) for additional context
    now = datetime.now()
    start_date = (now - __import__("datetime").timedelta(days=7)).strftime("%Y-%m-%d+00:00:00")
    end_date = now.strftime("%Y-%m-%d+23:59:59")

    usage_url = f"https://api.z.ai/api/monitor/usage/model-usage?startTime={start_date}&endTime={end_date}"
    status, data = http_get(usage_url, headers)
    if status == 200 and isinstance(data, dict) and data.get("success"):
        usage_data = data.get("data", {})
        total = usage_data.get("totalUsage", {})

        if total:
            if "status" not in result:
                result["status"] = "ok"
            result["weekly_usage"] = {
                "calls": total.get("totalModelCallCount", 0),
                "tokens": total.get("totalTokensUsage", 0),
            }

    # Fallback: get user info if main APIs failed
    if "status" not in result:
        auth_headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        status, data = http_get("https://chat.z.ai/api/v1/auths/", auth_headers)
        if status == 200:
            result["status"] = "authenticated"
        else:
            result["error"] = "Could not fetch usage"

    if result.get("status") == "ok":
        result["quota_rate"] = zai_quota_rate()

    # Add hints
    result["hint"] = "Dashboard: https://z.ai/manage-apikey/billing"

    return result


def get_kimi_credentials() -> str | None:
    """Get Kimi (Moonshot AI) API key from environment variables"""
    for var in ["MOONSHOT_API_KEY", "KIMI_API_KEY", "KIMI_KEY"]:
        if key := os.environ.get(var):
            return key
    return None


def get_kimi_usage() -> dict:
    """Fetch Kimi account balance"""
    key = get_kimi_credentials()
    if not key:
        return {
            "error": "No credentials found",
            "hint": "Set MOONSHOT_API_KEY environment variable"
        }

    headers = {"Authorization": f"Bearer {key}"}
    status, data = http_get("https://api.moonshot.ai/v1/users/me/balance", headers)

    if status == 200 and isinstance(data, dict):
        # Response format:
        # {
        #   "code": 0,
        #   "data": {
        #     "available_balance": 49.58894,
        #     "voucher_balance": 46.58893,
        #     "cash_balance": 3.00001
        #   },
        #   "status": true
        # }
        if data.get("status") is True and "data" in data:
            balance_data = data["data"]
            available = float(balance_data.get("available_balance", 0))
            cash = float(balance_data.get("cash_balance", 0))
            voucher = float(balance_data.get("voucher_balance", 0))

            return {
                "status": "ok",
                "balance": available,
                "cash_balance": cash,
                "voucher_balance": voucher,
                "currency": "USD",  # Documentation says USD
                "dashboard_url": "https://platform.moonshot.ai/console"
            }
        else:
            return {"error": "API returned error status", "details": str(data)}
    elif status == 401:
        return {"error": "Invalid API key", "hint": "Check MOONSHOT_API_KEY"}
    else:
        return {"error": f"API error ({status})", "details": str(data)}


def _parse_antigravity_token_payload(raw: str) -> dict | None:
    """Parse Antigravity CLI token JSON from on-disk file or OS keyring.

    Shape: {"token": {"access_token", "refresh_token", "expiry"}, "auth_method": "..."}
    where expiry is an RFC3339 timestamp written by the Go CLI.
    """
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        tok = data.get("token")
        if not isinstance(tok, dict):
            tok = data
        if tok.get("refresh_token") or tok.get("access_token"):
            return {
                "access_token": tok.get("access_token"),
                "refresh_token": tok.get("refresh_token"),
                "expiry": tok.get("expiry"),
            }
    except Exception:
        return None
    return None


def _read_antigravity_token_file() -> dict | None:
    """Read tokens from the Antigravity CLI's on-disk credentials file."""
    for path in ANTIGRAVITY_TOKEN_PATHS:
        if not path.exists():
            continue
        try:
            if parsed := _parse_antigravity_token_payload(path.read_text()):
                return parsed
        except Exception:
            continue
    return None


def _read_antigravity_keyring() -> dict | None:
    """Read tokens from the OS keyring where `agy` stores them via go-keyring."""
    try:
        if sys.platform == "darwin":
            res = subprocess.run(
                [
                    "security", "find-generic-password",
                    "-s", ANTIGRAVITY_KEYRING_SERVICE,
                    "-a", ANTIGRAVITY_KEYRING_ACCOUNT,
                    "-w",
                ],
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                # macOS go-keyring wraps newer entries; older ones are plain JSON.
                raw = res.stdout.strip()
                if raw.startswith("go-keyring-base64:"):
                    raw = base64.b64decode(raw.removeprefix("go-keyring-base64:"), validate=True).decode()
                return _parse_antigravity_token_payload(raw)
        elif sys.platform.startswith("linux"):
            res = subprocess.run(
                [
                    "secret-tool", "lookup",
                    "service", ANTIGRAVITY_KEYRING_SERVICE,
                    "username", ANTIGRAVITY_KEYRING_ACCOUNT,
                ],
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                return _parse_antigravity_token_payload(res.stdout.strip())
    except Exception:
        pass
    return None


def refresh_antigravity_token(refresh_token: str) -> dict | None:
    """Refresh Antigravity OAuth token using its public installed-app client."""
    body = {
        "client_id": ANTIGRAVITY_CLIENT_ID,
        "client_secret": ANTIGRAVITY_CLIENT_SECRET,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    try:
        data = urllib.parse.urlencode(body).encode('utf-8')
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=data,
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode('utf-8'))
    except Exception:
        pass
    return None


def get_antigravity_credentials() -> dict | None:
    """Get Antigravity OAuth tokens from the CLI's on-disk file, OS keyring, or env vars."""
    result = {}

    if file_creds := _read_antigravity_token_file():
        if file_creds.get("refresh_token"):
            result["refresh_token"] = file_creds["refresh_token"]
        if file_creds.get("access_token"):
            result["access_token"] = file_creds["access_token"]
        if file_creds.get("expiry"):
            result["expiry"] = file_creds["expiry"]
        if result:
            result["source"] = "file"

    if not result:
        if keyring_creds := _read_antigravity_keyring():
            if keyring_creds.get("refresh_token"):
                result["refresh_token"] = keyring_creds["refresh_token"]
            if keyring_creds.get("access_token"):
                result["access_token"] = keyring_creds["access_token"]
            if keyring_creds.get("expiry"):
                result["expiry"] = keyring_creds["expiry"]
            if result:
                result["source"] = "keyring"

    if not result:
        if refresh := os.environ.get("ANTIGRAVITY_REFRESH_TOKEN"):
            result["refresh_token"] = refresh
        if access := os.environ.get("ANTIGRAVITY_ACCESS_TOKEN"):
            result["access_token"] = access
        if result:
            result["source"] = "env"

    if result.get("refresh_token") and not result.get("access_token"):
        refreshed = refresh_antigravity_token(result["refresh_token"])
        if refreshed and refreshed.get("access_token"):
            result["access_token"] = refreshed["access_token"]
            result["token_refreshed"] = True

    return result or None


def _antigravity_headers(access_token: str, user_agent: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }


def _extract_antigravity_project(data: dict) -> str | None:
    project = data.get("cloudaicompanionProject")
    if isinstance(project, str):
        return project
    if isinstance(project, dict):
        if project_id := project.get("id"):
            return project_id
    return None


def _normalize_antigravity_models(data: dict) -> list[dict]:
    raw_models = data.get("models", {})
    models = []

    if isinstance(raw_models, dict):
        iterable = raw_models.items()
    elif isinstance(raw_models, list):
        iterable = ((model.get("name") or model.get("id"), model) for model in raw_models if isinstance(model, dict))
    else:
        iterable = []

    for name, model_data in iterable:
        if not name or not isinstance(model_data, dict):
            continue
        quota = model_data.get("quotaInfo", {})
        if not isinstance(quota, dict):
            quota = {}
        remaining_fraction = quota.get("remainingFraction")
        try:
            remaining_pct = int(round(float(remaining_fraction if remaining_fraction is not None else 0) * 100))
        except (TypeError, ValueError):
            remaining_pct = 0
        models.append({
            "name": name,
            "remaining_pct": max(0, min(100, remaining_pct)),
            "reset_time": quota.get("resetTime") or "",
        })

    return sorted(models, key=lambda item: (item["remaining_pct"], item["name"]))


def _used_pct_from_fraction(fraction) -> int:
    """Convert a quota remainingFraction (0..1) to a clamped used percentage."""
    try:
        used = round((1.0 - float(fraction)) * 100)
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, used))


def _normalize_antigravity_groups(data: dict) -> list[dict]:
    """Parse ``retrieveUserQuotaSummary`` into per-group 5h / weekly windows.

    The Cloud Code Assist quota comes in two shapes.  ``retrieveUserQuota``
    (per-model) reports only the short rolling window; the weekly limit that
    the Antigravity UI shows lives only in ``retrieveUserQuotaSummary``, which
    groups models ("Gemini Models", "Claude and GPT models") and gives each
    group a ``5h`` and a ``weekly`` bucket.  Both windows carry a
    ``remainingFraction``; the 5h one also carries a ``resetTime``, the weekly
    one usually does not.
    """
    groups = []
    for g in data.get("groups", []):
        if not isinstance(g, dict):
            continue
        name = g.get("displayName") or ""
        windows = {}
        for b in g.get("buckets", []):
            if not isinstance(b, dict):
                continue
            window = (b.get("window") or "").strip().lower()
            if window not in ("5h", "weekly"):
                continue
            windows[window] = {
                "used_pct": _used_pct_from_fraction(b.get("remainingFraction")),
                "reset_time": b.get("resetTime") or "",
            }
        if not windows:
            continue
        used_values = [w["used_pct"] for w in windows.values()]
        groups.append({
            "name": name,
            "five_hour": windows.get("5h", {}),
            "weekly": windows.get("weekly", {}),
            "max_used_pct": max(used_values),
        })
    return groups


def _earliest_antigravity_reset(models: list[dict]) -> str | None:
    """Earliest parseable reset_time ISO string across models (next bucket to refill)."""
    parsed = []
    for m in models:
        ts = m.get("reset_time")
        if not ts:
            continue
        try:
            parsed.append((datetime.fromisoformat(ts.replace('Z', '+00:00')), ts))
        except ValueError:
            continue
    return min(parsed, key=lambda p: p[0])[1] if parsed else None


def get_antigravity_usage() -> dict:
    """Fetch Antigravity per-model quota via Cloud Code Assist."""
    creds = get_antigravity_credentials()
    if not creds or not creds.get("access_token"):
        return {
            "error": "No credentials found",
            "hint": "Run 'antigravity auth login' or set ANTIGRAVITY_REFRESH_TOKEN"
        }

    access_token = creds["access_token"]
    refreshed_once = bool(creds.get("token_refreshed"))
    last_error = None

    for base_url in ANTIGRAVITY_ENDPOINTS:
        load_url = f"{base_url}/v1internal:loadCodeAssist"
        fetch_url = f"{base_url}/v1internal:fetchAvailableModels"

        load_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
        status, data = http_post(load_url, load_headers, {"metadata": {"ideType": "ANTIGRAVITY"}})
        if status == 401 and creds.get("refresh_token") and not refreshed_once:
            refreshed = refresh_antigravity_token(creds["refresh_token"])
            if refreshed and refreshed.get("access_token"):
                access_token = refreshed["access_token"]
                refreshed_once = True
                load_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
                status, data = http_post(load_url, load_headers, {"metadata": {"ideType": "ANTIGRAVITY"}})
        if status == 401:
            return {"error": "Authentication failed", "hint": "Run 'antigravity auth login' to refresh credentials"}
        if status < 200 or status >= 300 or not isinstance(data, dict):
            last_error = f"{base_url} loadCodeAssist returned {status}: {data}"
            continue

        project_id = _extract_antigravity_project(data)
        if not project_id:
            last_error = f"{base_url} did not return cloudaicompanionProject"
            continue

        tier = data.get("currentTier") or data.get("paidTier") or {}
        if isinstance(tier, dict):
            subscription_tier = tier.get("id") or "free"
        elif isinstance(tier, str):
            subscription_tier = tier
        else:
            subscription_tier = "free"

        fetch_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
        quota_status, quota_data = http_post(fetch_url, fetch_headers, {"project": project_id})
        if quota_status == 401 and creds.get("refresh_token") and not refreshed_once:
            refreshed = refresh_antigravity_token(creds["refresh_token"])
            if refreshed and refreshed.get("access_token"):
                access_token = refreshed["access_token"]
                refreshed_once = True
                fetch_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
                quota_status, quota_data = http_post(fetch_url, fetch_headers, {"project": project_id})
        if quota_status == 401:
            return {"error": "Authentication failed", "hint": "Run 'antigravity auth login' to refresh credentials"}
        if quota_status < 200 or quota_status >= 300 or not isinstance(quota_data, dict):
            last_error = f"{base_url} fetchAvailableModels returned {quota_status}: {quota_data}"
            continue

        models = _normalize_antigravity_models(quota_data)
        remaining_values = [model["remaining_pct"] for model in models]
        summary = {
            "model_count": len(models),
            "min_remaining_pct": min(remaining_values) if remaining_values else 0,
            "avg_remaining_pct": int(round(sum(remaining_values) / len(remaining_values))) if remaining_values else 0,
        }
        if earliest := _earliest_antigravity_reset(models):
            summary["next_reset_in"] = format_reset_time(earliest)
        result = {
            "status": "ok",
            "project_id": project_id,
            "subscription_tier": subscription_tier,
            "models": models,
            "summary": summary,
            "dashboard_url": "https://antigravity.google",
        }
        # Per-model retrieveUserQuota carries only the rolling 5h bucket.  The
        # weekly limit that the Antigravity UI shows lives only in
        # retrieveUserQuotaSummary, which reports one 5h and one weekly bucket
        # per model *group*.  Best-effort: if it is unavailable the per-model
        # view above still stands, so a failure here must not fail the lookup.
        summary_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
        gs, gdata = http_post(f"{base_url}/v1internal:retrieveUserQuotaSummary", summary_headers, {"project": project_id})
        if gs == 401 and creds.get("refresh_token") and not refreshed_once:
            refreshed = refresh_antigravity_token(creds["refresh_token"])
            if refreshed and refreshed.get("access_token"):
                access_token = refreshed["access_token"]
                refreshed_once = True
                summary_headers = _antigravity_headers(access_token, ANTIGRAVITY_USER_AGENT)
                gs, gdata = http_post(f"{base_url}/v1internal:retrieveUserQuotaSummary", summary_headers, {"project": project_id})
        if gs == 200 and isinstance(gdata, dict):
            groups = _normalize_antigravity_groups(gdata)
            if groups:
                result["groups"] = groups
                # Track the group that is closest to exhausted: that window,
                # not a healthy sibling, is what actually gates the user.
                binding = max(groups, key=lambda g: g["max_used_pct"])
                result["windows"] = {
                    "group": binding["name"],
                    "five_hour": binding["five_hour"],
                    "weekly": binding["weekly"],
                }
        if creds.get("source"):
            result["source"] = creds["source"]
        if refreshed_once:
            result["token_refreshed"] = True
        return result

    return {"error": "API error", "details": last_error or "No Antigravity endpoint returned quota data"}


### Synthetic.new Functions

def get_synthetic_credentials() -> str | None:
    """Get Synthetic.new API key from environment variables"""
    for var in ["SYNTHETIC_API_KEY", "SYNTHETIC_KEY"]:
        if key := os.environ.get(var):
            return key
    return None


def _format_resets_in(iso_ts: str) -> str | None:
    """Format an ISO-8601 'Z' timestamp as 'Xd Yh' / 'Xh Ym' delta from now (UTC)."""
    if not iso_ts:
        return None
    try:
        s = iso_ts.rstrip("Z")
        # strip subsecond precision so Python 3.9's fromisoformat is happy
        if "." in s:
            s = s.split(".")[0]
        target = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        delta_secs = int((target - datetime.now(timezone.utc)).total_seconds())
        if delta_secs <= 0:
            return None
        if delta_secs >= 86400:
            days, remainder = divmod(delta_secs, 86400)
            hours = remainder // 3600
            return f"{days}d {hours}h"
        hours, remainder = divmod(delta_secs, 3600)
        minutes = remainder // 60
        return f"{hours}h {minutes}m"
    except Exception:
        return None


def get_synthetic_usage() -> dict:
    """Fetch Synthetic.new subscription / rolling-5h / weekly-credit quotas."""
    api_key = get_synthetic_credentials()
    if not api_key:
        return {
            "error": "No credentials found",
            "hint": "Set SYNTHETIC_API_KEY environment variable",
            "dashboard": "https://synthetic.new"
        }

    headers = {"Authorization": f"Bearer {api_key}"}
    status, data = http_get("https://api.synthetic.new/v2/quotas", headers)

    if status != 200 or not isinstance(data, dict):
        return {
            "error": f"API error (HTTP {status})",
            "details": data if isinstance(data, str) else json.dumps(data)[:200],
            "dashboard": "https://synthetic.new"
        }

    result: dict = {"status": "ok"}

    # Daily subscription bucket
    sub = data.get("subscription") or {}
    if isinstance(sub, dict) and sub.get("limit") is not None:
        limit = int(sub.get("limit") or 0)
        used = int(sub.get("requests") or 0)
        remaining = max(0, limit - used)
        pct = int(round((used / limit) * 100)) if limit > 0 else 0
        result["daily_subscription"] = {
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "percentage": pct,
        }
        if resets := _format_resets_in(sub.get("renewsAt", "")):
            result["daily_subscription"]["resets_in"] = resets

    # Rolling 5h bucket
    r5h = data.get("rollingFiveHourLimit") or {}
    if isinstance(r5h, dict) and r5h.get("max") is not None:
        limit = int(r5h.get("max") or 0)
        remaining = int(r5h.get("remaining") or 0)
        used = max(0, limit - remaining)
        pct = int(round((used / limit) * 100)) if limit > 0 else 0
        result["rolling_5h"] = {
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "percentage": pct,
            "limited": bool(r5h.get("limited", False)),
        }
        if resets := _format_resets_in(r5h.get("nextTickAt", "")):
            result["rolling_5h"]["next_tick_in"] = resets

    # Weekly credit bucket
    wk = data.get("weeklyTokenLimit") or {}
    if isinstance(wk, dict) and wk.get("percentRemaining") is not None:
        pct_remaining = int(wk.get("percentRemaining") or 0)
        result["weekly_credits"] = {
            "percent_remaining": pct_remaining,
            "percent_used": max(0, 100 - pct_remaining),
            "max_credits": str(wk.get("maxCredits", "")),
            "remaining_credits": str(wk.get("remainingCredits", "")),
            "next_regen_credits": str(wk.get("nextRegenCredits", "")),
        }
        if regen := _format_resets_in(wk.get("nextRegenAt", "")):
            result["weekly_credits"]["next_regen_in"] = regen

    result["hint"] = "Dashboard: https://synthetic.new"
    return result


### Grok (xAI) Functions

GROK_AUTH_PATHS = [
    Path.home() / ".grok" / "auth.json",
]

GROK_USER_URL = "https://cli-chat-proxy.grok.com/v1/user?include=subscription"
GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
GROK_SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"
GROK_MODELS_CACHE_PATHS = [
    Path.home() / ".grok" / "models_cache.json",
]


def _read_grok_auth_file() -> dict | None:
    """Return the active entry from Grok CLI's ``~/.grok/auth.json``.

    The file is keyed by ``"<oidc_issuer>::<client_id>"`` and each value holds
    ``key`` (the access-token JWT), ``refresh_token`` and ``expires_at``.  When
    several scopes are present we pick the one whose token expires last, which
    is the entry the CLI itself would be using.
    """
    for auth_path in GROK_AUTH_PATHS:
        if not auth_path.exists():
            continue
        try:
            data = json.loads(auth_path.read_text())
        except (json.JSONDecodeError, OSError, PermissionError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entries = [v for v in data.values() if isinstance(v, dict) and v.get("key")]
        if not entries:
            continue
        return max(entries, key=lambda e: str(e.get("expires_at") or ""))
    return None


def get_grok_credentials() -> dict | None:
    """Get Grok CLI OAuth credentials from ~/.grok/auth.json or the environment."""
    entry = _read_grok_auth_file()
    if entry:
        return {"access_token": entry["key"], "entry": entry, "source": "grok-cli"}

    for var in ["GROK_ACCESS_TOKEN"]:
        if token := os.environ.get(var):
            return {"access_token": token, "entry": {}, "source": var}
    return None


def _get_grok_client_version() -> str:
    """Read the installed Grok CLI version without spawning the binary."""
    if version := os.environ.get("GROK_CLIENT_VERSION"):
        return version
    for cache_path in GROK_MODELS_CACHE_PATHS:
        try:
            data = json.loads(cache_path.read_text())
            if isinstance(data, dict) and data.get("grok_version"):
                return str(data["grok_version"])
        except (json.JSONDecodeError, OSError, PermissionError, ValueError):
            continue
    # Current stable at implementation time. Users with a nonstandard install
    # can override this without exposing any credential material.
    return "0.2.117"


def get_grok_usage() -> dict:
    """Fetch Grok Build credit usage and subscription metadata."""
    creds = get_grok_credentials()
    if not creds:
        return {
            "error": NO_CREDS_ERROR,
            "hint": "Run `grok login`, or set GROK_ACCESS_TOKEN",
            "dashboard": "https://grok.com",
        }

    token = creds["access_token"]
    claims = jwt_claims(token) or {}
    expires_at = claims.get("exp")

    if _is_expired(expires_at):
        return {
            "token_status": "expired",
            "error": "Token expired",
            "hint": "Run `grok` to refresh, or `grok login` to re-authenticate",
            "dashboard": "https://grok.com",
        }

    entry = creds.get("entry") or {}
    user_id = entry.get("user_id") or claims.get("sub") or claims.get("principal_id")
    headers = {
        "Authorization": f"Bearer {token}",
        "X-XAI-Token-Auth": "xai-grok-cli",
        "x-grok-client-version": _get_grok_client_version(),
        "x-grok-client-mode": "interactive",
    }
    if user_id:
        headers["x-userid"] = str(user_id)

    status, data = http_get(GROK_BILLING_URL, headers)

    if status == 401:
        return {
            "error": "Invalid API key",
            "hint": "Run `grok login` to re-authenticate",
            "dashboard": "https://grok.com",
        }
    if status == 403:
        return {"error": "Forbidden", "hint": "Account may be blocked or lack Grok CLI access"}
    if status != 200 or not isinstance(data, dict):
        return {
            "error": f"API error ({status})",
            "details": data if isinstance(data, str) else json.dumps(data)[:200],
        }

    config = data.get("config") or {}
    if not isinstance(config, dict):
        return {"error": "Invalid API response", "details": "billing config is not an object"}

    result: dict = {"status": "ok", "source": creds["source"]}
    pct = config.get("creditUsagePercent")
    if pct is None:
        monthly_limit = (config.get("monthlyLimit") or {}).get("val")
        used = (config.get("used") or {}).get("val")
        if monthly_limit:
            pct = round(float(used or 0) / float(monthly_limit) * 100, 2)
    if pct is not None:
        result["credit_usage"] = {"percentage": float(pct)}

    period = config.get("currentPeriod") or {}
    if isinstance(period, dict):
        period_type = str(period.get("type") or "")
        if "WEEKLY" in period_type:
            result.setdefault("credit_usage", {})["period"] = "7d"
        elif "MONTHLY" in period_type:
            result.setdefault("credit_usage", {})["period"] = "monthly"
        if period.get("start"):
            result.setdefault("credit_usage", {})["period_start"] = period["start"]
        if period.get("end"):
            result.setdefault("credit_usage", {})["period_end"] = period["end"]
            result.setdefault("credit_usage", {})["resets_in"] = format_reset_time(period["end"])

    # At the start of a fresh billing period Grok omits creditUsagePercent
    # instead of returning 0. Keep the provider visible when the period itself
    # is valid; a completely empty or unrecognized config remains unset.
    if pct is None and result.get("credit_usage", {}).get("period"):
        result["credit_usage"]["percentage"] = 0.0

    products = []
    for product in config.get("productUsage") or []:
        if isinstance(product, dict) and product.get("product"):
            products.append({
                "product": str(product["product"]),
                "percentage": float(product.get("usagePercent") or 0),
            })
    if products:
        result["product_usage"] = products

    for source_key, result_key in (
        ("prepaidBalance", "prepaid_balance_usd"),
        ("onDemandCap", "on_demand_cap_usd"),
        ("onDemandUsed", "on_demand_used_usd"),
    ):
        value = config.get(source_key)
        if isinstance(value, dict) and value.get("val") is not None:
            result[result_key] = float(value.get("val") or 0) / 100
    if config.get("isUnifiedBillingUser") is not None:
        result["unified_billing"] = bool(config["isUnifiedBillingUser"])
    if data.get("onDemandEnabled") is not None:
        result["on_demand_enabled"] = bool(data["onDemandEnabled"])
    if config.get("topUpMethod"):
        result["top_up_method"] = config["topUpMethod"]

    if tier := data.get("subscriptionTier"):
        result["plan"] = tier
    if email := entry.get("email"):
        result["account"] = email

    # The official extension enriches raw billing with /settings fields.
    if "plan" not in result or "on_demand_enabled" not in result:
        settings_status, settings = http_get(GROK_SETTINGS_URL, headers)
        if settings_status == 200 and isinstance(settings, dict):
            tier = settings.get("subscription_tier_display") or settings.get("subscription_tier")
            if tier:
                result.setdefault("plan", tier)
            if settings.get("on_demand_enabled") is not None:
                result.setdefault("on_demand_enabled", bool(settings["on_demand_enabled"]))

    # Environment-provided tokens do not carry the credential-file email.
    if "account" not in result:
        user_status, user_data = http_get(GROK_USER_URL, headers)
        if user_status == 200 and isinstance(user_data, dict):
            if email := user_data.get("email"):
                result.setdefault("account", email)
            if (has_access := user_data.get("hasGrokCodeAccess")) is not None:
                result["cli_access"] = bool(has_access)
            if team := user_data.get("teamName"):
                result["team"] = team
            if blocked := user_data.get("userBlockedReason"):
                result["blocked_reason"] = blocked

    if expires_at:
        remaining = int(expires_at - time.time())
        if remaining > 0:
            hours, minutes = divmod(remaining // 60, 60)
            result["token_expires_in"] = f"{hours}h {minutes}m" if hours else f"{minutes}m"

    result["dashboard"] = "https://grok.com"
    return result


def print_section(name: str, data: dict):
    """Pretty print a section"""
    print(f"\n{'='*50}")
    print(f"  {name}")
    print('='*50)

    # Show auth info first if available
    if "auth" in data:
        print(f"  🔑 Auth: {data['auth']}")
    if "account" in data:
        print(f"  👤 Account: {data['account']}")
    if "api_key_valid" in data:
        print(f"  🔑 API Key: valid")

    # Show status
    if data.get("status") == "ok":
        print("  ✅ Connected")
    elif data.get("status") == "authenticated":
        print("  ✅ Authenticated")

    # Stale-cache fallback notice
    if "stale_fallback" in data:
        age = data.get("stale_age_seconds", 0)
        print(f"  💤 Stale fallback (last good: {format_cache_age(age)} ago)")

    # Claude-specific usage data
    if "five_hour" in data:
        fh = data["five_hour"]
        print(f"\n  5-Hour Window:")
        print(f"    Used:      {fh['used']}")
        if "remaining" in fh:
            print(f"    Remaining: {fh['remaining']}")
        if "resets_in" in fh:
            print(f"    Resets in: {fh['resets_in']}")

    if "seven_day" in data:
        sd = data["seven_day"]
        print(f"\n  7-Day Window:")
        print(f"    Used:      {sd['used']}")
        if "remaining" in sd:
            print(f"    Remaining: {sd['remaining']}")
        if "resets_in" in sd:
            print(f"    Resets in: {sd['resets_in']}")

    if "opus" in data:
        print(f"\n  Opus (7-day): {data['opus']['used']} used")

    # Codex-specific (ChatGPT subscription quotas)
    if "plan" in data:
        print(f"  📊 Plan: {data['plan']}")

    if "primary_window" in data:
        pw = data["primary_window"]
        window = pw.get("window", "5h")
        print(f"\n  {window} Window:")
        print(f"    Used:      {pw['used']}")
        if "remaining" in pw:
            print(f"    Remaining: {pw['remaining']}")
        if "resets_in" in pw:
            print(f"    Resets in: {pw['resets_in']}")

    if "secondary_window" in data:
        sw = data["secondary_window"]
        window = sw.get("window", "7d")
        print(f"\n  {window} Window:")
        print(f"    Used:      {sw['used']}")
        if "remaining" in sw:
            print(f"    Remaining: {sw['remaining']}")
        if "resets_in" in sw:
            print(f"    Resets in: {sw['resets_in']}")

    if "code_review" in data:
        cr = data["code_review"]
        print(f"\n  Code Review Quota: {cr['used']} used")

    if "limit_reached" in data:
        print(f"  ⚠️  Rate limit reached!")

    # OpenAI rate limits (legacy/API key mode)
    if "rate_limits" in data:
        rl = data["rate_limits"]
        print(f"\n  API Rate Limits (per minute):")
        if "remaining-requests" in rl and "limit-requests" in rl:
            print(f"    Requests: {rl['remaining-requests']}/{rl['limit-requests']} remaining")
        if "remaining-tokens" in rl and "limit-tokens" in rl:
            remaining = int(rl['remaining-tokens'])
            limit = int(rl['limit-tokens'])
            print(f"    Tokens:   {remaining:,}/{limit:,} remaining")

    # Gemini-specific
    if "tier" in data:
        print(f"  📊 Tier: {data['tier']}")
    if "token_refreshed" in data:
        print(f"  🔄 Token auto-refreshed")
    if "token_expires_in" in data:
        print(f"  ⏱️  Token expires in: {data['token_expires_in']}")
    if "token_status" in data:
        print(f"  ⚠️  Token: {data['token_status']}")
    if "gcp_project" in data:
        print(f"  📦 GCP Project: {data['gcp_project']}")

    # Antigravity per-model quotas
    if isinstance(data.get("models"), list) and "summary" in data:
        if "project_id" in data:
            print(f"  📦 Project: {data['project_id']}")
        if "subscription_tier" in data:
            print(f"  📊 Tier: {data['subscription_tier']}")
        # Weekly + 5h windows come from retrieveUserQuotaSummary and are the
        # only place the weekly limit is visible; show them before the per-model
        # rolling-window table that follows.
        if data.get("groups"):
            print(f"\n  Quota Windows (by model group):")
            for g in data["groups"]:
                five = g.get("five_hour") or {}
                week = g.get("weekly") or {}
                print(f"    {g.get('name', '?')}")
                if week:
                    r = format_reset_time(week.get("reset_time"))
                    r = f"  resets {r}" if r not in ("N/A", "Now") else ""
                    print(f"      Weekly: {week.get('used_pct', 0)}% used{r}")
                if five:
                    r = format_reset_time(five.get("reset_time"))
                    r = f"  resets {r}" if r not in ("N/A", "Now") else ""
                    print(f"      5-hour: {five.get('used_pct', 0)}% used{r}")
        summary = data["summary"]
        print(f"\n  Model Quotas:")
        print(f"    Models:    {summary.get('model_count', 0)}")
        print(f"    Tightest:  {summary.get('min_remaining_pct', 0)}% remaining")
        print(f"    Average:   {summary.get('avg_remaining_pct', 0)}% remaining")
        if "next_reset_in" in summary:
            print(f"    Next reset: {summary['next_reset_in']}")
        sorted_models = sorted(data["models"], key=lambda item: (item.get("remaining_pct", 0), item.get("name", "")))
        name_width = max([32] + [len(str(model.get("name", "?"))) for model in sorted_models])
        print(f"\n    {'Model':<{name_width}} {'Remaining':>10}  Reset")
        print(f"    {'-'*name_width} {'-'*10}  {'-'*16}")
        for model in sorted_models:
            name = str(model.get("name", "?"))
            remaining = model.get("remaining_pct", 0)
            reset = model.get("reset_time") or ""
            print(f"    {name:<{name_width}} {remaining:>9}%  {reset}")

    # Gemini tier quotas
    if isinstance(data.get("models"), dict):
        print(f"\n  Model Quotas by Tier:")
        tier_order = ["3-Flash", "Flash", "Pro"]
        for tier_name in tier_order:
            tier_models = GEMINI_TIERS.get(tier_name, [])
            for model_id in tier_models:
                if model_id in data["models"]:
                    model_data = data["models"][model_id]
                    used = model_data.get("used", "?")
                    remaining = model_data.get("remaining", "?")
                    reset = model_data.get("resets_in", "")
                    reset_str = f" (resets: {reset})" if reset else ""
                    print(f"    {tier_name} ({model_id}): {used} used, {remaining} remaining{reset_str}")
                    break  # Only need first model from each tier


    # Z.AI-specific
    if "token_quota" in data:
        tq = data["token_quota"]
        used_pct = tq.get("percentage", 0)
        remaining_pct = 100 - used_pct
        print(f"\n  Token Quota:")
        print(f"    Used:      {used_pct}%")
        print(f"    Remaining: {remaining_pct}%")
        if "resets_in" in tq:
            print(f"    Resets in: {tq['resets_in']}")
        # Show actual numbers (only when the API provided them)
        if tq.get("limit") and "used" in tq:
            print(f"    ({tq['used']:,} / {tq['limit']:,} tokens)")

    if "quota_rate" in data:
        qr = data["quota_rate"]
        if qr["peak"]:
            print(f"\n  Quota Rate: ⚡ {qr['multiplier']} peak — ends in {qr['changes_in']}")
        else:
            print(f"\n  Quota Rate: {qr['multiplier']} off-peak — peak in {qr['changes_in']}")

    if "mcp_quota" in data:
        rq = data["mcp_quota"]
        if rq.get("limit"):
            print(f"\n  MCP Tools (monthly):")
            print(f"    Used:      {rq['used']:,} / {rq['limit']:,}")
            print(f"    Remaining: {rq['remaining']:,}")
            if "resets_in" in rq:
                print(f"    Resets in: {rq['resets_in']}")
            for tool, count in rq.get("tools", {}).items():
                print(f"      {tool}: {count:,}")

    if "weekly_usage" in data:
        wu = data["weekly_usage"]
        print(f"\n  7-Day Historical:")
        print(f"    API Calls: {wu['calls']:,}")
        print(f"    Tokens:    {wu['tokens']:,}")

    # Synthetic.new (subscription + rolling 5h + weekly credits)
    if "daily_subscription" in data:
        ds = data["daily_subscription"]
        print(f"\n  Subscription:")
        print(f"    Used:      {ds['used']:,} / {ds['limit']:,} ({ds['percentage']}%)")
        print(f"    Remaining: {ds['remaining']:,}")
        if "resets_in" in ds:
            print(f"    Renews in: {ds['resets_in']}")

    if "rolling_5h" in data:
        r5h = data["rolling_5h"]
        print(f"\n  5-Hour Rolling:")
        print(f"    Used:      {r5h['used']:,} / {r5h['limit']:,} ({r5h['percentage']}%)")
        print(f"    Remaining: {r5h['remaining']:,}")
        if r5h.get("limited"):
            print(f"    ⚠️  Currently rate-limited")
        if "next_tick_in" in r5h:
            print(f"    Next tick: {r5h['next_tick_in']}")

    if "weekly_credits" in data:
        wc = data["weekly_credits"]
        print(f"\n  Weekly Credits:")
        print(f"    Remaining: {wc['remaining_credits']} / {wc['max_credits']} ({wc['percent_remaining']}%)")
        if wc.get("next_regen_credits"):
            extra = f" (+{wc['next_regen_credits']})"
        else:
            extra = ""
        if "next_regen_in" in wc:
            print(f"    Next regen: {wc['next_regen_in']}{extra}")

    # OpenRouter-specific
    if "balance_usd" in data:
        balance = data["balance_usd"]
        total_credits = data.get("total_credits_usd", 0)
        total_usage = data.get("total_usage_usd", 0)
        print(f"\n  Balance:")
        print(f"    Current:   ${balance:.2f}")
        print(f"    Purchased: ${total_credits:.2f}")
        print(f"    Used:      ${total_usage:.2f}")
    if "dashboard_url" in data:
        print(f"  🔗 {data['dashboard_url']}")

    # Kimi-specific
    if "balance" in data and "cash_balance" in data:
        balance = data["balance"]
        cash = data["cash_balance"]
        voucher = data["voucher_balance"]
        currency = data.get("currency", "USD")
        symbol = "$" if currency == "USD" else "¥"
        
        print(f"\n  Balance ({currency}):")
        print(f"    Total:     {symbol}{balance:.4f}")
        print(f"    Cash:      {symbol}{cash:.4f}")
        print(f"    Voucher:   {symbol}{voucher:.4f}")

    # Grok-specific billing data
    if "credit_usage" in data:
        usage = data["credit_usage"]
        print(f"\n  Credits ({usage.get('period', 'current period')}):")
        if "percentage" in usage:
            print(f"    Used:      {usage['percentage']:g}%")
        if "resets_in" in usage:
            print(f"    Resets in: {usage['resets_in']}")
    if "product_usage" in data:
        print("\n  Product Usage:")
        for product in data["product_usage"]:
            print(f"    {product['product']:<12} {product['percentage']:g}%")
    if "prepaid_balance_usd" in data:
        print(f"  💳 Prepaid balance: ${data['prepaid_balance_usd']:.2f}")
    if "on_demand_enabled" in data:
        print(f"  💳 On-demand: {'enabled' if data['on_demand_enabled'] else 'disabled'}")
    if "cli_access" in data:
        print(f"  🤖 CLI Access: {'yes' if data['cli_access'] else 'no'}")
    if "team" in data:
        print(f"  👥 Team: {data['team']}")
    if "blocked_reason" in data:
        print(f"  🚫 Blocked: {data['blocked_reason']}")
    # note: "token_expires_in" is already rendered by the shared token line above

    # General info
    if "source" in data:
        print(f"  📡 Source: {data['source']}")

    # Error/info messages
    if "error" in data:
        # Only show as error if we don't have auth info
        if "auth" not in data and "account" not in data and "api_key_valid" not in data:
            print(f"  ❌ {data['error']}")
        else:
            print(f"  ⚠️  {data['error']}")
    if "hint" in data:
        print(f"  💡 {data['hint']}")
    if "note" in data:
        print(f"  📝 {data['note']}")
    if "fallback" in data:
        print(f"  🔗 {data['fallback']}")
    if "dashboard" in data:
        print(f"  🔗 {data['dashboard']}")
    if "hint_refresh" in data:
        print(f"  🔄 {data['hint_refresh']}")


def get_color_for_pct(pct: float) -> str:
    """Get ANSI color code based on usage percentage"""
    if pct >= 100:
        return COLORS['bold_red']
    elif pct >= 90:
        return COLORS['red']
    elif pct >= 70:
        return COLORS['yellow']
    else:
        return COLORS['green']


def colorize_pct(pct_str: str, pct: float) -> str:
    """Wrap percentage string in appropriate color"""
    color = get_color_for_pct(pct)
    return f"{color}{pct_str}{COLORS['reset']}"


def get_status_icon(pct: float) -> str:
    """Get status emoji based on usage percentage"""
    if pct >= 100:
        return "❌"
    elif pct >= 90:
        return "🔴"
    elif pct >= 70:
        return "⚠️"
    else:
        return "✅"


# Shared oneline formatting helpers

def _reset_suffix(*resets, placeholder="-"):
    """Compact '↻a/b' suffix from reset strings; None if nothing usable.

    A missing or "N/A" value renders as *placeholder* rather than being dropped,
    because in a multi-value suffix the slot *position* carries the meaning:
    `↻-/13h51m` says the surviving countdown is the 7d one.  Silently omitting
    the absent value instead yields a bare `↻13h51m` that could belong to either
    window — the ambiguity this placeholder exists to remove.  Claude's 5h window
    reports `resets_at: null` whenever it is idle, so the ambiguous form is the
    common case, not an edge case.

    When *every* slot is a placeholder the suffix is dropped entirely.  There is
    then no position left to disambiguate, so `↻-` would add nothing — and it is
    actively harmful: `_compact_oneline()` lets a countdown supersede the static
    window label, so a lone placeholder would replace a useful `(5h)`/`(7d)` with
    `(-)`.  This rule is what keeps single-window providers (Grok, Antigravity,
    Gemini, and weekly-only Codex) rendering exactly as before.
    """
    vals = []
    for r in resets:
        if r and r != "N/A":
            vals.append(r.replace(" ", ""))
        elif placeholder:
            vals.append(placeholder)
    if not vals or (placeholder and all(v == placeholder for v in vals)):
        return None
    return f"↻{'/'.join(vals)}"


def _fmt_both(label, s5, s7, use_color):
    """Dual-window: 'Label: X%/Y% <icon>'"""
    m = max(float(s5), float(s7))
    d = f"{s5}%/{s7}%"
    return f"{label}: {colorize_pct(d, m)}" if use_color else f"{label}: {d} {get_status_icon(m)}"


def _fmt_single(label, inner, pct, suffix, use_color):
    """Single window; *suffix* goes outside the color span."""
    if use_color:
        s = f"{label}: {colorize_pct(inner, pct)}"
        return f"{s} {suffix}" if suffix else s
    if suffix:
        return f"{label}: {inner} {suffix} {get_status_icon(pct)}"
    return f"{label}: {inner} {get_status_icon(pct)}"


def _fmt_balance(label, balance_str, balance, use_color):
    """Prepaid-balance line with shared threshold ladder."""
    if use_color:
        c = COLORS['bold_red'] if balance <= 0 else COLORS['red'] if balance < 1.0 else COLORS['yellow'] if balance < 5.0 else COLORS['green']
        return f"{label}: {c}{balance_str}{COLORS['reset']}"
    return f"{label}: {balance_str} {'❌' if balance <= 0 else '🔴' if balance < 1.0 else '⚠️' if balance < 5.0 else '✅'}"


def _compact_oneline(rendered: str) -> str:
    """Ceil values and reduce reset countdowns to one parenthesized unit."""
    rendered = re.sub(
        r"(\d+(?:\.\d+)?)%",
        lambda m: f"{math.ceil(float(m.group(1)))}%",
        rendered,
    )
    for icon in (" ✅", " ⚠️", " 🔴", " ❌"):
        rendered = rendered.replace(icon, "")
    rendered = rendered.replace("🔑", "no key").replace("⏰", "expired").replace("❌", "ERR")

    def compact_reset(value: str) -> str:
        # Every group is optional, so this matches "" as well — but the caller
        # splits on "/" and _reset_suffix never emits an empty field, so the
        # only non-time value reaching here is the `-` placeholder, which fails
        # the match and is returned unchanged.
        match = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?", value)
        if not match:
            return value
        days, hours, minutes = (int(v or 0) for v in match.groups())
        total_minutes = days * 1440 + hours * 60 + minutes
        if total_minutes >= 1440:
            return f"{math.ceil(total_minutes / 1440)}d"
        if total_minutes >= 60:
            return f"{math.ceil(total_minutes / 60)}h"
        return f"{max(1, total_minutes)}m"

    # `-` is last in the character class so it is a literal, not a range.  It
    # must be accepted or a placeholder-bearing suffix is left uncompacted and
    # the raw `↻` leaks into the status line.  Collapse *every* `↻…` group, not
    # just the first: Antigravity's two model groups each carry their own reset
    # pair, and leaving a second `↻` raw would spill the glyph into the line.
    if re.search(r" ↻[0-9dhm/-]+", rendered):
        rendered = re.sub(
            r" ↻([0-9dhm/-]+)",
            lambda m: " (" + "/".join(compact_reset(v) for v in m.group(1).split("/")) + ")",
            rendered,
        )
        # The reset countdown supersedes the provider's static window label.
        rendered = re.sub(r" \((?:5h|7d|monthly)\)(?= \([0-9dhm/-]+\)$)", "", rendered)
    # Tight tmux form: Label:99%(4h), while preserving semantic spaces inside
    # error text such as "no key".
    rendered = re.sub(r":\s+", ":", rendered, count=1)
    rendered = re.sub(r"\s+(?=\()", "", rendered)
    return rendered.rstrip()


# Per-provider oneline renderers

def _make_str_pct_renderer(label, ok_check, w5_key, w7d_key):
    """Factory for Claude/Codex-style percent-dual renderers (string percents)."""
    def _r(data, window, use_color, show_resets=False):
        if not ok_check(data):
            return None
        has5, has7 = w5_key in data, w7d_key in data
        if window == "both" and has5 and has7:
            s = _fmt_both(label, data[w5_key]["used"].rstrip("%"), data[w7d_key]["used"].rstrip("%"), use_color)
            if show_resets and (suf := _reset_suffix(data[w5_key].get("resets_in"), data[w7d_key].get("resets_in"))):
                s += f" {suf}"
            return s
        # Single-window (or degraded `both`): render whichever window exists,
        # preferring the requested one but falling back so a provider that
        # only exposes one window (e.g. Codex weekly-only) still shows up.
        order = [w7d_key, w5_key] if window == "7d" else [w5_key, w7d_key]
        for key in order:
            if key in data:
                s = data[key]["used"]
                suffix = "(7d)" if key == w7d_key else "(5h)"
                out = _fmt_single(label, s, float(s.rstrip("%")), suffix, use_color)
                if show_resets and (suf := _reset_suffix(data[key].get("resets_in"))):
                    out += f" {suf}"
                return out
        return None
    return _r


def _make_balance_renderer(label, ok_key, get_balance):
    """Factory for OpenRouter/Kimi-style balance renderers."""
    def _r(data, window, use_color, show_resets=False):
        if not (data.get("status") == "ok" and ok_key in data):
            return None
        bal, s = get_balance(data)
        return _fmt_balance(label, s, bal, use_color)
    return _r


def _render_zai(data, window, use_color, show_resets=False):
    if not (data.get("status") == "ok" and "token_quota" in data):
        return None
    pct = data["token_quota"].get("percentage", 0)
    rq = data.get("mcp_quota", {})
    if window == "both" and rq.get("limit"):
        s = _fmt_both("Z.AI", str(pct), str(round(rq.get("used", 0) / rq["limit"] * 100)), use_color)
        resets = (data["token_quota"].get("resets_in"), rq.get("resets_in"))
    else:
        s = _fmt_single("Z.AI", f"{pct}% (5h)", pct, "", use_color)
        resets = (data["token_quota"].get("resets_in"),)
    if data.get("quota_rate", {}).get("peak"):
        s += " 3x" if use_color else " ⚡3x"
    if show_resets and (suf := _reset_suffix(*resets)):
        s += f" {suf}"
    return s


def _render_synthetic(data, window, use_color, show_resets=False):
    if data.get("status") != "ok":
        return None
    p5 = data.get("rolling_5h", {}).get("percentage")
    p7 = data.get("weekly_credits", {}).get("percent_used")
    r5 = data.get("rolling_5h", {}).get("next_tick_in")
    r7 = data.get("weekly_credits", {}).get("next_regen_in")
    if window == "both" and p5 is not None and p7 is not None:
        s, resets = _fmt_both("Synthetic", str(p5), str(p7), use_color), (r5, r7)
    elif window == "7d" and p7 is not None:
        s, resets = _fmt_single("Synthetic", f"{p7}% (7d)", float(p7), "", use_color), (r7,)
    elif p5 is not None:
        s, resets = _fmt_single("Synthetic", f"{p5}% (5h)", float(p5), "", use_color), (r5,)
    else:
        return None
    if show_resets and (suf := _reset_suffix(*resets)):
        s += f" {suf}"
    return s


def _render_gemini(data, window, use_color, show_resets=False):
    if not (data.get("status") == "ok" and "models" in data):
        return None
    parts = []
    for tier in ["3-Flash", "Flash", "Pro"]:
        for mid in GEMINI_TIERS.get(tier, []):
            if mid in data["models"]:
                s = data["models"][mid]["used"]
                p = float(s.rstrip("%"))
                part = f"{tier} {colorize_pct(s, p)}" if use_color else f"{tier} {s} {get_status_icon(p)}"
                if show_resets and (suf := _reset_suffix(data["models"][mid].get("resets_in"))):
                    part += f" {suf}"
                parts.append(part)
                break
    return f"Gemini: ( {' | '.join(parts)} )" if parts else None


def _render_antigravity(data, window, use_color, show_resets=False):
    if not (data.get("status") == "ok" and "summary" in data):
        return None

    groups = data.get("groups")
    win = data.get("windows")

    if window == "both" and groups:
        # Two slots, one per model group (Gemini Models, Claude and GPT
        # models).  Each slot is that group's "5h/weekly" usage followed by
        # its own reset countdown pair, so neither window nor group is hidden
        # behind a single "binding" choice.  Groups are joined by a bare "|"
        # (no spaces): "|" is outside _compact_oneline()'s reset character
        # class, so it delimits the slots without being swallowed by the
        # " / " the usage split and reset pair already rely on.
        units, percentages = [], []
        for g in groups:
            five = g.get("five_hour") or {}
            week = g.get("weekly") or {}
            u5 = int(five.get("used_pct", 0))
            uw = int(week.get("used_pct", 0))
            percentages += [u5, uw]
            unit = f"{u5}%/{uw}%"
            if show_resets:
                suf = _reset_suffix(
                    format_reset_time(five.get("reset_time")),
                    format_reset_time(week.get("reset_time")),
                )
                if suf:
                    unit = f"{unit} {suf}"
            units.append(unit)
        if not units:
            return None
        return _fmt_single("Antigravity", "|".join(units), max(percentages), "", use_color)

    if win:
        # Single-window output keeps the binding group's selected window.
        five = win.get("five_hour") or {}
        week = win.get("weekly") or {}
        used5 = int(five.get("used_pct", 0))
        usedw = int(week.get("used_pct", 0))
        used, label = (used5, "5h") if window == "5h" else (usedw, "7d")
        return _fmt_single("Antigravity", f"{used}%", used, f"({label})", use_color)

    # Fallback: summary endpoint unavailable, so only the per-model rolling
    # window is known.  Keep the old model-family two-slot view in that case.
    if window == "both" and "models" in data:
        # Fixed slots: Claude / Argon. Pair each reading with the
        # tightest model's reset, rather than an unrelated model's earlier reset.
        values, resets, percentages = [], [], []
        argon_models = [m for m in data["models"] if m["name"].startswith("gemini-") and "-argon-" in m["name"]]
        groups = [
            [m for m in data["models"] if m["name"].startswith("claude-")],
            argon_models,
        ]
        for models in groups:
            if not models:
                values.append("-")
                resets.append(None)
                continue
            remaining = min(m["remaining_pct"] for m in models)
            used = max(0, 100 - remaining)
            values.append(f"{used:g}%")
            percentages.append(used)
            tightest = [m for m in models if m["remaining_pct"] == remaining]
            reset = _earliest_antigravity_reset(tightest)
            resets.append(format_reset_time(reset) if reset else None)
        if not percentages:
            return None
        out = _fmt_single("Antigravity", "/".join(values), max(percentages), "", use_color)
        if show_resets and (suf := _reset_suffix(*resets)):
            out += f" {suf}"
        return out
    s = data["summary"]
    used = max(0, 100 - int(s.get("min_remaining_pct", 0)))
    mc = int(s.get("model_count", 0))
    if use_color:
        out = f"Antigravity: {colorize_pct(f'{used}%', used)} ({mc} models)"
    else:
        out = f"Antigravity: {used}% ({mc} models) {get_status_icon(used)}"
    if show_resets and (suf := _reset_suffix(s.get("next_reset_in"))):
        out += f" {suf}"
    return out


def _render_grok(data, window, use_color, show_resets=False):
    if not (data.get("status") == "ok" and "percentage" in data.get("credit_usage", {})):
        return None
    usage = data["credit_usage"]
    pct = float(usage["percentage"])
    period = usage.get("period", "period")
    out = _fmt_single("Grok", f"{pct:g}% ({period})", pct, "", use_color)
    if show_resets and (suf := _reset_suffix(usage.get("resets_in"))):
        out += f" {suf}"
    return out


# Provider registry — single source of truth.  Adding a provider: one entry
# here + a fetch function (+ a custom renderer if the shared ones don't fit).
#
# `oneline_icon` is the --icons replacement for `oneline_label`: a single-cell
# Nerd Font glyph, used to shorten a tmux status line where every column
# counts.  Codepoints are named so they can be re-checked against a font
# without decoding the file:
#     Claude       U+EC82  cod-claude          Codex   U+EC81  cod-openai
#     Grok         U+EB72  cod-twitter         Gemini  U+F0AE2 md-star_four_points
#     Antigravity  U+F02AD md-google           Z.AI    U+F0C37 md-alpha_z_circle
#     Kimi         U+F0C0A md-alpha_k_circle   OpenRouter U+F11E2 md-router
#     Synthetic    U+F0093 md-flask
# Every provider needs one: a half-populated table would render a line that is
# part glyph and part word.

PROVIDERS = [
    {"key": "claude", "title": "Claude Code", "oneline_label": "Claude",
     "oneline_icon": "\uec82",
     "arg_help": "Only check Claude Code", "fetch": "get_claude_usage",
     "gated": False, "creds": None, "oneline_order": 0,
     "render_oneline": _make_str_pct_renderer("Claude", lambda d: d.get("status") == "ok" or "five_hour" in d, "five_hour", "seven_day")},
    {"key": "codex", "title": "OpenAI Codex", "oneline_label": "Codex",
     "oneline_icon": "\uec81",
     "arg_help": "Only check Codex", "fetch": "get_codex_usage",
     "gated": False, "creds": None, "oneline_order": 1,
     "render_oneline": _make_str_pct_renderer("Codex", lambda d: d.get("status") == "ok", "primary_window", "secondary_window")},
    {"key": "gemini", "title": "Gemini CLI", "oneline_label": "Gemini",
     "oneline_icon": "\U000f0ae2",
     "arg_help": "Only check Gemini", "fetch": "get_gemini_usage",
     "gated": False, "creds": None, "oneline_order": 4,
     "render_oneline": _render_gemini},
    {"key": "zai", "title": "Z.AI (5h shared - GLM-4.x)", "oneline_label": "Z.AI",
     "oneline_icon": "\U000f0c37",
     "arg_help": "Only check Z.AI", "fetch": "get_zai_usage",
     "gated": False, "creds": None, "oneline_order": 2,
     "render_oneline": _render_zai},
    {"key": "openrouter", "title": "OpenRouter", "oneline_label": "OpenRouter",
     "oneline_icon": "\U000f11e2",
     "arg_help": "Only check OpenRouter", "fetch": "get_openrouter_usage",
     "gated": True, "creds": "get_openrouter_credentials", "oneline_order": 5,
     "render_oneline": _make_balance_renderer("OpenRouter", "balance_usd", lambda d: (d["balance_usd"], f"${d['balance_usd']:.2f}"))},
    {"key": "kimi", "title": "Kimi K2 (Moonshot AI)", "oneline_label": "Kimi",
     "oneline_icon": "\U000f0c0a",
     "arg_help": "Only check Kimi (Moonshot AI)", "fetch": "get_kimi_usage",
     "gated": True, "creds": "get_kimi_credentials", "oneline_order": 6,
     "render_oneline": _make_balance_renderer("Kimi", "balance", lambda d: (d["balance"], f"{'$' if d.get('currency', 'USD') == 'USD' else '¥'}{d['balance']:.2f}"))},
    {"key": "antigravity", "title": "Google Antigravity", "oneline_label": "Antigravity",
     "oneline_icon": "\U000f02ad",
     "arg_help": "Only check Google Antigravity", "fetch": "get_antigravity_usage",
     "gated": True, "creds": "get_antigravity_credentials", "oneline_order": 7,
     "render_oneline": _render_antigravity},
    {"key": "synthetic", "title": "Synthetic.new", "oneline_label": "Synthetic",
     "oneline_icon": "\U000f0093",
     "arg_help": "Only check Synthetic.new", "fetch": "get_synthetic_usage",
     "gated": True, "creds": "get_synthetic_credentials", "oneline_order": 3,
     "render_oneline": _render_synthetic},
    {"key": "grok", "title": "Grok (xAI)", "oneline_label": "Grok",
     "oneline_icon": "\ueb72",
     "arg_help": "Only check Grok (xAI)", "fetch": "get_grok_usage",
     "gated": True, "creds": "get_grok_credentials", "oneline_order": 8,
     "render_oneline": _render_grok},
]


def _apply_icon_label(rendered: str, label: str, icon: str) -> str:
    """Swap a renderer's leading ``Label: `` for its single-glyph icon.

    Done here rather than inside the renderers so the label stays a single
    literal per provider: the shared factories close over their label, so
    threading an icon through them would mean an extra parameter on five
    call layers for a purely presentational swap.

    Anchored to the start of the string on purpose — a bare replace would
    also rewrite the label if it reappeared inside the value (e.g. a future
    provider whose model names embed its own name).
    """
    prefix = f"{label}: "
    if rendered.startswith(prefix):
        return f"{icon}: {rendered[len(prefix):]}"
    return rendered


def print_oneline(results: dict, window: str = "5h", use_color: bool = False, cache_age: int | None = None,
                  show_resets: bool = False, compact: bool = False, icons: bool = False):
    """Print compact one-liner output"""
    if window not in ("5h", "7d", "both"):
        window = "5h"

    parts = []
    error_icon = f"{COLORS['bold_red']}ERR{COLORS['reset']}" if use_color else "ERR" if compact else "❌"
    nokey_icon = f"{COLORS['yellow']}no key{COLORS['reset']}" if use_color else "no key" if compact else "🔑"
    expired_icon = f"{COLORS['yellow']}expired{COLORS['reset']}" if use_color else "expired" if compact else "⏰"

    def fail_icon(data: dict) -> str:
        """Missing credentials / expired tokens are config issues, not outages — show them differently"""
        if data.get("error") == NO_CREDS_ERROR:
            return nokey_icon
        if data.get("token_status") == "expired" or data.get("error") == "Token expired":
            return expired_icon
        return error_icon

    for p in sorted(PROVIDERS, key=lambda p: p["oneline_order"]):
        key = p["key"]
        if key not in results:
            continue
        data = results[key]
        rendered = p["render_oneline"](data, window, use_color, show_resets)
        if rendered is not None:
            if icons:
                # Before _compact_oneline() so its ``": " -> ":"`` tightening
                # applies to the icon prefix too.
                rendered = _apply_icon_label(rendered, p["oneline_label"], p["oneline_icon"])
            if compact:
                rendered = _compact_oneline(rendered)
            if "stale_fallback" in data and not compact:
                age = data.get("stale_age_seconds", 0)
                tag = f"(stale {format_cache_age(age)})"
                if use_color:
                    tag = f"{COLORS['yellow']}{tag}{COLORS['reset']}"
                rendered = f"{rendered} {tag}"
            parts.append(rendered)
        elif "error" in data or data.get("token_status") == "expired":
            separator = ":" if compact else ": "
            label = p["oneline_icon"] if icons else p["oneline_label"]
            parts.append(f"{label}{separator}{fail_icon(data)}")

    line = ("_" if compact else " | ").join(parts)
    if cache_age is not None and not compact:
        line += f" (cached {format_cache_age(cache_age)})"
    print(line)


def main():
    import argparse

    epilog = """
Credential Locations (auto-discovered):
  Claude     ~/.claude/.credentials.json (Linux)
              macOS Keychain "Claude Code-credentials" (macOS)
  Codex      ~/.codex/auth.json
  Gemini     ~/.gemini/oauth_creds.json (auto-refreshes expired tokens)
  Z.AI       $ZAI_KEY or $ZAI_API_KEY environment variable
  OpenRouter $OPENROUTER_API_KEY environment variable
  Kimi       $MOONSHOT_API_KEY environment variable
  Antigravity system keyring, or $ANTIGRAVITY_REFRESH_TOKEN
  Synthetic  $SYNTHETIC_API_KEY environment variable
  Grok       ~/.grok/auth.json, or $GROK_ACCESS_TOKEN

Setup (one-time):
  claude           # Login to Claude Code
  codex login      # Login to OpenAI Codex
  gemini           # Login to Gemini CLI
  antigravity auth login  # Login to Google Antigravity
  grok login       # Login to Grok CLI
  export ZAI_KEY=your-key         # Add to ~/.zshrc or ~/.bashrc
  export MOONSHOT_API_KEY=key     # Add to ~/.zshrc or ~/.bashrc
  export SYNTHETIC_API_KEY=key    # Add to ~/.zshrc or ~/.bashrc

Examples:
  cclimits              # Check all tools (detailed)
  cclimits --claude     # Claude only
  cclimits --kimi       # Kimi only
  cclimits --antigravity # Antigravity only
  cclimits --synthetic  # Synthetic.new only
  cclimits --grok       # Grok (xAI) credits only
  cclimits --json       # JSON output
  cclimits --oneline      # Compact one-liner (5h window)
  cclimits --oneline 7d   # Compact one-liner (7d window)
  cclimits --oneline both # Compact one-liner (5h/7d window)
  cclimits --oneline both --resets  # One-liner with reset countdowns (↻3h24m/4d12h)
  cclimits --oneline both --compact --resets --icons  # Shortest form, Nerd Font glyphs

Example Output:
  # One-liner (5h window)
  Claude: 4.0% (5h) ✅ | Codex: 0% (5h) ✅ | Z.AI: 1% (5h) ✅ | Gemini: ( 3-Flash 7% ✅ ... ) | Kimi: $49.59 ✅ | Antigravity: 65% (8 models) ✅ | Synthetic: 0% (5h) ✅
"""

    parser = argparse.ArgumentParser(
        description="Check AI CLI usage/quota for Claude, Codex, Gemini, Z.AI, OpenRouter, Kimi, Antigravity, Synthetic.new, Grok",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("--oneline", nargs="?", const="5h", metavar="WINDOW",
                        help="Compact one-liner output (5h, 7d, or both; default: 5h)")
    parser.add_argument("--noemoji", action="store_true",
                        help="Use colored text instead of emojis (for terminals without emoji support)")
    parser.add_argument("--resets", "--timeremaining", action="store_true", dest="resets",
                        help="Append reset countdowns (↻2h15m) to --oneline output")
    parser.add_argument("--compact", action="store_true",
                        help="Compact --oneline: ceil values, no icons, reset as (7d)/(16h)/(35m)")
    parser.add_argument("--icons", action="store_true",
                        help="Replace --oneline provider names with Nerd Font glyphs "
                             "(requires a patched font; renders as boxes without one)")
    for _p in PROVIDERS:
        parser.add_argument(f"--{_p['key']}", action="store_true", help=_p["arg_help"])
    parser.add_argument("--cached", action="store_true", help="Use cached data if fresh (< TTL), fetch if stale")
    parser.add_argument("--cache-ttl", type=int, metavar="SECONDS",
                        help="Override default TTL (default: 60, implies --cached)")
    parser.add_argument("--no-stale-fallback", action="store_true",
                        help="Disable stale-cache fallback for transient API errors")
    args = parser.parse_args()

    # Determine cache settings
    use_cache = args.cached or args.cache_ttl is not None
    cache_ttl = args.cache_ttl if args.cache_ttl is not None else DEFAULT_CACHE_TTL

    # Which providers were explicitly requested (empty = check all)
    requested = [p["key"] for p in PROVIDERS if getattr(args, p["key"])]
    check_all = not requested

    # Try to read from cache if caching is enabled
    results = None
    cache_age = None
    if use_cache:
        cached = read_cache(cache_ttl, providers=requested or None)
        if cached is not None:
            results, ages = cached
            cache_age = max(ages.values())

    skip_fetch = results is not None
    if not skip_fetch:
        results = {}

        # Build the work list from the PROVIDERS registry.
        # Credential discovery for gated providers runs before submission
        # so that check_all without credentials simply omits the provider.
        # The actual HTTP fetches then run concurrently in a thread pool so
        # the total wall time approximates the slowest single provider
        # rather than the sum.
        work: list[tuple[str, Callable[[], dict]]] = []

        for p in PROVIDERS:
            pkey = p["key"]
            if p["gated"]:
                cred_fn = globals()[p["creds"]]
                requested = getattr(args, pkey) or (check_all and cred_fn())
            else:
                requested = check_all or getattr(args, pkey)
            if not requested:
                continue
            # A provider whose rate-limit window is still open would answer with
            # the same 429 and a longer block, so the request isn't spent at all:
            # emit the backoff result and let the stale-cache fallback serve the
            # last good reading.  One small file read per provider, no network.
            wait = backoff_remaining(pkey)
            if wait:
                results[pkey] = blocked_result(pkey, wait)
                continue
            work.append((pkey, globals()[p["fetch"]]))

        if work:
            with ThreadPoolExecutor(max_workers=len(work)) as executor:
                future_map = {
                    name: executor.submit(fn) for name, fn in work
                }
                # Collect results in canonical provider order, not
                # completion order, so output (especially --json key
                # order) is deterministic.
                for p in PROVIDERS:
                    if p["key"] in future_map:
                        try:
                            results[p["key"]] = future_map[p["key"]].result()
                        except Exception as exc:
                            results[p["key"]] = {"error": str(exc)}

        # Read stale cache BEFORE writing so the fallback age reflects the
        # previous good entry, not the write we're about to do.  Bounded by
        # STALE_CACHE_MAX_AGE (ignores normal TTL).
        stale_cached = None
        if not args.no_stale_fallback:
            stale_cached = read_cache(cache_ttl, max_age=STALE_CACHE_MAX_AGE)

        # Always write cache for future --cached calls.
        # Extended merge preserves prior good entries when this run hit a
        # transient error, so the cache stays the best known data.
        write_cache(results)

        # Apply stale-cache fallback: replace transient errors with the
        # last good cached entry (annotated with its age).
        if stale_cached is not None:
            cached_data, cached_age = stale_cached
            results = apply_stale_fallback(results, cached_data, cached_age)

    if args.json:
        print(json.dumps(results, indent=2))
    elif args.oneline:
        window = args.oneline if args.oneline in ("5h", "7d", "both") else "5h"
        print_oneline(results, window, use_color=args.noemoji, cache_age=cache_age,
                      show_resets=args.resets, compact=args.compact, icons=args.icons)
    else:
        print("\n🔍 AI CLI Usage Checker")
        cached_note = f"  (cached {format_cache_age(cache_age)} ago)" if cache_age is not None else ""
        print(f"   {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{cached_note}")

        for p in PROVIDERS:
            if p["key"] in results:
                print_section(p["title"], results[p["key"]])

        print("\n" + "="*50)
        print("  Done!")
        print("="*50 + "\n")


if __name__ == "__main__":
    main()
