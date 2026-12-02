# Recent Deltas (Last 3-5 Changes)

## 2026-12-02 (2): A Dead Credential Is Displayed, Not Buried Under Its Old Numbers

- **Symptom**: for nine logged-out hours the status line read `98%/18%(2h/13h)`. Live lookups were failing the whole time, and the on-screen numbers looked healthy and current.
- **Root cause**: three layers each did the *helpful* thing and produced a lie. `get_claude_usage()` reported Anthropic's answer verbatim (`HTTP 429`) even though the credential in hand was nine hours past `expiresAt`, because Anthropic answers a logged-out OAuth token with a 429 rather than a 401. `apply_stale_fallback()` then treated that error as transient and substituted the cached good entry. And `bin/cclimits-tmux` classified `expired` as transient too, so even a correctly-labelled failure would have been replaced by the previous reading - `expired` was in `is_transient_field` right next to `ERR`.
- **Fix - label the cause**: `claude_token_expired()` reads `expiresAt` from the credential file the token actually came from (Keychain and `CLAUDE_ACCESS_TOKEN` sources have no expiry field and answer False: unknown is not expired). Any failed Claude lookup with an expired credential in hand now returns `{"error": "Token expired", "token_status": "expired", ...}`, keeping the endpoint's status as `http_status` so 429-on-a-dead-token stays visible in `--json`. 401 now also carries `token_status`, which is the key the oneline renderer and `_is_transient_error` already keyed on.
- **Fix - don't let the backoff window hide it**: a provider inside its rate-limit window previously always printed `Rate limited` (transient), which resurrected the stale fallback. `blocked_result()` now passes through a cached stable credential error - `_stable_credential_error()` recognises `token_status: expired` and the `_NON_TRANSIENT_ERRORS` set - within `STALE_CACHE_MAX_AGE`; otherwise the rate-limit result stands.
- **Fix - wrapper**: `expired` moved out of `is_transient_field` and into `is_prior_reading`'s exclusion, i.e. it joins `no key` as a stable state that is displayed and is never used to cover a later failure. Outages (`❌`/`ERR`) keep the last-good protection exactly as before, and the Grok auto-refresh trigger is unaffected because it matches on its own grep.
- **Behaviour change**: a line that used to hold stale percentages for a logged-out provider now shows `expired`/`⏰` and drops that provider's numbers. Healthy providers still advance every refresh. Four parametrized merge cases and two wrapper tests were re-written to assert the new behaviour, and the ones that were about *outage* protection were switched to `ERR` so they keep testing what they were named for.
- **Tests**: 433 -> 454 cases; **453 passed** plus the known `test_render_antigravity_both...` date-drift failure; requests-free venv **444 passed, 9 deselected**. New coverage: 429/500/401 on an expired credential, backoff still recorded through an auth failure, unknown expiry stays an outage, `blocked_result` passthrough and its 24h bound, `_stable_credential_error` classification, CLI showing `expired` rather than `Rate limited` while gated, and wrapper cases for expired-replaces-stale and expired-not-reused-as-a-prior-reading.
- **Files**: `lib/cclimits.py`, `bin/cclimits-tmux`, `tests/test_usage.py`, `tests/test_utils.py`, `tests/test_cli.py`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-12-02: A 429 Now Buys Silence, Not a Retry

