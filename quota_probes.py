#!/usr/bin/env python3
"""Read-only live quota probe adapters for quota-router.

Uses only the Python standard library. Every adapter is strictly read-only:
- Never sends model prompts or inference requests.
- Never performs paid API calls.
- Never logs, prints, or returns secrets, tokens, or personal identifiers.
- Never invents numbers: when no real read-only quota source exists (or when a
  probe fails), returns remaining="unknown", status="unverified", and an
  explicit reason.

Output JSON document shape (for quota boards):
{
  "schema_version": 1,
  "checked_at": "<ISO-8601 timestamp>",
  "providers": [
    {
      "tool": "<engine name>",
      "remaining": "<verified quota summary or 'unknown'>",
      "reset": "<ISO-8601 timestamp or null>",
      "status": "verified" | "unverified",
      "checked_at": "<ISO-8601 timestamp>",
      "source": "<read-only source queried or 'none'>",
      "reason": "<explanation when unverified, or null>"
    }
  ]
}
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SECONDS = 10
DEFAULT_PROVIDERS = (
    "copilot",
    "fcc",
    "agy",
    "ember",
    "gemini",
    "antigravity-cloud",
)
COPILOT_INTERNAL_PATH = "/copilot_internal/user"
COPILOT_INTERNAL_URL = "https://api.github.com/copilot_internal/user"
NVIDIA_MODELS_URL = "https://integrate.api.nvidia.com/v1/models"

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:gh[opusr]|github_pat)_[A-Za-z0-9_]+\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]+\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)\b(authorization|api[-_]?key|access[-_]?token|token)\s*[:=]\s*\S+"),
        r"\1=[REDACTED]",
    ),
)

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)\b", re.IGNORECASE)


def iso_now(now_fn=None):
    """Return a timezone-aware ISO-8601 timestamp string."""
    now = now_fn() if now_fn is not None else datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.isoformat(timespec="seconds")


def sanitize_text(text, max_length=240):
    """Remove potential tokens/secrets and collapse whitespace for safe display."""
    cleaned = str(text or "")
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 3].rstrip() + "..."
    return cleaned


def _is_finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_valid_nonneg_number(value):
    return _is_finite_number(value) and value >= 0


def _is_valid_percent(value):
    return _is_finite_number(value) and 0 <= value <= 100


def _is_valid_fraction(value):
    return _is_finite_number(value) and 0 <= value <= 1


def _format_number(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return "{:.1f}".format(float(value)).rstrip("0").rstrip(".")


def _format_percent(value):
    return "{}%".format(_format_number(round(float(value), 1)))


def _parse_iso_timestamp(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed_date = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        return parsed_date, text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed, text


def _seconds_to_iso_reset(seconds, now_fn=None):
    if not _is_valid_nonneg_number(seconds):
        return None
    # Guard against absurd durations causing OverflowError.
    if seconds > 365 * 24 * 3600 * 10:
        return None
    now = now_fn() if now_fn is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        reset_dt = now.astimezone(timezone.utc) + timedelta(seconds=float(seconds))
    except OverflowError:
        return None
    return reset_dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_reset_value(value, now_fn=None):
    """Parse an ISO timestamp, epoch seconds, or duration string (e.g. '45s', '2m10s')."""
    if value is None or isinstance(value, bool):
        return None
    if _is_valid_nonneg_number(value):
        num = float(value)
        if num == 0:
            return None
        # Treat large numbers as Unix epoch timestamps; smaller ones as relative seconds.
        if num >= 1_000_000_000:
            try:
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
                return dt.isoformat(timespec="seconds").replace("+00:00", "Z")
            except (OverflowError, OSError, ValueError):
                return None
        return _seconds_to_iso_reset(num, now_fn=now_fn)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = _parse_iso_timestamp(text)
    if iso is not None:
        return iso[1]
    # Try plain numeric string.
    try:
        numeric = float(text)
        if math.isfinite(numeric) and numeric > 0:
            return _parse_reset_value(numeric, now_fn=now_fn)
    except ValueError:
        pass
    # Try compact duration strings like "12s", "1m30s", "500ms".
    matches = list(_DURATION_PART_RE.finditer(text))
    if matches:
        remainder = _DURATION_PART_RE.sub("", text).strip()
        if not remainder:
            multipliers = {
                "ms": 0.001,
                "s": 1.0,
                "m": 60.0,
                "h": 3600.0,
                "d": 86400.0,
            }
            total_seconds = sum(
                float(m.group(1)) * multipliers[m.group(2).lower()]
                for m in matches
            )
            return _seconds_to_iso_reset(total_seconds, now_fn=now_fn)
    return None


def make_probe_result(
    tool,
    remaining="unknown",
    reset=None,
    status="unverified",
    checked_at=None,
    source="none",
    reason=None,
    details=None,
    now_fn=None,
):
    """Build a normalized quota board record with strict invariants."""
    if status not in ("verified", "unverified"):
        raise ValueError("status must be 'verified' or 'unverified'")
    if remaining is None or remaining == "":
        remaining = "unknown"
    if remaining == "unknown":
        status = "unverified"
    if status == "unverified" and not reason:
        reason = "Quota could not be verified from a read-only source"
    record = {
        "tool": str(tool),
        "remaining": str(remaining),
        "reset": reset if (isinstance(reset, str) and reset.strip()) else None,
        "status": status,
        "checked_at": checked_at or iso_now(now_fn=now_fn),
        "source": str(source or "none"),
        "reason": sanitize_text(reason) if reason else None,
    }
    if details:
        record["details"] = details
    return record


def default_run_command(args, timeout=DEFAULT_TIMEOUT_SECONDS):
    """Run a read-only subprocess without shell=True and return (rc, stdout, stderr)."""
    completed = subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def default_http_get(url, headers=None, timeout=DEFAULT_TIMEOUT_SECONDS):
    """Perform a strictly read-only HTTP GET request. Returns (status, headers, body)."""
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return int(status), resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            body = ""
        return int(exc.code), resp_headers, body


# ---------------------------------------------------------------------------
# Provider 1: copilot (GitHub Copilot)
# ---------------------------------------------------------------------------

def parse_copilot_quota_response(payload, checked_at, source, now_fn=None):
    """Parse sanitized quota data from GitHub's /copilot_internal/user payload."""
    if not isinstance(payload, dict):
        return make_probe_result(
            "copilot",
            checked_at=checked_at,
            source=source,
            reason="Unexpected Copilot response format (expected JSON object)",
        )

    reset = (
        _parse_reset_value(payload.get("quota_reset_date_utc"), now_fn=now_fn)
        or _parse_reset_value(payload.get("quota_reset_date"), now_fn=now_fn)
        or _parse_reset_value(payload.get("limited_user_reset_date"), now_fn=now_fn)
    )

    details = {}
    if isinstance(payload.get("copilot_plan"), str) and payload["copilot_plan"]:
        details["plan"] = payload["copilot_plan"]
    if isinstance(payload.get("access_type_sku"), str) and payload["access_type_sku"]:
        details["sku"] = payload["access_type_sku"]

    snapshots = payload.get("quota_snapshots")
    if isinstance(snapshots, dict) and snapshots:
        buckets = {}
        limited_parts = []
        unlimited_names = []
        # Deterministic display order: prioritize premium_interactions first.
        ordered_keys = sorted(
            snapshots.keys(),
            key=lambda k: (0 if k == "premium_interactions" else 1, str(k)),
        )
        for bucket_name in ordered_keys:
            snap = snapshots.get(bucket_name)
            if not isinstance(snap, dict):
                continue
            unlimited = bool(snap.get("unlimited"))
            remaining = snap.get("remaining")
            if not _is_valid_nonneg_number(remaining):
                remaining = snap.get("quota_remaining")
            entitlement = snap.get("entitlement")
            percent = snap.get("percent_remaining")

            if unlimited:
                buckets[bucket_name] = {"unlimited": True}
                unlimited_names.append(bucket_name)
                continue

            entry = {"unlimited": False}
            has_numeric = False
            if _is_valid_nonneg_number(remaining):
                entry["remaining"] = (
                    int(remaining) if float(remaining).is_integer() else float(remaining)
                )
                has_numeric = True
            if _is_valid_nonneg_number(entitlement) and entitlement > 0:
                entry["entitlement"] = (
                    int(entitlement) if float(entitlement).is_integer() else float(entitlement)
                )
            if _is_valid_percent(percent):
                entry["percent_remaining"] = round(float(percent), 1)
                has_numeric = True
            elif "remaining" in entry and "entitlement" in entry and entry["entitlement"] > 0:
                computed = (entry["remaining"] / entry["entitlement"]) * 100.0
                if _is_valid_percent(computed):
                    entry["percent_remaining"] = round(computed, 1)

            if has_numeric:
                buckets[bucket_name] = entry
                if "remaining" in entry and "entitlement" in entry:
                    pct_suffix = (
                        " ({})".format(_format_percent(entry["percent_remaining"]))
                        if "percent_remaining" in entry
                        else ""
                    )
                    limited_parts.append(
                        "{}/{} {}{}".format(
                            _format_number(entry["remaining"]),
                            _format_number(entry["entitlement"]),
                            bucket_name,
                            pct_suffix,
                        )
                    )
                elif "percent_remaining" in entry:
                    limited_parts.append(
                        "{} {}".format(_format_percent(entry["percent_remaining"]), bucket_name)
                    )
                elif "remaining" in entry:
                    limited_parts.append(
                        "{} {}".format(_format_number(entry["remaining"]), bucket_name)
                    )

        if limited_parts:
            details["buckets"] = buckets
            return make_probe_result(
                "copilot",
                remaining=", ".join(limited_parts),
                reset=reset,
                status="verified",
                checked_at=checked_at,
                source=source,
                reason=None,
                details=details,
            )
        if unlimited_names:
            details["buckets"] = buckets
            return make_probe_result(
                "copilot",
                remaining="unlimited ({})".format(", ".join(unlimited_names)),
                reset=reset,
                status="verified",
                checked_at=checked_at,
                source=source,
                reason=None,
                details=details,
            )

    # Fallback for Copilot Free accounts exposing limited_user_quotas / monthly_quotas.
    limited_quotas = payload.get("limited_user_quotas")
    monthly_quotas = payload.get("monthly_quotas")
    if isinstance(limited_quotas, dict) and limited_quotas:
        buckets = {}
        parts = []
        for bucket_name in sorted(limited_quotas.keys()):
            rem = limited_quotas.get(bucket_name)
            if not _is_valid_nonneg_number(rem):
                continue
            ent = (
                monthly_quotas.get(bucket_name)
                if isinstance(monthly_quotas, dict)
                else None
            )
            entry = {
                "remaining": int(rem) if float(rem).is_integer() else float(rem),
                "unlimited": False,
            }
            if _is_valid_nonneg_number(ent) and ent > 0:
                entry["entitlement"] = int(ent) if float(ent).is_integer() else float(ent)
                pct = (entry["remaining"] / entry["entitlement"]) * 100.0
                if _is_valid_percent(pct):
                    entry["percent_remaining"] = round(pct, 1)
                parts.append(
                    "{}/{} {}".format(
                        _format_number(entry["remaining"]),
                        _format_number(entry["entitlement"]),
                        bucket_name,
                    )
                )
            else:
                parts.append("{} {}".format(_format_number(entry["remaining"]), bucket_name))
            buckets[bucket_name] = entry
        if parts:
            details["buckets"] = buckets
            return make_probe_result(
                "copilot",
                remaining=", ".join(parts),
                reset=reset,
                status="verified",
                checked_at=checked_at,
                source=source,
                reason=None,
                details=details,
            )

    return make_probe_result(
        "copilot",
        checked_at=checked_at,
        source=source,
        reason="Copilot endpoint returned no usable quota_snapshots or limited_user_quotas",
        details=details or None,
    )


