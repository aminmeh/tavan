"""Start-up smoke test: is the running app healthy and does every page/API answer?

Usage:
    python scripts/smoke_test.py [--base-url http://127.0.0.1:8000] [--report logs/smoke_report.txt]

Standard library only, read-only (GET requests; nothing is changed or traded).
Waits until /api/health answers, then checks every page and JSON endpoint of the
single-page app. Prints a table, writes it to --report, exits 0 when everything
passed and 1 otherwise. Docker Compose runs it automatically after start-up.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

TIMEOUT = 60


def _get(url: str) -> tuple[int, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "fund-monitor-smoke"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return res.status, res.headers.get("Content-Type", ""), res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", exc.read().decode("utf-8", "replace")


def wait_for_health(base: str, seconds: int) -> dict[str, Any] | None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _, body = _get(base + "/api/health")
            if status == 200:
                return json.loads(body)
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(2)
    return None


def _json(body: str) -> Any:
    return json.loads(body)


def _has(*keys: str) -> Callable[[Any], str | None]:
    def check(data: Any) -> str | None:
        item = data[0] if isinstance(data, list) and data else data
        if isinstance(data, list) and not data:
            return None
        missing = [k for k in keys if not isinstance(item, dict) or k not in item]
        return f"missing keys {missing}" if missing else None
    return check


def run(base: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []

    def check(name: str, path: str, *, ok: tuple[int, ...] = (200,), html: str | None = None,
              validate: Callable[[Any], str | None] | None = None) -> Any:
        t0 = time.perf_counter()
        try:
            status, ctype, body = _get(base + path)
        except Exception as exc:  # noqa: BLE001 - report every failure
            results.append({"name": name, "path": path, "ok": False, "status": "-", "ms": 0, "note": str(exc)})
            return None
        ms = int((time.perf_counter() - t0) * 1000)
        note, data = "", None
        passed = status in ok
        if passed and html is not None and html not in body:
            passed, note = False, f"page text {html!r} not found"
        if passed and "json" in ctype and status == 200:
            try:
                data = _json(body)
                if validate:
                    problem = validate(data)
                    if problem:
                        passed, note = False, problem
            except ValueError as exc:
                passed, note = False, f"invalid JSON: {exc}"
        if status >= 500:
            note = note or body[:200]
        if status == 404 and 404 in ok:
            note = note or "no data yet (allowed)"
        results.append({"name": name, "path": path, "ok": passed, "status": status, "ms": ms, "note": note})
        return data

    check("single page", "/", html="پایش صندوق‌های اهرمی")
    for tab in ("داشبورد روزانه", "تابلوی زنده", "معامله آزمایشی", "مهارت‌ها", "تنظیمات هوش مصنوعی"):
        check(f"tab: {tab}", "/", html=tab)
    check("static app.js", "/static/app.js")
    check("static style.css", "/static/style.css")
    check("static chart.js", "/static/chart.js")
    check("old /live redirects", "/live", html="پایش صندوق")
    check("old /agent redirects", "/agent", html="PAPER")
    check("health", "/api/health", validate=_has("status", "funds", "schedulers"))
    check("meta", "/api/meta", validate=_has("today_jalali"))
    funds = check("funds", "/api/funds", validate=_has("symbol", "label", "verdict")) or []
    check("funds manage", "/api/funds/manage", validate=_has("symbol", "active"))
    check("flow ranking", "/api/flow")
    check("alerts", "/api/alerts")
    check("refresh status", "/api/refresh/status", validate=_has("running"))
    check("trading days", "/api/calendar/trading-days?limit=10")
    check("live board", "/api/live", validate=_has("market_state", "rows"))
    check("live stream (one event)", "/api/live/stream?once=1")
    check("live settings", "/api/live/settings", validate=_has("interval_minutes"))
    check("agent settings", "/api/agent/settings", validate=_has("mode", "model"))
    check("agent status", "/api/agent/status", validate=_has("cash", "equity", "decisions"))
    check("agent wallet", "/api/agent/wallet", validate=_has("cash", "transactions"))
    check("agent decisions", "/api/agent/decisions")
    check("agent reports", "/api/agent/reports")
    skills = check("skills (all in one place)", "/api/skills", validate=_has("name", "scope", "enabled")) or []
    if isinstance(skills, list) and skills and not any(s.get("locked") for s in skills):
        results.append({"name": "market-rules skill present", "path": "/api/skills", "ok": False,
                        "status": 200, "ms": 0, "note": "tse-market-rules not found"})
    for fund in (funds if isinstance(funds, list) else [])[:20]:
        sym = urllib.parse.quote(str(fund.get("symbol", "")))
        check(f"fund detail {fund.get('symbol')}", f"/api/funds/{sym}", validate=_has("history", "stops"))
        check(f"live detail {fund.get('symbol')}", f"/api/live/{sym}", ok=(200, 404))
    return results


def render(results: list[dict[str, Any]], health: dict[str, Any] | None, base: str) -> str:
    passed = sum(1 for r in results if r["ok"])
    lines = [
        f"fund_monitor smoke test — {dt.datetime.now().isoformat(timespec='seconds')} — {base}",
        f"health: {json.dumps(health, ensure_ascii=False) if health else 'NOT REACHABLE'}",
        "",
        f"{'result':<6} {'status':<6} {'ms':>6}  {'check':<34} path / note",
    ]
    for r in results:
        mark = "PASS" if r["ok"] else "FAIL"
        note = f"  ({r['note']})" if r["note"] else ""
        lines.append(f"{mark:<6} {str(r['status']):<6} {r['ms']:>6}  {r['name']:<34} {r['path']}{note}")
    lines += ["", f"TOTAL: {passed}/{len(results)} passed — {'OK' if passed == len(results) else 'FAILED'}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fund_monitor start-up smoke test")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--report", default=None, help="also write the report to this file")
    ap.add_argument("--wait", type=int, default=120, help="seconds to wait for /api/health")
    args = ap.parse_args(argv)
    base = args.base_url.rstrip("/")

    health = wait_for_health(base, args.wait)
    results = run(base) if health else []
    if not health:
        results.append({"name": "health", "path": "/api/health", "ok": False, "status": "-", "ms": 0,
                        "note": f"app not reachable within {args.wait}s"})
    report = render(results, health, base)
    print(report)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report + "\n", encoding="utf-8")
    return 0 if results and all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
