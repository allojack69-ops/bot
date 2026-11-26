#!/usr/bin/env python3
"""Collect first-party Threads account and post insights.

Secrets are read only from the environment. The script never prints request URLs
or access tokens. Output is written to ./output for GitHub Actions artifacts.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE = os.getenv("THREADS_API_BASE", "https://graph.threads.com").rstrip("/")
VERSION = os.getenv("THREADS_API_VERSION", "v1.0")
TOKEN = os.getenv("THREADS_ACCESS_TOKEN", "").strip()
DAYS = max(1, min(int(os.getenv("THREADS_DAYS", "90")), 365))
OUT = Path(os.getenv("THREADS_OUTPUT_DIR", "output"))
TIMEOUT = 30
POST_FIELDS = ",".join([
    "id", "media_product_type", "media_type", "permalink", "username",
    "text", "topic_tag", "timestamp", "shortcode", "is_quote_post",
    "link_attachment_url",
])
POST_METRICS = "views,likes,replies,reposts,quotes,shares"
ACCOUNT_METRICS = "views,likes,replies,reposts,quotes,clicks"


class APIError(RuntimeError):
    pass


def api_get(path: str, **params: Any) -> dict[str, Any]:
    url = f"{BASE}/{VERSION}/{path.lstrip('/')}"
    try:
        response = requests.get(
            url, params={**params, "access_token": TOKEN}, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        raise APIError(f"Network error ({type(exc).__name__}); request details redacted.") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not response.ok or (isinstance(body, dict) and body.get("error")):
        err = body.get("error", {}) if isinstance(body, dict) else {}
        raise APIError(
            f"HTTP {response.status_code}; API code={err.get('code', 'n/a')}; "
            f"subcode={err.get('error_subcode', 'n/a')}; "
            f"message={err.get('message', 'non-JSON error response')}"
        )
    if not isinstance(body, dict):
        raise APIError("Unexpected API response shape (expected JSON object)")
    return body


def paged_get(path: str, **params: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = dict(params)
        query["limit"] = 100
        if cursor:
            query["after"] = cursor
        page = api_get(path, **query)
        data = page.get("data", [])
        if not isinstance(data, list):
            raise APIError(f"Unexpected data shape from {path}")
        rows.extend(item for item in data if isinstance(item, dict))
        cursor = (page.get("paging") or {}).get("cursors", {}).get("after")
        if not cursor or not data:
            break
    return rows


def scrub_secrets(value: Any) -> Any:
    """Remove API pagination URLs and redact credential fields recursively."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            key_lower = str(key).lower()
            # Pagination URLs are not needed for analysis and may embed tokens.
            if key_lower == "paging":
                continue
            if key_lower in {"access_token", "appsecret_proof"}:
                cleaned[key] = "[REDACTED]"
            else:
                cleaned[key] = scrub_secrets(item)
        return cleaned
    if isinstance(value, list):
        return [scrub_secrets(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r"(?i)([?&]access_token=)[^&\s\"']+", r"\1[REDACTED]", value)
        value = re.sub(r"(?i)([?&]appsecret_proof=)[^&\s\"']+", r"\1[REDACTED]", value)
        return value
    return value


def write_json(path: Path, value: Any) -> None:
    safe_value = scrub_secrets(value)
    path.write_text(json.dumps(safe_value, ensure_ascii=False, indent=2), encoding="utf-8")


def metric_value(item: dict[str, Any]) -> Any:
    if "total_value" in item:
        return item["total_value"].get("value")
    values = item.get("values") or []
    if values:
        return values[0].get("value")
    return None


def main() -> int:
    if not TOKEN:
        print("ERROR: missing THREADS_ACCESS_TOKEN GitHub Actions secret.", file=sys.stderr)
        return 2

    OUT.mkdir(parents=True, exist_ok=True)
    today = date.today()
    start = today - timedelta(days=DAYS - 1)
    since, until = start.isoformat(), today.isoformat()
    collected_at = datetime.now(timezone.utc).isoformat()

    print(f"Collecting own Threads insights for {since} through {until} ({DAYS} days).")
    me = api_get("me", fields="id,username")
    user_id = me.get("id")
    if not user_id:
        raise APIError("Could not resolve Threads user ID from /me.")
    print(f"Authenticated profile: @{me.get('username', 'unknown')} (ID resolved).")

    posts = paged_get(
        f"{user_id}/threads",
        fields=POST_FIELDS,
        since=since,
        until=until,
    )
    print(f"Retrieved {len(posts)} own posts.")

    account = api_get(
        f"{user_id}/threads_insights",
        metric=ACCOUNT_METRICS,
        since=since,
        until=until,
    )
    # These two metrics do not support a date range according to Meta's docs.
    followers = api_get(f"{user_id}/threads_insights", metric="followers_count")

    post_results: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for index, post in enumerate(posts, start=1):
        post_id = post.get("id")
        if not post_id:
            continue
        try:
            insight = api_get(f"{post_id}/insights", metric=POST_METRICS)
            metrics = {
                item.get("name"): metric_value(item)
                for item in insight.get("data", [])
                if isinstance(item, dict) and item.get("name")
            }
            post_results.append({
                **post,
                "collected_at": collected_at,
                "insights": metrics,
            })
        except APIError as exc:
            failures.append({"post_id": str(post_id), "error": str(exc)})
            post_results.append({
                **post, "collected_at": collected_at, "insights": {},
                "insights_error": str(exc),
            })
        if index % 10 == 0:
            print(f"Checked insights for {index}/{len(posts)} posts.")

    write_json(OUT / "profile.json", me)
    write_json(OUT / "account_insights.json", account)
    write_json(OUT / "followers_snapshot.json", followers)
    write_json(OUT / "posts.json", post_results)
    write_json(OUT / "collection_errors.json", failures)

    # Flat CSV makes the output easy to open in Excel/Sheets.
    post_columns = [
        "id", "timestamp", "username", "media_type", "topic_tag", "text",
        "permalink", "is_quote_post", "link_attachment_url", "collected_at",
        "views", "likes", "replies", "reposts", "quotes", "shares",
        "insights_error",
    ]
    with (OUT / "posts.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=post_columns)
        writer.writeheader()
        for post in post_results:
            row = {key: post.get(key) for key in post_columns}
            row.update(post.get("insights", {}))
            writer.writerow(row)

    account_rows = []
    for item in account.get("data", []):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if "values" in item:
            for value in item.get("values") or []:
                account_rows.append({
                    "metric": name, "value": value.get("value"),
                    "end_time": value.get("end_time"),
                })
        elif "total_value" in item:
            account_rows.append({
                "metric": name, "value": item["total_value"].get("value"),
                "end_time": "",
            })
        elif "link_total_values" in item:
            for value in item.get("link_total_values") or []:
                account_rows.append({
                    "metric": name, "value": value.get("value"),
                    "end_time": "", "link_url": value.get("link_url"),
                })
    with (OUT / "account_insights.csv").open("w", newline="", encoding="utf-8-sig") as file:
        fields = ["metric", "value", "end_time", "link_url"]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(account_rows)

    summary = {
        "collected_at": collected_at,
        "username": me.get("username"),
        "user_id": user_id,
        "range": {"since": since, "until": until, "days": DAYS},
        "posts_found": len(posts),
        "posts_with_insights": sum(bool(p.get("insights")) for p in post_results),
        "post_insight_errors": len(failures),
        "account_metrics_returned": [x.get("name") for x in account.get("data", []) if isinstance(x, dict)],
        "followers_snapshot": followers,
        "limitations": [
            "Post insights are lifetime totals at collection time; historical daily post-level views cannot be reconstructed retroactively.",
            "Daily snapshots from this run onward are needed to calculate post view velocity.",
            "Meta marks post views and shares as in development; missing metrics are not treated as zero.",
            "Account views are profile views, not total post views.",
        ],
    }
    write_json(OUT / "summary.json", summary)
    print(json.dumps({
        "posts_found": len(posts),
        "posts_with_insights": summary["posts_with_insights"],
        "post_insight_errors": len(failures),
        "output_dir": str(OUT),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except APIError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print(
            "Verify threads_basic and threads_manage_insights permissions, "
            "token validity, and that the token belongs to the intended profile.",
            file=sys.stderr,
        )
        raise SystemExit(1)