def probe_copilot(
    *,
    run_command_fn=default_run_command,
    http_get_fn=default_http_get,
    which_fn=shutil.which,
    env=None,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    now_fn=None,
):
    """Read-only probe for GitHub Copilot quota via /copilot_internal/user.

    GitHub does not publish a public personal Copilot quota REST endpoint;
    this adapter reads GitHub's internal read-only GET /copilot_internal/user
    endpoint via an already-authenticated `gh` CLI (preferred) or a token in
    GITHUB_TOKEN/GH_TOKEN. Never runs model prompts and never logs tokens.
    """
    checked_at = iso_now(now_fn=now_fn)
    env_map = os.environ if env is None else env

    if which_fn("gh"):
        source = "gh api {}".format(COPILOT_INTERNAL_PATH)
        try:
            rc, stdout, stderr = run_command_fn(
                ["gh", "api", COPILOT_INTERNAL_PATH],
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="Timed out querying GitHub Copilot quota via gh CLI",
            )
        except OSError as exc:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="Failed to execute gh CLI: {}".format(exc),
            )
        if rc != 0:
            err_detail = sanitize_text(stderr or stdout) or "exit code {}".format(rc)
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="gh api {} failed: {}".format(COPILOT_INTERNAL_PATH, err_detail),
            )
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="Invalid JSON from {}: {}".format(source, exc.msg),
            )
        return parse_copilot_quota_response(payload, checked_at, source, now_fn=now_fn)

    token = env_map.get("GH_TOKEN") or env_map.get("GITHUB_TOKEN")
    if token:
        source = "GET {}".format(COPILOT_INTERNAL_URL)
        headers = {
            "Authorization": "Bearer {}".format(token),
            "Accept": "application/vnd.github+json",
            "User-Agent": "quota-router-probe/1.0",
        }
        try:
            status_code, _resp_headers, body = http_get_fn(
                COPILOT_INTERNAL_URL, headers=headers, timeout=timeout
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="Network error querying Copilot quota: {}".format(exc),
            )
        if status_code != 200:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="HTTP {} from Copilot quota endpoint".format(status_code),
            )
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            return make_probe_result(
                "copilot",
                checked_at=checked_at,
                source=source,
                reason="Invalid JSON from Copilot quota endpoint: {}".format(exc.msg),
            )
        return parse_copilot_quota_response(payload, checked_at, source, now_fn=now_fn)

    return make_probe_result(
        "copilot",
        checked_at=checked_at,
        source="none",
        reason=(
            "gh CLI is not installed and neither GH_TOKEN nor GITHUB_TOKEN is set; "
            "GitHub has no unauthenticated or public REST endpoint for personal Copilot quota"
        ),
    )