- **Symptom**: the tmux Claude field sat on `98%/18%(2h/13h)` for hours with a frozen countdown and no stale marker, while every live read returned `❌ HTTP 429` and `Retry-After` in the 2800-3050s range.
- **Root cause #1 (the trigger, and not the endpoint)**: `~/.claude/.credentials.json` held `expiresAt 01:28` with a file mtime of the *previous* 17:28 - nine hours of `ensure_claude_token()` refresh attempts that never wrote back. Every request therefore went out on a dead token, and Anthropic answered `429 rate_limit_error` (Cloudflare-served, no `anthropic-ratelimit-*` headers) instead of 401, so the existing 401 -> force-refresh -> retry path never fired. Re-authenticating restored HTTP 200 **on the unchanged 180s polling cadence**, which rules polling frequency out as the trigger; the `98%` on screen was a residual reading and live usage was 0%.
- **Root cause #2 (wrong regardless of #1)**: nothing anywhere read `Retry-After` - `http_get` returned `(status, data)` and dropped the headers entirely - so a 429 was retried on the normal interval, re-entering the block every cycle; the wrapper kept its 180s lease whatever the server said; and `merge_last_good()` preserves the last good field with no age marker and no expiry, which is exactly what made a nine-hour-old percentage indistinguishable from a live one.
- **Fix - HTTP layer**: `http_request()` returns `HttpResponse(status, data, headers)`; `http_get`/`http_post` are now thin two-tuple wrappers over it, so no other provider and no existing mock had to change. The Claude usage call uses `http_request` because that is the header that matters.
- **Fix - deadline as state**: per-provider deadlines live in `~/.cache/cclimits/backoff` as `provider epoch seconds` lines (line-oriented because `bin/cclimits-tmux` must parse them with `read` and an integer compare alone), locked and written atomically at 0600. `Retry-After` is honoured in both delta-seconds and HTTP-date form, clamped to 30s-1h (Claude Code's own ceiling); a 429 with no header doubles from the previous window starting at 300s, so a persistently refusing endpoint is probed less each time. HTTP 200 clears it. `CCLIMITS_NO_BACKOFF=1` opts out.
- **Fix - honouring it**: `main()` does not fetch a provider inside its window; it emits `{"error": "Rate limited", "rate_limited": true, "retry_in": n}`, which `_is_transient_error` accepts, so the existing stale fallback still serves the last good reading and other providers advance normally. `bin/cclimits-tmux` skips the refresh only when *every* provider in the view is gated - provider flags come from `PROVIDER_KEYS`, otherwise `--oneline both` or `--compact` would masquerade as ungated providers and defeat the check - and it leaves the lease alone so the first tick after a deadline lifts refreshes at once instead of waiting out another TTL.
- **Tests**: 393 -> 433 cases; **432 passed** (3.14 + requests) and 423 passed / 9 deselected in a requests-free venv. Added: `parse_retry_after` both forms and junk, clamp/double/cap ladder, clear-on-success, per-provider independence, lapsed-history seeding, prune-after-one-window, malformed-file tolerance, 0600 mode, opt-out, gate skips the fetch, stale fallback still serves, one gated provider cannot freeze another, `retry_in` in `--json`, compact still emits the `ERR` the wrapper greps, plus five wrapper cases (skip, flags do not defeat the gate, partial gate, lapsed gate, unreadable gate file). `tests/conftest.py` and `tests/test_tmux_wrapper.py` now redirect the deadline file, so a developer who is *actually* rate-limited while running the suite cannot skew any of these.
- **Known pre-existing failure**: `test_render_antigravity_both_shows_both_groups_five_hour_weekly` asserts `1131d/1133d` countdowns against fixed 2030 dates and drifts daily; it fails identically at `4d094db` and is not addressed here.
- **Not done**: the display still cannot tell a frozen reading from a live one (no stale marker in the compact/tmux path, `resets_in` baked in at fetch time rather than stored as `resets_at`), and the *reason* the nine-hour refresh failed is still unexplained.
- **Files**: `lib/cclimits.py`, `bin/cclimits-tmux`, `tests/conftest.py`, `tests/test_usage.py`, `tests/test_utils.py`, `tests/test_cli.py`, `tests/test_tmux_wrapper.py`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-11-30: Antigravity Weekly Window Surfaced in `--oneline both`

- **Symptom**: the tmux line's Antigravity number tracked only a rolling ~5h window, so its reset always read ~`4h` and the weekly limit the Antigravity UI shows was invisible; users reported the bar "didn't match reality".
- **Root cause**: cclimits read per-model quota from `retrieveUserQuota`, whose `BucketInfo` carries just one `remainingFraction`+`resetTime` per model — the rolling 5h window. The weekly limit is exposed **only** by a different endpoint, `retrieveUserQuotaSummary` (confirmed from the `agy` CLI's own log: it calls `retrieveUserQuotaSummary` 606×, never `retrieveUserQuota` for the bar), which reports one `5h` and one `weekly` bucket per model *group* ("Gemini Models", "Claude and GPT models").
- **Fix**: `get_antigravity_usage()` now also POSTs `retrieveUserQuotaSummary` and stores `groups` (both groups, both windows). `_render_antigravity` `both` now shows **one slot per model group**, each as `5h%/weekly%` with that group's own reset pair (e.g. `󰊭:22%/8%(4h/4d)|0%/0%`), so neither window nor group is hidden. Color reflects the highest window across all groups; single-window `5h`/`7d` output picks the respective window from the busiest group. Detailed gained a `Quota Windows (by model group)` block above the per-model table.
- **Groups joined by a bare `|`**: usage already uses `/` and reset countdowns use `/`. `|` sits outside `_compact_oneline()`'s reset character class `[0-9dhm/-]`, so it delimits the slots without being swallowed (a tight `/` would over-match and even invent a `1m` countdown from a trailing digit) and without leaving spaces.
- **Compact now folds every `↻`**: `_compact_oneline()` collapsed only the first `↻…` via `re.search`; Antigravity's two groups can each emit a reset pair, so a second raw `↻` would leak into the status line. Switched to `re.sub` over all matches — single-`↻` providers are unaffected.
- **Resilience**: the summary call is best-effort after `fetchAvailableModels` succeeds. `http_post` already swallows exceptions to `(0, err)`, so a non-200 simply omits `groups` and the renderer falls back to the previous per-model two-family view — a summary outage can never blank the bar or fail the lookup.
- **Compaction unchanged**: the tmux `--compact` ceiling still rounds a reset up to one unit, so a `3d20h` weekly reset shows as `(4d)`; the exact value stays in the detailed view. This matches the existing Claude/Codex weekly behaviour and was left global on purpose.
- **Verification**: full suite **393 passed** (Python 3.14 venv). New/updated tests: `_normalize_antigravity_groups` 5h/weekly extraction, `_render_antigravity` both showing both groups + `_compact_oneline` folding both resets + no raw `↻`, no-`windows` model fallback, and a summary-endpoint-unavailable case asserting `groups`/`windows` absent. Live compact output: `󰊭:22%/8%(4h/4d)|0%/0%`; detailed `Weekly: 8% used resets 3d 20h / 5-hour: 22% used resets 3h 38m`.
- **Files**: `lib/cclimits.py`, `tests/test_usage.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-10-28: Google Family Quotas and Full Model Listing

- Final display preference: `--oneline both` uses fixed **Claude / Argon** slots, omitting general Gemini usage from the status line. Detailed/JSON model lists remain complete.
- Added a third Argon slot (Gemini / Claude / Argon), excluding Argon from the first slot. cclimits fetches Argon directly with the same two API calls; no agy subprocess. Matched agy 1.4.8's CLI User-Agent (`antigravity/cli/1.4.8`) and daily endpoint: legacy desktop identity silently omitted Argon. Live API output and `agy -p /usage` both reported 38% remaining and the same weekly reset.
- Antigravity `--oneline both` now displays Google (Gemini) / Claude usage and their corresponding reset countdowns. Each family selects its tightest quota; missing families retain a `-` slot. Other model families are excluded from this view.
- The Antigravity Nerd Font icon is Google's G (`U+F02AD`, `md-google`). Detailed output lists every model and expands the name column instead of truncating names or hiding rows after ten.
- Local CLI and tmux use `~/.local/bin/cclimits` through an explicit `CCLIMITS_BIN`; system-wide installation requires interactive sudo.
- Verification: usage, output and tmux wrapper tests passed (181 tests), including CLI-surface API retrieval, separate Argon usage/reset, family/reset pairing and missing-family slots. Live compact output: `󰊭:1%/27%/62%(2h/4h/3d)`.

## 2026-09-05: Review Fixes for Credential Safety and Cache Correctness

- Isolated HOME, all import-time credential paths and provider environment variables in pytest. Stubbed credential-discovery commands; blocked unmocked requests/urllib/socket connections. Every wrapper test now uses a fake or nonexistent Grok executable, including watch/corruption helpers.
- Claude/Codex locks fail closed on missing backends or filesystem errors. Unique 0600 staging files are written and synced before rotating a token. Failed final writes retain recovery data and report the private path on stderr. Claude selections retain their source, so Keychain tokens cannot switch to a different disk-backed account; locked re-reads stay pinned to the selected path.
- Cache version 2 stores each provider's timestamp with its data. Partial runs and transient failures preserve original ages; 25-hour-old values cannot be revived by a failed write cycle. Read/merge/write is locked and uses unique temp files. Old global-timestamp caches are deliberately invalidated, since their retained entries' ages cannot be recovered.
- Codex connection/429/5xx failures no longer become authentication errors; Gemini load/quota failures stay visible and cannot overwrite good cached quota as successful authentication. Gemini write warnings use stderr, preserving `--json`.
- tmux last-good merging recognizes both `_` and provider-level ` | ` boundaries, preserving Gemini's inner tier separators, ANSI colors and icons. Numeric exhausted-quota readings are not transient failures. Grok delegation also recognizes normal and colored expired output.
- Regression cases were run against the pre-fix behavior first for OAuth, cache, API errors/JSON and wrapper merging, then verified after fixes. No real credentials or provider APIs were used. System-wide installation is blocked by sudo requiring a password; no watchers were restarted.
- Verification: Python 3.14 local suite **383 passed**; separate venv with requests absent **374 passed, 9 deselected** (the requests-only cases). Bash/Node syntax checks, Node wrapper `--help`, and `git diff --check` passed. The existing CI matrix remains responsible for Python 3.9/3.11/3.13.

## 2026-08-30: One Expired Provider Froze Every tmux Reading

- **Symptom**: Grok's live billing API had rolled into a new weekly period and returned `0%`, but tmux remained at `22%(8h)` because Claude was expired in the same status line.
- **Root cause**: `bin/cclimits-tmux` rejected the entire refreshed line when any field contained `ERR`/`expired`. Last-good protection was line-wide rather than provider-scoped, so one provider's auth choice or outage froze every healthy provider.
- **Fix**: transient fields are now merged by provider label with the matching prior good field. Healthy fields always advance; a single-provider transient failure still keeps its last good value. `no key` remains an accepted stable state and deliberately replaces an old reading when the user logs out or chooses not to configure that provider.
- **Tests**: wrapper coverage adds mixed healthy/expired advancement and logged-out `no key` replacement cases.
- **Files**: `bin/cclimits-tmux`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-27: Idle Claude 5h Window Collapsed a Dual Countdown Into an Ambiguous One

- **Symptom**: the tmux line showed `Claude:0%/61%(14h)` — one countdown where two were expected, with no way to tell whether `14h` was the 5h or the 7d reset.
- **Root cause**: Anthropic returns `five_hour: {utilization: 0.0, resets_at: null}` while that window is idle (confirmed against the live endpoint; the parallel `limits` array agrees, marking the session entry `is_active: false`). `format_reset_time(None)` → `"N/A"` → `_reset_suffix()` filtered it out → a single-value suffix that `_compact_oneline()` reduced to `(14h)`. **The percentages were never affected** (`0%/61%` throughout); only the countdown vanished. So this is an ambiguity bug, not missing data.
- **Rejected: running a `claude` command to refresh, by analogy with the existing Grok delegation.** The two are not comparable. Grok's trigger is an *expired token* — `grok models` performs an auth exchange, repairs the state, and consumes no credits. Here nothing is broken: `resets_at: null` is the correct answer, because the window has not opened and therefore has no reset time. The only way to manufacture one is to send a real prompt, which would spend quota purely to populate a status line and would move the value being displayed from 0% to non-zero.
- **Fix**: `_reset_suffix(*resets, placeholder="-")` renders an absent slot rather than dropping it → `↻-/21h50m`, compact `(-/22h)`. Position is what carries the meaning: slot one is the 5h/rolling window, slot two the weekly one.
- **The load-bearing rule is the opposite one**: when *every* slot is a placeholder the suffix is dropped entirely. This is what makes a `placeholder` default safe globally. Without it, single-value call sites (`Grok`, `Antigravity`, `Gemini`, weekly-only `Codex`, single-window Claude) emit a lone `↻-`, which then triggers `_compact_oneline()`'s existing "countdown supersedes the static window label" rule (added to avoid `(7d) (7d)`) and **destroys** the label: `Grok:55%(-)` instead of `Grok:55%(7d)`, `Antigravity:3%(20 models)(-)`, `Gemini:( 3-Flash 5%(-) | … )`. Measured before committing to the global default; all seven call sites therefore needed no edit.
- **Both `_compact_oneline()` character classes had to accept `-`** (`[0-9dhm/]` → `[0-9dhm/-]`, `-` last so it is a literal, not a range). Verified by reverting just that hunk: the suffix goes uncompacted and a raw `↻-/13h51m` leaks into tmux, and in the mirror case the trailing field lands outside the parens (`(5h/)-`) where the empty string it leaves would compact to `1m` — a countdown invented from nothing, worse than the original ambiguity. `test_absent_second_window_invents_no_countdown` asserts `"1m" not in out` for exactly this.
- **Deliberately unchanged**: JSON keeps `resets_in: "N/A"` (display-layer only, verified), the detailed view keeps `Resets in: N/A` (multi-line, no positional ambiguity), and `bin/cclimits-tmux` needs no edit — confirmed live that `-` does not match its transient-failure regex `❌|⏰|ERR|:expired(_|$)` and that `CCLIMITS_TMUX_SEP` still splits only on `_`.
- **Pre-existing test isolation bug found and fixed**: `test_tmux_wrapper.py` built its subprocess env from a bare `os.environ.copy()`. The README tells users to export `CCLIMITS_TMUX_SEP`/`CCLIMITS_TMUX_ARGS`, so on any developer machine that actually uses the wrapper those leak in — an exported separator alone failed 6 of 15 wrapper tests before any of this work started, which would otherwise have been misread as regressions from this change. New `_clean_env()` strips all eight wrapper variables (both env builders shared the flaw); tests opt back in via `**extra`. Same class as the `isolated_credentials` / `GROK_AUTH_PATHS` fixtures.
- **Verification**: end-to-end through real `get_claude_usage()` parsing with the live idle response shape mocked at the HTTP boundary, plus the live tmux wrapper with and without a separator. Full suite 305 passed/6 failed → **320 passed/0 failed**. The 8 `test_http.py` failures in a `requests`-less venv are pre-existing (`ModuleNotFoundError`), reproduced identically under `git stash`.
- **Tests**: 311 → 320. `TestOnelineResetPlaceholder` — 5 new-behaviour cases (4 confirmed failing against the pre-change module) and 4 invariants that must hold both before and after (single-window label preserved, weekly-only Codex untouched, Grok/Antigravity unchanged).
- **Files**: `lib/cclimits.py`, `tests/test_output.py`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-17: `CCLIMITS_TMUX_SEP` — Stylable Provider Separator

- **Motivation**: `--compact` joins providers with `_` to save columns, which reads as a faint underscore among the digits. tmux status text accepts inline `#[...]` style sequences, so the separator can instead be the same coloured bar (`┃`, `#ff8800`) already used by `pane-active-border-style` and `window-status-format`, making the segment boundaries scan at a glance.
- **Implemented in the wrapper, not in `--compact`**: the separator is a tmux-specific display concern and its value is tmux markup. A `--separator` flag on `cclimits` would put tmux style sequences inside a general-purpose CLI *and* inside the cache; a wrapper-level substitution leaves `lib/cclimits.py` untouched.
- **Substituted on serve, never on write** — the load-bearing decision. The wrapper's last-good protection greps refreshed output for `❌|⏰|ERR|:expired(_|$)`. Had the separator been written into the cache, an arbitrary user string would defeat that `_` anchor and an outage would start overwriting good readings — the same frozen-value class of bug as the 2026-08-10 `no key` entry. Serving instead of writing also means a separator change lands on the next redraw rather than after the refresh TTL. Covered by `test_separator_is_not_written_to_the_cache` and `test_separator_does_not_break_transient_failure_protection`.
- **Literal insertion, found by test not by review**: the obvious `${line//_/$CCLIMITS_TMUX_SEP}` is wrong on bash 5.2+, which expands an unquoted `&` in a substitution replacement to the matched text — so `CCLIMITS_TMUX_SEP='#[fg=red]&'` silently emitted a stray `_`. `sed` is worse: it reinterprets `&`, `\`, and the `|` many users would pick as their bar glyph. Final form consumes one `_`-delimited field at a time (`${rest%%_*}` / `${rest#*_}`) and passes the separator as a printf argument, so it stays byte-for-byte literal. `test_separator_is_inserted_literally` exercises `#`, `|`, `&` and `\` together and fails against the parameter-expansion version.
- **Style must be restored, not just applied**: a tmux `#[...]` style persists to end of line, so `#[fg=#ff8800]┃` alone recolours every provider after the first separator. The documented value ends with `#[fg=cyan]` to return to the status-right colour.
- **Verification**: rendered in a live tmux 3.7b (nested server, `capture-pane -e`) — the bar draws in truecolor `38;2;255;136;0` while surrounding text stays `36` (cyan). `status-right-length` truncates on rendered width, not on style bytes. Also confirmed the feature composes with the same-day `CCLIMITS_TMUX_ERROR` work: a live `--watch` loop emits separator-styled lines normally and still switches to `cclimits!` when its own file is replaced mid-run. A tmux-native `#{s|_|...|:}` approach was tried first and rejected — it cannot wrap a `#()` job directly, and the `#{E:}` indirection needed to make it work leaves the separator invisible to the wrapper's own failure detection.
- **Tests**: 306 → 311. Three of the five new tests fail against the pre-change wrapper (verified by stripping `serve()` and reverting the call sites); the other two are invariants (cache stays raw, opt-in output byte-identical) that must hold both before and after.
- **Files**: `bin/cclimits-tmux`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-17: Status Line Froze on `cclimits...` — Corrupt Install Was Indistinguishable From a Cold Cache

- **Symptom**: the tmux status line sat on the `cclimits...` placeholder indefinitely.
- **Root cause (environment)**: `/usr/local/bin/cclimits-tmux` was a 461-byte Varnish **503 error page**, not a shell script (`file` reported `HTML document`). The user had installed via the README's `curl -o` recipe; `curl -o` writes the body of an HTTP error response to the output file **and still exits 0**, so a CDN hiccup silently produced an executable HTML file. Confirmed the mechanism directly: `curl -s -o f URL/does-not-exist` → exit 0, file contains `404: Not Found`; adding `-f` → exit 22, no file created. `/usr/local/bin/cclimits` (the Python script) was byte-identical to the repo and unaffected — only the wrapper was clobbered.
- **Why it presented as a freeze rather than an error**: the `--watch` loop had been running since before the overwrite, so its body was already parsed into memory and kept ticking. Only the `"$0"` child invocations failed. The loop tested `[ -n "$watch_out" ]` alone, so a failed invocation was indistinguishable from an empty one and it printed the reassuring cold-cache placeholder forever. Cache forensics confirmed the data was fine: `*.cache` held a valid `:0%/58%(3h/2d)_…` line stamped one minute *before* the wrapper's mtime.
- **Fix 1 — README**: `curl -o` → `curl -fLo` for both files, with an explicit warning about the exit-0-on-error behaviour. Also documented that `-f` cannot catch a *truncated* download (that is a successful 200) and added a post-install `ast.parse` + `bash -n` verification snippet.
- **Fix 2 — wrapper**: the watch loop now branches on the exit status of `"$0"`, emitting `CCLIMITS_TMUX_ERROR` (default `cclimits!`) for a failed invocation and reserving `CCLIMITS_TMUX_PLACEHOLDER` for genuinely empty output. Uses `${VAR-default}` for consistency with the placeholder, and redirects the child's stderr to avoid spamming the tmux server log every tick.
- **Tests**: 294 → 296 (306 total collected with `requests` installed). The two new tests corrupt a *copy* of the wrapper **after** its loop is live, reproducing the in-memory-loop timing — an earlier draft that corrupted the file before launch was wrong and failed, since bash then never read the loop at all and exited immediately. Confirmed non-vacuous by reverting the loop to the old logic: both fail, both pass again after restoring.
- **Pre-existing failures ruled out**: 8 `test_http.py` failures in the scratch venv were `ModuleNotFoundError: requests`, reproduced identically under `git stash`, and cleared by installing `requests`.
- **Files**: `bin/cclimits-tmux`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-16: Grok Remains Visible After Weekly Reset

- **Symptom**: Grok disappeared from the tmux status line immediately after its 7-day credit period rolled over.
- **Root cause**: the live billing response supplied the new weekly `currentPeriod` start/end but omitted `creditUsagePercent` at zero usage. `get_grok_usage()` therefore produced period metadata without a percentage, and `_render_grok()` correctly rejected the incomplete display value.
- **Fix**: when a recognized weekly/monthly period is present but the percentage is omitted, normalize the new period to `0.0%`. Completely empty or unrecognized billing configs remain unset rather than being misreported as zero.
- **Test**: added a regression fixture matching the observed post-reset response shape.
- **Files**: `lib/cclimits.py`, `tests/test_usage.py`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-11: `--icons` — Nerd Font Glyphs Instead of Provider Names

- **Motivation**: the default tmux line `Claude:40%/64%(3h/2d)_Codex:34%(7d)_Grok:55%(6d)` is 48 columns, of which 18 are the words `Claude`/`Codex`/`Grok`. `--icons` replaces each with a one-cell glyph → 36 columns, a 12-column saving with no information lost.
- **Opt-in, not a default**: a Nerd Font glyph without a patched font renders as a replacement box, which is strictly worse than the word it replaced. cclimits is a public npm package, so the default output is unchanged and `test_default_output_is_unchanged` guards that.
- **Glyph selection was verified against the installed font, not guessed**: parsed `cmap` (format 4/12) and `post` v2.0 tables of `VictorMonoNerdFontMono-Regular.ttf` (Nerd Font 3.5.0) directly to confirm each codepoint is actually present and to recover its Nerd Font name. Claude and Codex have real brand glyphs (`cod-claude` U+EC82, `cod-openai` U+EC81). **There is no xAI/Grok glyph in Nerd Font 3.5.0** — searched `xai|grok|twitter|alpha_x`; Grok uses `cod-twitter` (U+EB72) as the closest brand proxy. The remaining six use Material Design glyphs; Gemini's `md-star_four_points` happens to match Google's actual Gemini mark.
- **Implemented in `print_oneline()`, not in the renderers**: all nine renderers emit `"{label}: ..."` via the shared `_fmt_*` helpers, so a single prefix swap covers every provider. Threading an icon through `_make_str_pct_renderer` / `_make_balance_renderer` closures would have added a parameter to five call layers for a purely presentational change. `_apply_icon_label()` is anchored with `startswith`, not `replace`, so a label recurring inside a value (`Grok: 5% Grok-4`) is untouched.
- **Ordering matters**: the swap runs *before* `_compact_oneline()` so that function's existing `": " → ":"` tightening applies to the icon prefix too. The failure branch builds its label independently of the renderers, so it needed a separate change — and its own test, or it would have kept printing words next to glyph-labeled successes.
- **Latent trap in the wrapper, caught before shipping**: `bin/cclimits-tmux` triggers Grok's safe auto-refresh on `grep -qE 'Grok:(expired|⏰)'`. Renaming the label to a glyph would have made that pattern permanently unmatchable, silently disabling the recovery path — the status line would sit on `expired` until the next manual `grok` run, with nothing indicating the mechanism had stopped firing. The pattern now accepts both spellings via `GROK_ICON=$'\ueb72'`. Confirmed non-vacuous: the new test fails against the old single-label pattern.
- **Tests**: 294 → 303. `TestOnelineIcons` covers the compact line and its exact column saving, the opt-in regression guard, non-compact spacing, glyph-labeled failure states, single-codepoint + uniqueness invariants over the whole registry, and the two `_apply_icon_label` anchoring edge cases; `test_expired_grok_is_refreshed_when_labeled_by_icon` covers the wrapper trap.
- **Files**: `lib/cclimits.py`, `bin/cclimits-tmux`, `tests/test_output.py`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-10: tmux Wrapper — `no key` Froze the Status Line, Cold Cache Showed tmux's Own Error

- **Symptom**: the status line rendered tmux's internal marker `<'~/.local/bin/cclimits-tmux --watch' not ready>`. Source confirmed in tmux `format.c` `format_job_get()`: a job that is still alive but has produced no line for over a second gets that placeholder. So `--watch` was running yet emitting nothing.
- **Root cause of the empty output (environment, not code)**: the tmux server's PATH did not include `~/.local/bin`, so the wrapper's third resolution step (`PATH` lookup of `cclimits`) failed with exit 127. The second step didn't help either — `~/.local/bin/cclimits-tmux` was a *copy*, not a symlink, so `readlink -f` resolved to itself and the sibling `../lib/cclimits.py` probe looked for a nonexistent `~/.local/lib/cclimits.py`. Confirmed by cache forensics (only `.lease`/`.lock` present, never a `.cache` body) and by replaying `--watch` under `env -i` with the tmux server's exact PATH (empty output, same file pattern). Fixed by the user out-of-band; the resolution chain itself was deliberately left unchanged.
- **Bug 1 — `no key` froze every refresh**: the last-good protection at `bin/cclimits-tmux` treated `🔑`/`no key` as a failure alongside `❌`/`⏰`/`ERR`. But a missing credential is a *stable* configuration state, not a transient outage — retrying can never change it. With `--grok` enabled and no Grok login, `Claude:…_Codex:…_Grok:no key` matched the failure regex, so every single refresh was rejected and the Claude/Codex percentages would have stayed pinned to the first reading forever. Verified live: the data cache mtime did not advance across a forced lease cycle. The failure regex is now `❌|⏰|ERR|:expired(_|$)` — transient states only. This is the same frozen-percentage class of bug as the 2026-08-06 entry, but triggered by `no key` rather than `expired`.
- **Bug 2 — cold cache emitted nothing**: `--watch` called `"$0"` and passed its output straight through, so before the first successful lookup it printed empty lines and tmux substituted `<'...' not ready>`. The loop now captures the output and falls back to `CCLIMITS_TMUX_PLACEHOLDER` (default `cclimits...`), so tmux always receives a complete line. The default uses `${VAR-default}` not `${VAR:-default}` so an intentionally empty placeholder (accepting tmux's marker) is honoured.
- **Verified the capture doesn't reintroduce blocking**: `out=$(cclimits-tmux)` returns in ~6ms even when the underlying cclimits sleeps 3s, because the background refresh subshell already redirects stdout to `/dev/null` and so does not hold the command substitution's pipe open.
- **Tests**: 291 → 294. New `test_missing_credentials_do_not_block_refresh`, `test_watch_mode_emits_placeholder_on_cold_cache`, `test_watch_mode_placeholder_can_be_disabled`; `test_watch_mode_keeps_emitting_complete_lines` now also asserts no blank emission and that the placeholder never interleaves with real data. All three new tests were confirmed to fail against the pre-fix wrapper (`git stash`) — not vacuous.
- **Files**: `bin/cclimits-tmux`, `tests/test_tmux_wrapper.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-10: Grok (xAI) Coding-Credit Usage

- **Correction after official source review**: the first pass incorrectly concluded that Grok had no quota API. Searching guessed public-style paths (`/usage`, `/quota`, `/limits`) and URL-shaped binary strings missed a path assembled at runtime. The public `xai-org/grok-build` source has an `x.ai/billing` extension in `crates/codegen/xai-grok-shell/src/extensions/billing.rs`, which constructs `GET {cli_proxy}/billing?format=credits` and sends the Grok session token plus `X-XAI-Token-Auth: xai-grok-cli`, `x-userid`, `x-grok-client-version`, and `x-grok-client-mode`. Local `~/.grok/logs/unified.jsonl` also contained real `billing: fetched credits config` snapshots. Live probe returned HTTP 200 with total 55%, GrokBuild 53%, GrokChat 2%, weekly period and prepaid/on-demand fields.
- **Implementation**: `get_grok_usage()` now calls `https://cli-chat-proxy.grok.com/v1/billing?format=credits`, parses `creditUsagePercent`, weekly/monthly `currentPeriod`, `productUsage`, prepaid balance, on-demand cap/used, unified-billing flag and top-up method. Legacy `monthlyLimit` + `used` fields remain a fallback. `/user?include=subscription` is now only a metadata fallback for plan/account/CLI-access when the raw billing response omits the CLI's remote-settings enrichment.
- **Oneline**: Grok has a real custom renderer: `Grok: 55% (7d) ✅ ↻6d4h`. The period comes from the server and can be `7d` or `monthly`.
- **Credentials**: `~/.grok/auth.json` is keyed by `"<oidc_issuer>::<client_id>"`, not flat; each entry holds `key` (access-token JWT), `refresh_token`, `expires_at`. `_read_grok_auth_file()` picks the entry with the latest expiry when several scopes exist. Env fallback is `GROK_ACCESS_TOKEN` only — `XAI_API_KEY` is a different pay-per-token product and cannot authenticate this billing endpoint.
- **Read-only by design**: unlike Claude/Codex, cclimits never refreshes or writes `~/.grok/auth.json`. Grok's token lives ~6h and the CLI rotates it itself; there was no evidence of what else the file's `auth.json.lock` guards, so writing was not worth the risk of stranding the user's CLI. An expired token short-circuits locally (no pointless HTTP round trip) and reports `token_status: expired`.
- **Reports**: credit usage + reset, per-product split, balances, plan (`subscriptionTier`), account email, `hasGrokCodeAccess`, team, block reason, and access-token countdown. Reuses the existing shared `📊 Plan:` / `👤 Account:` / `⏱️ Token expires in:` renderers.
- **Test isolation gap found & fixed**: `grok` is gated, and `isolated_credentials` didn't cover `~/.grok`, so on a logged-in dev machine the real account switched the provider on mid-test and broke the canonical-order assertion. The fixture now patches `GROK_AUTH_PATHS` / `GROK_MODELS_CACHE_PATHS` and clears `GROK_ACCESS_TOKEN`.
- **Tests**: 291 total — Grok coverage includes scoped-key parsing, installed-version discovery/env override, exact required headers, weekly/monthly periods, current + legacy response shapes, product split, settings/user metadata enrichment, auth failures, detailed/oneline rendering and compact reset collapsing; wrapper E2E tests cover cold-view continuity, official Grok delegation, last-good preservation and persistent watch output.
- **Compact/tmux follow-up**: `--compact` now uses ceiling instead of Python's `round()` (`42.1%` → `43%`) and removes all pictorial status icons. With `--resets`, countdowns collapse to one ceiled unit in parentheses: at least a day → `(7d)`, under a day → `(16h)`, under an hour → `(35m)`; dual windows use `(4h/2d)`. The countdown replaces the static period label, avoiding `(7d) (7d)`. Failures are plain text (`no key`, `expired`, `ERR`). The wrapper and `~/.tmux.conf` defaults include Grok and `--resets`.
- **Compact spacing/cache follow-up**: compact output hides `(stale ...)` and `(cached ...)` age tags and removes all structural padding: `Claude:99%/47%(4h/2d)_Codex:9%(7d)_Grok:55%(7d)`. Providers use `_` as the separator; semantic space inside `no key` is preserved.
- **tmux flicker + Grok refresh follow-up**: the wrapper now maintains a stable display cache independent of argument-keyed data caches, so the segment never goes blank while the first background lookup for a new view runs. Compact `expired` / `no key` outputs now receive the same last-good protection as emoji failures. On `Grok:expired`, the wrapper invokes official `grok models` once in the background and reruns cclimits; this exercises xAI's own `AuthManager`, rotating-refresh-token lock and atomic write-back without consuming inference credits. Added shell-level end-to-end tests with fake cclimits/Grok executables.
- **Actual periodic flicker root cause**: instrumentation showed the wrapper was stable (100/100 calls, 12–35ms, always 48–49 bytes), while the direct API refresh took ~0.93s only in the background. tmux 3.7b format tracing showed a short-lived `#()` job temporarily resolves to an empty string whenever tmux restarts it. Added `cclimits-tmux --watch`: one persistent process emits a complete cached line every 2s, so tmux retains the prior line between emissions. Verified one PID stayed alive across 12 status intervals and standalone watch output remained nonempty.
- **Files**: `lib/cclimits.py`, `tests/test_credentials.py`, `tests/test_usage.py`, `tests/test_output.py`, `tests/test_cli.py`, `tests/conftest.py`, `README.md`, `CLAUDE.md`, `package.json`, `memory-bank/deltas.md`, `memory-bank/progress.md`, `memory-bank/systemPatterns.md`, `memory-bank/activeContext.md`

## 2026-08-06: Claude & Codex OAuth Token Auto-Refresh with Write-Back

- **Problem**: nothing refreshes `~/.claude/.credentials.json` while Claude Code isn't running. Claude's access token lasts ~8h, so an overnight gap made every lookup 401 → `Token expired`. In the tmux status line that surfaces as a *frozen percentage*, not an error: `bin/cclimits-tmux` deliberately refuses to overwrite a good cached reading with a failing one, so it kept serving a 17-hour-old value with no staleness hint (observed: statusline stuck at `Claude: 10%/11%` while real usage was 65%).
- **Fix**: `ensure_claude_token()` / `ensure_codex_credentials()` redeem the stored refresh token when the access token has expired, and write the result back to the vendor's own credential file so the CLI picks it up too. Both are also called with `force=True` for a single retry when the usage API answers 401 (revoked token, clock skew, stale copy).
- **Claude specifics**: endpoint `platform.claude.com/v1/oauth/token`, public client id `9d1c250a-…` (both lifted from the Claude Code bundle), JSON body + `anthropic-beta: oauth-2025-04-20`. Expiry comes from `claudeAiOauth.expiresAt`. Anthropic **does** rotate the refresh token on every exchange — confirmed by a live forced refresh, which returned a different `refreshToken` while leaving `refreshTokenExpiresAt` untouched (so the unchanged expiry is *not* evidence of a stable token, as first assumed). Write-back is therefore mandatory here too.
- **Codex specifics**: endpoint `auth.openai.com/oauth/token`, client id taken from the user's own access-token JWT (`client_id` claim) with `app_EMoamEEZ73f0CkXaXp7hrann` as fallback, scope `openid profile email`. `auth.json` records no expiry, so it's read from the token's `exp` claim (~10d life). OpenAI **does** rotate the refresh token, so write-back is mandatory — `refresh_token`, `id_token`, the `account_id` re-derived from the new id_token, and an updated `last_refresh` all go back to disk.
- **Safety**: new `write_json_secure()` (atomic, temp created 0600 via `os.open`, never world-readable) now backs the Gemini write too; `credential_lock()` serializes refresh+write across cclimits processes via a `.lock` sibling with a 3s non-blocking timeout (a status line must not block), re-reading the file under the lock. Every non-token field is preserved. macOS Keychain creds stay read-only (no safe write path) — documented. Opt out with `CCLIMITS_NO_TOKEN_REFRESH=1`.
- **Interop lock (Claude)**: because rotation is real, a polite race isn't enough — `claude_refresh_lock()` acquires Claude Code's *own* guard, the proper-lockfile directory `<config-dir>/.oauth_refresh.lock` (found in the CLI bundle: `stale: 60000, update: 5000`, plus a legacy `<dir>.lock`). cclimits mkdir's the same directory, stands down if the CLI holds it, steals it once its mtime is 60s stale, and always rmdir's what it owns. Codex exposes no equivalent lock file (only an in-process mutex), so there it's cclimits-vs-cclimits only.
- **Test isolation bug found & fixed**: `test_oauth_expired` mocked only `http_get`, so the new 401 path reached the developer's **real** `~/.codex/auth.json` and created a lock file there. New autouse `isolated_credentials` fixture in `conftest.py` points `CLAUDE_CRED_PATHS` / `CODEX_AUTH_PATHS` at a temp dir for every test.
- **Verification**: both endpoints probed live with a deliberately invalid refresh token — Claude returns `400 invalid_grant`, Codex `401 token_expired`, i.e. request shape accepted, credential rejected. Then a real forced refresh against the live credential file: access token replaced, refresh token rotated and persisted, expiry advanced, `scopes`/`subscriptionType`/`rateLimitTier` intact, file still 0600, no leftover `.tmp`, and the new token returned HTTP 200 from the usage endpoint.
- **Tests**: 255 total (26 new) — `TestJwtClaims`, `TestWriteJsonSecure`, `TestEnsureClaudeToken` (incl. busy-lock fallback, CLI-lock stand-down, stale-lock steal), `TestEnsureCodexCredentials` in `tests/test_credentials.py`
- **Files**: `lib/cclimits.py`, `tests/test_credentials.py`, `tests/conftest.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-08-04: Compact Oneline Output for tmux

- Added `--compact` for narrow status lines. Its original behavior rounded percentages and omitted period labels; as of 2026-08-10 it instead uses ceiling, preserves period/reset labels, and removes pictorial icons.
- The tmux wrapper originally defaulted to Claude/Codex only; as of 2026-08-10 it also includes Grok and `--resets`.
- Added output and CLI regression tests and updated the README tmux defaults.
- Files: `lib/cclimits.py`, `bin/cclimits-tmux`, `tests/test_output.py`, `tests/test_cli.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-07-24: Z.AI Peak/Off-Peak Quota-Rate Indicator

- **Feature**: Z.AI's peak window (14:00–18:00 UTC+8 = 06:00–10:00 UTC) and quota multiplier are computed **client-side** by `zai_quota_rate(now=None)` — no API endpoint exposes them. GLM-5.2/5-Turbo burn 3× quota at peak, 2× off-peak (promo: 1× through `ZAI_OFFPEAK_PROMO_END = 2026-09-30`; constant must be dropped/updated after that).
- **Display**: detailed view adds `Quota Rate: ⚡ 3x peak — ends in Xh Ym` / `1x (promo) off-peak — peak in Xh Ym`; oneline appends ` ⚡3x` (` 3x` in `--noemoji`) **during peak only**; JSON gains `zai.quota_rate = {peak, multiplier, changes_in}`.
- **Why**: user hit 429s at 1% token usage — those are dynamic concurrency limits (tightest at peak, per docs.z.ai usage-policy), invisible in the quota API. The indicator at least flags when the 3× / tight-concurrency window is active. Peak = China afternoon = 02:00–06:00 US Eastern, so overnight agent runs are the exposed ones.
- **Resets follow-up**: `--resets` in `both` mode now appends Z.AI's monthly MCP reset as the second countdown (`↻3h28m/5d10h`, matching the tokens%/mcp% pair); single-window modes unchanged (token reset only).
- **Tests**: 226 total (7 new) — `TestZaiQuotaRate` (peak/off-peak/promo-end/boundaries, test_usage.py); peak line + oneline marker presence/absence + both-mode dual reset (test_output.py).
- **Files**: `lib/cclimits.py`, `tests/test_usage.py`, `tests/test_output.py`, `README.md`, `memory-bank/deltas.md`

## 2026-07-24: Z.AI TIME_LIMIT Relabeled as Monthly MCP-Tools Quota

- **Problem**: the Z.AI `TIME_LIMIT` bucket (e.g. 650/4,000) was labeled "Request Quota" under the 5h header, implying it was the 5h prompt quota. Live API inspection shows it's actually the **monthly** quota for MCP tools — `usageDetails` lists only `search-prime`/`web-reader`/`zread`, and `nextResetTime` is ~month-end, not 5h. Confirmed by Z.AI dev-pack FAQ: Web Search/Reader have a separate monthly quota (100–4,000 by tier); only the token pool is the 5h window.
- **Fix**: JSON key `request_quota` → `mcp_quota`, now also carrying `resets_in` (`Nd Nh`) and a `tools` per-tool usage breakdown from `usageDetails`. Detailed view prints "MCP Tools (monthly):" with reset countdown and per-tool lines. Oneline `both` mode unchanged in shape (`tokens%/mcp%`).
- **Breaking (JSON consumers)**: any consumer reading `zai.request_quota` must switch to `zai.mcp_quota`.
- **Tests**: 219 total (updated in place) — parser assert in test_usage.py; label/breakdown asserts + `TestZaiOnelineBoth` renamed keys in test_output.py.
- **Files**: `lib/cclimits.py`, `tests/test_usage.py`, `tests/test_output.py`, `memory-bank/deltas.md`

## 2026-07-21: --resets Flag Adds Reset Countdowns to Oneline (v1.4.0)

- **Feature**: new `--resets` flag (alias `--timeremaining`) appends a compact `↻` reset countdown to each provider in `--oneline` output, e.g. `Claude: 4.0%/19.0% ✅ ↻2h15m/3d17h` (`both` mode shows `5h-reset/7d-reset`). Off by default — without the flag, output is byte-identical to before.
- **Coverage**: Claude + Codex (per-window `resets_in`), Z.AI (`token_quota.resets_in`), Synthetic (`rolling_5h.next_tick_in` / `weekly_credits.next_regen_in`), Gemini (per-tier `resets_in`), Antigravity (earliest reset across models — see below). OpenRouter/Kimi are prepaid balances with nothing to reset — unchanged.
- **Antigravity earliest reset**: new `_earliest_antigravity_reset(models)` picks the soonest parseable `resetTime` ISO string across models (skips empty/garbage); stored as `summary.next_reset_in` so it flows into JSON, the oneline `↻` suffix, and a new `Next reset:` line in the detailed view.
- **Bonus fix**: `format_reset_time` never rolled hours into days — Claude's weekly reset rendered as `89h 13m`; now `3d 17h` everywhere (detailed + oneline).
- **Plumbing**: all `render_oneline` renderers take a 4th `show_resets=False` param; shared `_reset_suffix(*resets)` helper compacts strings (`"2h 15m"` → `↻2h15m`, filters `N/A`/missing); `print_oneline` gained `show_resets` kwarg.
- **Tests**: 219 total (9 new) — `TestOnelineResets` (6 cases incl. Antigravity, test_output.py), CLI flag + alias (test_cli.py), `_earliest_antigravity_reset` + summary equality update (test_usage.py).
- **Files**: `lib/cclimits.py`, `tests/test_output.py`, `tests/test_cli.py`, `tests/test_usage.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-07-16: Codex Windows Classified by Duration, Not Slot Position

- **Problem**: `get_codex_usage()` assumed `rate_limit.primary_window` = 5h and `secondary_window` = 7d by slot position. OpenAI does not guarantee that — weekly-only / reset accounts return a single window (often the **weekly** one) in the `primary_window` slot with `secondary_window: null` (see quotio#356, CodexBar). Result: `--oneline both` **dropped Codex entirely** (renderer required both slots filled) and the default view **mislabeled** the weekly number as `(5h)`.
- **Fix (parsing)**: iterate both raw windows and bucket each by its own `limit_window_seconds` — `<=86400` (≤24h) → session/5h bucket (`result["primary_window"]`), anything longer → weekly/7d bucket (`result["secondary_window"]`). Reset formatting follows the bucket (h/m vs d/h). Slot order no longer matters.
- **Fix (renderer)**: `_make_str_pct_renderer._r` now degrades gracefully — in `both` mode with only one window present it renders that single window; single-window modes fall back to the other window if the requested one is absent. A provider exposing only one window always shows up, correctly labeled `(5h)`/`(7d)`.
- **Effect**: Codex Pro account currently returns weekly-only → now shows `Codex: 6% (7d) ✅` in default, `both`, and `7d` modes (was: dropped in `both`, mislabeled `6% (5h)` in default). Claude/Plus accounts with both windows still render dual `X%/Y%`.
- **Tests**: 210 total (5 new) — `test_weekly_only_in_primary_slot`, `test_windows_classified_by_duration_not_slot` (test_usage.py); `TestOnelineSingleWindowDegradation` (3 cases, test_output.py)
- **Files**: `lib/cclimits.py`, `tests/test_usage.py`, `tests/test_output.py`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-07-12: Stale-Cache Fallback for Transient API Errors

- When a live fetch fails with a transient error (connection error, HTTP 5xx, generic "API error" / "Could not fetch usage") but the cache holds a previous good entry for that provider, the stale entry is served with a visible age marker instead of ❌
- **Rationale**: extends the v1.2.15 cache-merge principle ("a run that CAN'T check a provider shouldn't destroy known-good data") to display time — a 30-minute-old quota reading is more useful in a statusline than an error icon from a momentary API blip
- **Qualification rules** (which failures trigger fallback):
  - Transient (served stale): connection errors (`http_get` status 0 → "API error (0)"/"HTTP 0"), HTTP 5xx, "API error", "Could not fetch usage", generic exceptions
  - NOT transient (error shown as-is): `No credentials found` (🔑 config issue), `Token expired`/`token_status: "expired"` (⏰ actionable), `Invalid API key`/`Forbidden`/`Authentication failed` (user must act), any error string containing "401" or "403"
- **Good cached entry**: `status` of `ok` or `authenticated` (same notion as `merge_cache_data` implies)
- **Staleness cap**: `STALE_CACHE_MAX_AGE = 24 * 60 * 60` (24h) — entries older than this are not served; the error is shown instead
- **Labeling**: substituted entries annotated with `stale_age_seconds` (int) and `stale_fallback = True` (bool); oneline renders `(stale 32m)` suffix (yellow in `--noemoji` color mode); detailed output prints `💤 Stale fallback (last good: 32m ago)`; JSON output carries both annotation fields for scripted consumers
- **Merge-rule extension**: `merge_cache_data` now also preserves prior good entries when the new run hits a transient error (not just `NO_CREDS_ERROR`). Decision: transient errors are akin to "can't check" — the API was temporarily unreachable — so the same preservation principle applies. This keeps the cache the best known data across multiple consecutive blips; without it, the first blip would poison the cache and subsequent stale fallbacks would have nothing to serve
- **Where it hooks in**: after live fetches complete in `main()`, before output. Reads the stale cache BEFORE `write_cache` (to preserve original age for the marker), writes the cache (extended merge preserves good entries), then applies `apply_stale_fallback(results, cached_data, cached_age)` to replace transient errors with annotated stale entries
- **`read_cache` extension**: added optional `max_age` parameter — when provided, TTL is ignored and entries up to `max_age` seconds old are returned (for stale fallback reads); when `None` (default), behaves exactly as before
- **Both modes covered**: plain runs (no `--cached`) and `--cached` runs whose TTL missed — a TTL miss followed by a failed fetch is the exact statusline scenario that motivated v1.2.15
- **Opt-out**: `--no-stale-fallback` flag disables the feature; default is ON
- **New functions**: `_is_transient_error(data)`, `_is_good_cache_entry(data)`, `apply_stale_fallback(results, cached_data, cached_age, max_age)`
- **Tests**: 205 total (42 new) — `_is_transient_error` classification (13 cases), `apply_stale_fallback` substitution (9 cases), `read_cache` max_age (3 cases), merge transient preservation (2 cases), oneline stale marker (4 cases), detailed stale line (2 cases), CLI integration (9 cases: transient→stale, JSON annotation, no-creds/expired/401 not replaced, >24h cap, `--no-stale-fallback`, `--cached` TTL miss, detailed output)
- **Files**: `lib/cclimits.py`, `tests/test_utils.py`, `tests/test_output.py`, `tests/test_cli.py`, `memory-bank/deltas.md`

## 2026-07-12: Provider Registry Refactor

- Refactored per-provider duplication in `lib/cclimits.py` into a data-driven `PROVIDERS` registry (~93 lines saved, 2004 → 1911)
- **What was duplicated**: `print_oneline()` had 8 near-identical ~25-line provider blocks; `main()` had 8 hand-written argparse flags, 8 dispatch `if`-lines, 8 `print_section()` calls, and a hardcoded canonical-order tuple; argparse had 8 copy-pasted `--<provider>` flags
- **What the registry drives**: argparse flag creation, `requested` list, fetch dispatch (with gated/ungated credential semantics), canonical-order result collection, detailed `print_section` loop, and `print_oneline` iteration
- **Shared renderers**: `_fmt_both` (dual-window percent), `_fmt_single` (single-window percent with suffix), `_fmt_balance` (balance with threshold ladder) — Z.AI's integer percents / `request_quota` second value / `(5h)` suffix fallback and Synthetic's `weekly_credits.percent_used` handled via per-provider extractor lambdas, not by re-forking the renderer
- **Two renderer factories**: `_make_str_pct_renderer` (Claude/Codex string-based percents) and `_make_balance_renderer` (OpenRouter/Kimi balance with currency symbol)
- **Fail branch unified**: `fail_icon` (🔑 no-creds / ⏰ expired / ❌ error) applied in one place in the `print_oneline` loop, not per-provider
- **Test patching preserved**: fetch/credential functions stored as name strings, resolved via `globals()` at call time so `@patch('cclimits.get_X_usage')` still intercepts
- **Byte-identical output**: all 163 tests pass with zero assertion changes; live output diffs show only timestamp and real-time data differences
- **Extension point**: adding a provider now requires one `PROVIDERS` entry + one fetch function (+ a custom renderer if the shared factories don't fit) — no edits to `main()` or `print_oneline()` internals

**Files:** `lib/cclimits.py`, `memory-bank/systemPatterns.md`, `memory-bank/deltas.md`

## 2026-07-12: GitHub Actions CI + Automated npm Publishing

- Added `.github/workflows/ci.yml`: runs the 163-test pytest suite on push to main and pull requests across a Python 3.9/3.11/3.13 matrix with two HTTP-backend flavors — one with `requests` installed (full suite), one without (urllib fallback; `-k "not WithRequests"` skips the 9 tests that mock the requests library). Also runs a `node bin/cclimits.js --help` wrapper smoke test.
- Added `.github/workflows/publish.yml`: triggered by `v*` tags — runs the test suite, verifies the tag version matches `package.json`, then publishes to npm with `--access public` via Trusted Publishing (OIDC — npm's recommended CI/CD auth; no token secret, provenance automatic). Requires `id-token: write` permission and a Trusted Publisher configured on npmjs.com for the package.
- Added `requirements-dev.txt` (pytest, requests) for dev dependency tracking.
- Added CI status badge to `README.md`.
- Updated `CLAUDE.md` Publishing Workflow section to document both automated (tag-push) and manual paths.

**Files:** `.github/workflows/ci.yml`, `.github/workflows/publish.yml`, `requirements-dev.txt`, `README.md`, `CLAUDE.md`, `memory-bank/deltas.md`, `memory-bank/activeContext.md`

## 2026-07-12: Parallel Provider Fetching via ThreadPoolExecutor

- `main()` now builds a list of (provider_name, fetch_callable) pairs using the same dispatch logic, then submits them to a `concurrent.futures.ThreadPoolExecutor` (max_workers = number of selected providers) so a full run takes ~max(provider_latencies) instead of sum(provider_latencies)
- Credential discovery for the four gated providers (openrouter, kimi, antigravity, synthetic) still runs before submission in the main thread, preserving the check_all-conditional-fetch semantics and the module-level patch pattern used by tests
- Results are collected in canonical provider order (claude, codex, gemini, zai, openrouter, kimi, antigravity, synthetic) by iterating `future.result()` in that order — deterministic `--json` key order and `--oneline` output preserved
- A provider whose worker raises an unexpected exception is captured as `{"error": "..."}` for that provider only; one bad provider can no longer blank out the statusline
- Zero new dependencies: `ThreadPoolExecutor` is stdlib (Python 3.2+, well within the 3.9+ floor)
- New tests in `TestParallelFetch`: canonical ordering with all 8 providers, exception isolation (one provider raises, others succeed), concurrency timing (two providers each sleeping 0.3s finish < 0.55s)
- Tests: 163 passing (3 new; all 160 existing pass unchanged)

**Files:** `lib/cclimits.py`, `tests/test_cli.py`, `memory-bank/deltas.md`

## 2026-07-12: Cache-Bypass Fix for Last Four Providers

- `main()` dispatch lines for openrouter, kimi, antigravity, and synthetic were missing the `not skip_fetch` guard that the first four providers already had; on a `--cached` cache hit these four still ran credential discovery + live HTTP fetches and overwrote cached entries, defeating the cache (Antigravity alone can make 2+ round-trips + a token refresh)
- Added `not skip_fetch and` to all four dispatch lines, matching the existing pattern for claude/codex/gemini/zai
- Regression tests added in `TestCachedBypassFix`: cache hit asserts zero calls to all 8 usage functions and 4 credential-discovery functions; cache miss verifies explicit-flag-forces-fetch and check_all-conditional-fetch semantics; `--openrouter --cached` missing-from-cache refetch path verified
- Tests: 155 passing (5 new)

**Files:** `lib/cclimits.py`, `tests/test_cli.py`, `memory-bank/deltas.md`

## 2026-07-02: Expired Tokens Visible in Oneline

- Expired OAuth tokens no longer silently vanish from `--oneline`: entries with `token_status: "expired"` (Gemini/Codex 401 paths return these with no `error` key) or `error: "Token expired"` (Claude) now render as ⏰ (`expired` in yellow with `--noemoji`)
- All 8 provider blocks broadened to catch `token_status == "expired"`; `fail_icon()` picks 🔑 / ⏰ / ❌
- Found via cache inspection: gemini entry was `{token_status: expired, hint_refresh: ...}` — neither ok nor error, so oneline dropped it entirely
- README: added status-icon legend and updated `both` examples (Z.AI `tokens%/requests%`)
- Tests: 155 passing (4 new; 2 stale assertions updated: `error: "Token expired"` now ⏰ not ❌)

**Files:** `lib/cclimits.py`, `tests/test_output.py`, `README.md`, `memory-bank/deltas.md`

## 2026-07-02: Atomic Cache Writes + Z.AI Dual Value in Both Mode

- `write_cache()` writes to a `.json.tmp` sibling then `os.replace()` — concurrent runs (cron/statusline vs interactive) can no longer observe a half-written cache
- `--oneline both` now shows Z.AI as `tokens%/requests%` (e.g. `Z.AI: 1%/0%`), matching the dual-value style of Claude/Codex/Synthetic; falls back to `N% (5h)` when request quota is absent; `5h`/`7d` windows unchanged
- Tests: 151 passing (4 new)

**Files:** `lib/cclimits.py`, `tests/test_output.py`, `tests/test_utils.py`, `memory-bank/deltas.md`

## 2026-07-02: Cache Filter/Staleness + Z.AI Data Fixes

- Provider filters now honored on cache hits: `--zai --cached` used to print every cached provider; now subsets to the requested ones, and refetches if any requested provider is missing from cache
- Cached output is labeled with its age: oneline gets a `(cached 42s)` suffix, detailed header gets `(cached 42s ago)` — via `read_cache()` now returning `(data, age_seconds)` and new `format_cache_age()`
- Z.AI `token_quota` no longer emits fake `limit/used/remaining: 0` — the `/quota/limit` TOKENS_LIMIT entry only carries `percentage` + `nextResetTime` (verified against raw API); counts included only when the API provides them. Also captures plan `level` (e.g. "max") into `plan`, rendered by the generic 📊 Plan line
- Z.AI total fetch failure (both endpoints + auth fallback down) now returns `error: "Could not fetch usage"` instead of a dict with neither status nor error (which oneline silently dropped)
- Tests: 147 passing (11 new across test_cli/test_usage/test_utils/test_output)

**Files:** `lib/cclimits.py`, `tests/test_cli.py`, `tests/test_usage.py`, `tests/test_utils.py`, `tests/test_output.py`, `memory-bank/deltas.md`

## 2026-07-02: Cache Merge + Missing-Credentials Icon

- `write_cache()` now merges into the existing cache via new `merge_cache_data()`: a provider entry with `error: "No credentials found"` no longer overwrites a previous good entry, and partial runs (e.g. `--zai`) no longer clobber other providers' cached data
- Rationale: cache is shared across environments (cron/statusline vs interactive shell); a run missing `ZAI_API_KEY` was poisoning the cache, making `--oneline --cached` show `Z.AI: ❌` while a direct probe was healthy
- `--oneline` now renders missing credentials as 🔑 (`no key` in yellow with `--noemoji`) instead of ❌, distinguishing config issues from API outages; matched on the exact `NO_CREDS_ERROR = "No credentials found"` string all providers use
- Added tests: `TestMergeCacheData` (test_utils.py), `TestOnelineMissingCredentials` (test_output.py); suite now 136 passing

**Files:** `lib/cclimits.py`, `tests/test_utils.py`, `tests/test_output.py`, `memory-bank/deltas.md`

## 2026-06-27: Synthetic.new Provider

- Added Synthetic.new support via `--synthetic` (env: `SYNTHETIC_API_KEY` / `SYNTHETIC_KEY`)
- Hits `GET https://api.synthetic.new/v2/quotas` (Bearer auth) — `/quotas` requests don't count against the subscription
- Exposes all three primary buckets: `daily_subscription` (period requests), `rolling_5h` (5h token tick), `weekly_credits` (USD credits with regen tick)
- One-line mapping: `5h` → rolling 5h used %, `7d` → weekly credit used %, `both` → `5h%/7d%`
- Added timezone-aware `_format_resets_in()` helper (Python 3.9 fromisoformat-compatible) for ISO-8601 `Z` timestamps
- Updated detailed/oneline/JSON paths plus README, CLAUDE.md endpoints table, and credential discovery section

**Files:** `lib/cclimits.py`, `README.md`, `CLAUDE.md`, `memory-bank/deltas.md`

## 2026-06-26: Python 3.9+ Compatibility (PR #1)

- Merged PR #1 from @Elyter: added `from __future__ import annotations` to defer evaluation of PEP 604 `X | None` unions
- Bumped stated minimum from Python 3.10+ → 3.9+ across README, `bin/cclimits.js` error message, CLAUDE.md, and memory-bank files
- Verified no `match` statements remain in `lib/cclimits.py`, so the `__future__` import is sufficient for 3.9 support
- Released as 1.2.13

**Files:** `lib/cclimits.py`, `README.md`, `bin/cclimits.js`, `CLAUDE.md`, `memory-bank/projectbrief.md`, `memory-bank/techContext.md`

## 2026-06-15: Antigravity Oneline Usage Normalization

- Changed Antigravity compact output to display used percentage (`100 - min_remaining_pct`) instead of remaining percentage, matching Claude/Codex usage-oriented semantics
- Added oneline regression coverage and updated README examples
- Fixed full test-suite isolation for module patching, cache writes, urllib fallback tests, and minimal detailed-output fixtures

**Files:** `lib/cclimits.py`, `tests/conftest.py`, `tests/test_cli.py`, `tests/test_credentials.py`, `tests/test_http.py`, `tests/test_output.py`, `README.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-05-31: Antigravity Live Test + File-Based Credential Discovery

- Verified end-to-end against a real `agy` install — returned 20 models, project ID, free-tier
- Discovered the real credential file: `~/.gemini/antigravity-cli/antigravity-oauth-token` (nested `{"token": {...}}` shape, RFC3339 expiry)
- Replaced keyring-probing with file-based discovery (kept env-var fallback unchanged)
- Fixed `--oneline` status icon: now passes `100 - min_remaining_pct` so 100% remaining renders ✅, not ❌
- Closes #2

**Files:** `lib/cclimits.py`, `README.md`, `CLAUDE.md`, `memory-bank/deltas.md`

## 2026-05-30: Google Antigravity Provider (initial)

- Added Google Antigravity support via `--antigravity` with Cloud Code Assist `:loadCodeAssist` + `:fetchAvailableModels`
- Implemented keyring-first credential discovery with env fallback (`ANTIGRAVITY_REFRESH_TOKEN`, `ANTIGRAVITY_ACCESS_TOKEN`) — superseded by 2026-05-31 entry
- Normalizes per-model quota data into a tightest-first model list plus summary (`model_count`, min/avg remaining percentage)
- Updated detailed, one-line, and JSON output paths plus README and CLAUDE.md provider docs

**Files:** `lib/cclimits.py`, `README.md`, `CLAUDE.md`, `memory-bank/deltas.md`, `memory-bank/progress.md`

## 2026-02-07: Kimi K2 (Moonshot AI) Integration

- Added support for Kimi K2 (Moonshot AI) via `--kimi` flag
- Implemented `get_kimi_credentials` and `get_kimi_usage`
- Balance-based tracking (like OpenRouter) with USD/CNY currency support
- Updated documentation (README, CLAUDE.md)
- Integrated into all output modes (detailed, oneline, JSON)

**Files:** `lib/cclimits.py`, `README.md`, `CLAUDE.md`

## 2026-01-11: Provider Research + Implementation Prompts

- Completed research on 8+ AI coding providers (`research/ai-coding-providers.md`)
- Created 5 implementation prompts in `prompts/providers/`:
  - 011: GitHub Copilot (high feasibility - `gh` CLI)
  - 012: Cursor (medium - internal API discovery needed)
  - 013: Replit (high - GraphQL credits API)
  - 014: Windsurf/Codeium (medium - config discovery)
  - 015: Amazon Q (medium - AWS CLI research needed)
- Top candidates: Replit (clearest API), GitHub Copilot (largest user base)
- BYOK tools (Aider, Continue) already covered via existing provider keys

**Files:** `research/ai-coding-providers.md`, `prompts/providers/011-015*.md`

## 2026-01-11: Z.AI 5h + Gemini Token Persistence (v1.2.5-1.2.8)

- Added `(5h)` indicator to Z.AI quota in oneline output
- Updated verbose section header to "Z.AI (5h shared - GLM-4.x)"
- Z.AI quota is shared across GLM-4.7, GLM-4.6, GLM-4.5V, GLM-4.5, GLM-4.5-Air, and Visual Analysis
- Fixed Gemini OAuth token persistence with atomic writes (temp file + rename)
- Added `.npmignore` and fixed `package.json` to exclude `__pycache__` (package size: 64KB → 15KB)
- Updated README examples to reflect Z.AI 5h window

**Files:** `lib/cclimits.py`, `CLAUDE.md`, `README.md`, `package.json`, `.npmignore`

## 2026-01-10: Oneline Both Mode + Noemoji Flag (v1.2.3-1.2.4)

- Added `--oneline both` to show 5h/7d windows simultaneously
- Added `--noemoji` flag for color-coded percentages instead of emoji icons
- Useful for terminals without emoji support

**Files:** `lib/cclimits.py`

## 2026-01-01: Gemini Tiers Refactoring

- Grouped Gemini models by quota tier (3-Flash, Flash, Pro)
- Reduced display from 6 models to 3 tiers
- Each tier shows usage from first available model in quota bucket
- Status icons continue to work correctly across all tiers

**Files:** `lib/cclimits.py`

## 2026-01-01: Initial npm Release (v1.0.0)

- Published to npm as `cclimits`
- Added Node.js wrapper for npx support
- Moved Python script to `lib/cclimits.py`
- Created memory-bank documentation

**Files:** `package.json`, `bin/cclimits.js`, `lib/cclimits.py`

## 2026-01-01: Repository Created

- Extracted from daplug plugin (`rogers_ai_rules/plugins/daplug/skills/ai-usage`)
- Refactored Gemini OAuth to extract credentials from CLI installation
- Added comprehensive README with usage examples
- MIT license

**Files:** `lib/cclimits.py`, `README.md`, `LICENSE`
