#!/usr/bin/env python3
"""Fail-safe for the AI-activity folding gate (v1.2.0, Dec 21 2026).

Runs every minute from ai-file-indexer-fah-failsafe.timer. If the indexer
paused FAH folding for an AI query and the 5-minute idle deadline has
passed, resume folding — even if the indexer process itself is dead.
Only ever resumes a pause the indexer recorded as its own; a manual
Andrew pause is never touched.
"""
import json, subprocess, time
from pathlib import Path

STATE = Path(__file__).parent / "fah-gate-state.json"

try:
    saved = json.loads(STATE.read_text(encoding="utf-8"))
except Exception:
    saved = {}

if saved.get("paused_by_us") and time.time() >= saved.get("deadline", 0):
    subprocess.run(["fahctl", "fold"], capture_output=True, timeout=15)
    STATE.write_text(json.dumps({"paused_by_us": False, "deadline": 0}),
                     encoding="utf-8")
    print("fah failsafe: idle deadline passed, folding resumed")
else:
    print("fah failsafe: nothing to resume")