# ---------------------------------------------------------------------------
# Provider 2: agy (Google Antigravity CLI)
# ---------------------------------------------------------------------------

def parse_agy_usage_response(payload, checked_at, source="agy usage --json", now_fn=None):
    """Parse documented read-only quota fields from `agy usage --json` output."""
    if not isinstance(payload, dict):
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="Unexpected agy usage output (expected JSON object)",
        )

    raw_items = []
    if isinstance(payload.get("quota"), dict):
        for bucket_id, entry in payload["quota"].items():
            if isinstance(entry, dict):
                raw_items.append((str(bucket_id), entry))
    else:
        for list_key in ("buckets", "quotas", "limits", "models"):
            collection = payload.get(list_key)
            if isinstance(collection, list):
                for idx, entry in enumerate(collection):
                    if isinstance(entry, dict):
                        name = (
                            entry.get("id")
                            or entry.get("name")
                            or entry.get("model_group")
                            or entry.get("bucket")
                            or entry.get("window")
                            or "bucket-{}".format(idx + 1)
                        )
                        raw_items.append((str(name), entry))
                if raw_items:
                    break

    if not raw_items:
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="agy usage --json returned no quota buckets",
        )

    buckets = {}
    parts = []
    reset_candidates = []
    for bucket_name, entry in raw_items:
        if entry.get("disabled") is True:
            continue

        pct = None
        if _is_valid_fraction(entry.get("remaining_fraction")):
            pct = round(float(entry["remaining_fraction"]) * 100.0, 1)
        elif _is_valid_percent(entry.get("percent_remaining")):
            pct = round(float(entry["percent_remaining"]), 1)
        elif _is_valid_percent(entry.get("remaining_percent")):
            pct = round(float(entry["remaining_percent"]), 1)

        amount = entry.get("remaining_amount")
        if not _is_valid_nonneg_number(amount):
            amount = entry.get("remaining")
            if not _is_valid_nonneg_number(amount):
                amount = None

        if pct is None and amount is None:
            continue

        reset_iso = (
            _parse_reset_value(entry.get("reset_time"), now_fn=now_fn)
            or _parse_reset_value(entry.get("reset_at"), now_fn=now_fn)
            or _parse_reset_value(entry.get("reset"), now_fn=now_fn)
            or _seconds_to_iso_reset(entry.get("reset_in_seconds"), now_fn=now_fn)
        )

        bucket_info = {}
        if pct is not None:
            bucket_info["percent_remaining"] = pct
            parts.append("{}: {}".format(bucket_name, _format_percent(pct)))
        else:
            bucket_info["remaining_amount"] = (
                int(amount) if float(amount).is_integer() else float(amount)
            )
            parts.append("{}: {}".format(bucket_name, _format_number(amount)))
        if reset_iso:
            bucket_info["reset"] = reset_iso
            parsed_reset = _parse_iso_timestamp(reset_iso)
            if parsed_reset is not None:
                reset_candidates.append(parsed_reset)
        buckets[bucket_name] = bucket_info

    if not parts:
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="agy usage --json contained no active numeric quota entries",
        )

    earliest_reset = (
        min(reset_candidates, key=lambda pair: pair[0])[1]
        if reset_candidates
        else None
    )
    details = {"buckets": buckets}
    if isinstance(payload.get("plan_tier"), str) and payload["plan_tier"]:
        details["plan_tier"] = payload["plan_tier"]

    return make_probe_result(
        "agy",
        remaining=", ".join(parts),
        reset=earliest_reset,
        status="verified",
        checked_at=checked_at,
        source=source,
        reason=None,
        details=details,
    )


