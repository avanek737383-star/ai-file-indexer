#!/usr/bin/env python3
"""Fail-safe for the AI-activity folding gate (v1.2.0, Dec 21 2026).

Runs every minute from ai-file-indexer-fah-failsafe.timer. If the indexer
paused FAH folding for an AI query and the 5-minute idle deadline has
passed, unload the all-minilm embed model (v1.5.0) and resume folding —
even if the indexer process itself is dead. (Ollama keep_alive expiry is
the second backstop for the unload.)
Only ever resumes a pause the indexer recorded as its own; a manual
Andrew pause is never touched.
"""
import json, os, subprocess, time, urllib.request
from pathlib import Path

STATE = Path(__file__).parent / "fah-gate-state.json"

try:
    saved = json.loads(STATE.read_text(encoding="utf-8"))
except Exception:
    saved = {}

def unload_model():
    model = os.environ.get("INDEX_EMBED_MODEL", "all-minilm")
    base = os.environ.get("INDEX_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    try:
        with urllib.request.urlopen(base + "/api/ps", timeout=3) as r:
            ps = json.loads(r.read().decode())
        if not any(str(m.get("name", "")).split(":")[0] == model.split(":")[0]
                   for m in ps.get("models", [])):
            return
        req = urllib.request.Request(
            base + "/api/generate",
            data=json.dumps({"model": model, "prompt": "",
                             "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
        print(f"fah failsafe: {model} unloaded")
    except Exception as e:
        print(f"fah failsafe: model unload skipped ({e})")

if saved.get("paused_by_us") and time.time() >= saved.get("deadline", 0):
    unload_model()
    subprocess.run(["fahctl", "fold"], capture_output=True, timeout=15)
    STATE.write_text(json.dumps({"paused_by_us": False, "deadline": 0}),
                     encoding="utf-8")
    print("fah failsafe: idle deadline passed, folding resumed")
else:
    print("fah failsafe: nothing to resume")
