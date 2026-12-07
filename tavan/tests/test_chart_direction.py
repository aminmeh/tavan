"""The price chart runs left to right in the RTL page: newest bar on the right, and the last
date label is the latest date (rendered in a real browser; skipped without node/playwright)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "src" / "fund_monitor" / "web" / "static" / "chart.js"


def _node_playwright() -> bool:
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, timeout=30)
    return probe.returncode == 0


@pytest.mark.skipif(not _node_playwright(), reason="node + playwright not available")
def test_newest_bar_is_on_the_right_and_last_label_is_latest_date():
    res = subprocess.run(["node", str(ROOT / "tests" / "js" / "chart_check.js"), str(CHART)],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["last"] > out["first"]
    labels = sorted(out["labels"], key=lambda lab: lab["x"])
    assert labels[-1]["text"] == out["lastDate"]          # rightmost label = latest date
    assert labels[0]["text"] == "D000"


def test_chart_container_is_forced_ltr():
    html = (ROOT / "src" / "fund_monitor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert '<div class="chart-box" dir="ltr"><canvas id="priceChart" class="chart" dir="ltr">' in html
    js = CHART.read_text(encoding="utf-8")
    assert "this.w - (i + 0.5) * step" not in js            # the old mirrored mapping