def probe_agy(
    *,
    run_command_fn=default_run_command,
    which_fn=shutil.which,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    now_fn=None,
):
    """Read-only probe for local Antigravity CLI via `agy usage --json`."""
    checked_at = iso_now(now_fn=now_fn)
    source = "agy usage --json"
    if not which_fn("agy"):
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source="none",
            reason="agy CLI is not installed on PATH; install and sign in to Antigravity CLI to query `agy usage --json`",
        )
    try:
        rc, stdout, stderr = run_command_fn(["agy", "usage", "--json"], timeout=timeout)
    except subprocess.TimeoutExpired:
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="Timed out running `agy usage --json`",
        )
    except OSError as exc:
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="Failed to execute agy CLI: {}".format(exc),
        )
    if rc != 0:
        err_detail = sanitize_text(stderr or stdout) or "exit code {}".format(rc)
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="`agy usage --json` failed: {}".format(err_detail),
        )
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return make_probe_result(
            "agy",
            checked_at=checked_at,
            source=source,
            reason="Invalid JSON from `agy usage --json`: {}".format(exc.msg),
        )
    return parse_agy_usage_response(payload, checked_at, source=source, now_fn=now_fn)


# ---------------------------------------------------------------------------
# Provider 3: fcc (NVIDIA NIM / build.nvidia.com, nemotron-3-ultra)
# ---------------------------------------------------------------------------

def _parse_header_nonneg_int(headers, name):
    raw = headers.get(name.lower())
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return int(val) if val.is_integer() else val


def probe_fcc(
    *,
    http_get_fn=default_http_get,
    env=None,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    now_fn=None,
):
    """Read-only probe for `fcc` (NVIDIA NIM / build.nvidia.com).

    NVIDIA retired build.nvidia.com credit balances in favor of per-model rate
    limits and does NOT expose a dedicated read-only remaining-quota endpoint.
    When NVIDIA_API_KEY is configured, this adapter sends a read-only catalog
    GET to /v1/models (never an inference call) and reports rate-limit headers
    only if the endpoint actually returns them; otherwise it honestly reports
    unknown/unverified.
    """
    checked_at = iso_now(now_fn=now_fn)
    env_map = os.environ if env is None else env
    api_key = env_map.get("NVIDIA_API_KEY")
    if not api_key:
        return make_probe_result(
            "fcc",
            checked_at=checked_at,
            source="none",
            reason=(
                "No real read-only quota source: NVIDIA NIM (build.nvidia.com) retired "
                "credit balances in favor of per-model rate limits without a quota API, "
                "and NVIDIA_API_KEY is not set"
            ),
        )

    base_url = env_map.get("NVIDIA_BASE_URL", "").strip().rstrip("/")
    url = "{}/models".format(base_url) if base_url else NVIDIA_MODELS_URL
    source = "GET {}".format(url)
    headers = {
        "Authorization": "Bearer {}".format(api_key),
        "Accept": "application/json",
        "User-Agent": "quota-router-probe/1.0",
    }
    try:
        status_code, resp_headers, _body = http_get_fn(
            url, headers=headers, timeout=timeout
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return make_probe_result(
            "fcc",
            checked_at=checked_at,
            source=source,
            reason="Network error probing NVIDIA NIM catalog: {}".format(exc),
        )

    lowered_headers = {str(k).lower(): v for k, v in (resp_headers or {}).items()}
    rem_req = _parse_header_nonneg_int(lowered_headers, "x-ratelimit-remaining-requests")
    lim_req = _parse_header_nonneg_int(lowered_headers, "x-ratelimit-limit-requests")
    rem_tok = _parse_header_nonneg_int(lowered_headers, "x-ratelimit-remaining-tokens")
    lim_tok = _parse_header_nonneg_int(lowered_headers, "x-ratelimit-limit-tokens")
    reset = (
        _parse_reset_value(lowered_headers.get("x-ratelimit-reset-requests"), now_fn=now_fn)
        or _parse_reset_value(lowered_headers.get("x-ratelimit-reset-tokens"), now_fn=now_fn)
        or _parse_reset_value(lowered_headers.get("retry-after"), now_fn=now_fn)
    )

    if status_code == 200 and (rem_req is not None or rem_tok is not None):
        parts = []
        details = {}
        if rem_req is not None:
            details["remaining_requests"] = rem_req
            if lim_req is not None and lim_req > 0:
                details["limit_requests"] = lim_req
                parts.append("{}/{} requests".format(_format_number(rem_req), _format_number(lim_req)))
            else:
                parts.append("{} requests".format(_format_number(rem_req)))
        if rem_tok is not None:
            details["remaining_tokens"] = rem_tok
            if lim_tok is not None and lim_tok > 0:
                details["limit_tokens"] = lim_tok
                parts.append("{}/{} tokens".format(_format_number(rem_tok), _format_number(lim_tok)))
            else:
                parts.append("{} tokens".format(_format_number(rem_tok)))
        return make_probe_result(
            "fcc",
            remaining=", ".join(parts),
            reset=reset,
            status="verified",
            checked_at=checked_at,
            source=source,
            reason=None,
            details=details,
        )

    if status_code == 200:
        return make_probe_result(
            "fcc",
            checked_at=checked_at,
            source=source,
            reason=(
                "NVIDIA NIM /v1/models responded 200 OK without x-ratelimit-* headers; "
                "NVIDIA NIM exposes no read-only remaining-quota endpoint"
            ),
        )

    return make_probe_result(
        "fcc",
        reset=reset if status_code == 429 else None,
        checked_at=checked_at,
        source=source,
        reason="NVIDIA NIM catalog probe returned HTTP {}".format(status_code),
    )


# ---------------------------------------------------------------------------
# Providers 4, 5, 6: No real read-only quota source (honest unknown adapters)
# ---------------------------------------------------------------------------

def probe_gemini(*, now_fn=None, **_kwargs):
    """Read-only adapter for `gemini` (Google AI Studio Free Tier / Gemini CLI).

    No real read-only quota source exists for free-tier Gemini usage:
    - The Gemini API (generativelanguage.googleapis.com) does not expose a
      read-only remaining-quota endpoint; /v1beta/models returns model metadata
      without quota counts.
    - Gemini CLI's /stats command is interactive-only and has no non-interactive
      read-only JSON quota command (headless `-p` runs a model turn and consumes
      quota).
    """
    return make_probe_result(
        "gemini",
        remaining="unknown",
        reset=None,
        status="unverified",
        checked_at=iso_now(now_fn=now_fn),
        source="none",
        reason=(
            "No real read-only quota source: Gemini API free tier exposes no "
            "remaining-quota endpoint and Gemini CLI has no non-interactive "
            "read-only quota command (check Google AI Studio or interactive /stats)"
        ),
    )


def probe_ember(*, now_fn=None, **_kwargs):
    """Read-only adapter for `ember`.

    No real read-only quota source or provider endpoint is configured for
    `ember` in this repository.
    """
    return make_probe_result(
        "ember",
        remaining="unknown",
        reset=None,
        status="unverified",
        checked_at=iso_now(now_fn=now_fn),
        source="none",
        reason=(
            "No real read-only quota source: ember has no public read-only "
            "remaining-quota API or configured endpoint in quota-router"
        ),
    )


def probe_antigravity_cloud(*, now_fn=None, **_kwargs):
    """Read-only adapter for `antigravity-cloud`.

    Antigravity Cloud does not expose a standalone public read-only HTTP quota
    API for remote sessions. Its weekly and five-hour rolling windows are part
    of the user's Antigravity plan (visible in Antigravity Settings > Usage, or
    locally via `agy usage --json` when signed into the same account). Local
    seed values in engines.json are configuration, not live-verified quota.
    """
    return make_probe_result(
        "antigravity-cloud",
        remaining="unknown",
        reset=None,
        status="unverified",
        checked_at=iso_now(now_fn=now_fn),
        source="none",
        reason=(
            "No standalone read-only quota API for Antigravity Cloud; check "
            "Antigravity Settings > Usage (or local `agy usage --json` for the "
            "shared Antigravity plan). Local engines.json windows are not live-verified"
        ),
    )


ADAPTERS = {
    "copilot": probe_copilot,
    "fcc": probe_fcc,
    "agy": probe_agy,
    "ember": probe_ember,
    "gemini": probe_gemini,
    "antigravity-cloud": probe_antigravity_cloud,
}


def probe_provider(
    tool,
    *,
    run_command_fn=default_run_command,
    http_get_fn=default_http_get,
    which_fn=shutil.which,
    env=None,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    now_fn=None,
):
    """Run the read-only quota adapter for a single provider name."""
    adapter = ADAPTERS.get(tool)
    if adapter is None:
        return make_probe_result(
            tool,
            remaining="unknown",
            reset=None,
            status="unverified",
            checked_at=iso_now(now_fn=now_fn),
            source="none",
            reason="No read-only quota probe adapter configured for engine '{}'".format(tool),
        )
    if tool == "copilot":
        return adapter(
            run_command_fn=run_command_fn,
            http_get_fn=http_get_fn,
            which_fn=which_fn,
            env=env,
            timeout=timeout,
            now_fn=now_fn,
        )
    if tool == "agy":
        return adapter(
            run_command_fn=run_command_fn,
            which_fn=which_fn,
            timeout=timeout,
            now_fn=now_fn,
        )
    if tool == "fcc":
        return adapter(
            http_get_fn=http_get_fn,
            env=env,
            timeout=timeout,
            now_fn=now_fn,
        )
    return adapter(now_fn=now_fn)


def probe_all(
    providers=None,
    *,
    run_command_fn=default_run_command,
    http_get_fn=default_http_get,
    which_fn=shutil.which,
    env=None,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    now_fn=None,
):
    """Run read-only probes for all configured providers and return one JSON document."""
    provider_list = list(DEFAULT_PROVIDERS) if providers is None else list(providers)
    checked_at = iso_now(now_fn=now_fn)
    results = [
        probe_provider(
            tool,
            run_command_fn=run_command_fn,
            http_get_fn=http_get_fn,
            which_fn=which_fn,
            env=env,
            timeout=timeout,
            now_fn=now_fn,
        )
        for tool in provider_list
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "checked_at": checked_at,
        "providers": results,
    }


def write_probe_report(report, output_path):
    """Write the quota board JSON document atomically."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run read-only live quota probes for quota-router providers."
    )
    parser.add_argument(
        "--engine",
        action="append",
        dest="engines",
        help="Specific provider to probe (repeatable; defaults to all configured providers)",
    )
    parser.add_argument(
        "--out",
        help="Optional output path to write the quota board JSON document",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-provider timeout in seconds (default: {})".format(DEFAULT_TIMEOUT_SECONDS),
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("quota-probes: --timeout must be a positive finite number", file=sys.stderr)
        return 2
    report = probe_all(providers=args.engines, timeout=args.timeout)
    if args.out:
        write_probe_report(report, args.out)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
