"""v1.5.0 semantic embed endpoint tests (mocked Ollama + FAH).

Run on Dan: python3 tests/test_v150.py
Proves: input limits, no FAH pause when the model is unavailable,
gate pause + keep_alive=idle-window on embed, timer reset on repeat,
explicit unload only when loaded, truthful status wording.
"""
import os, sys, tempfile, json, urllib.request, urllib.error, threading, time
from pathlib import Path

tmp = tempfile.mkdtemp()
os.environ.update(INDEX_ROOTS=tmp, INDEX_FILE_ROOT=tmp,
                  INDEX_DB=os.path.join(tmp, "i.db"),
                  INDEX_STAGING=os.path.join(tmp, "staging"),
                  INDEX_GATE_STATE=os.path.join(tmp, "gate.json"),
                  INDEX_FAH_GATE="1", INDEX_AI_IDLE_SECONDS="300",
                  PORT="18518")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app
from http.server import ThreadingHTTPServer

# --- mocks -------------------------------------------------------------
calls = []
state = {"available": True, "loaded": False, "fah_paused": False}
def fake_ollama(path, payload=None, timeout=10):
    calls.append((path, payload))
    if path == "/api/tags":
        if not state["available"]:
            raise OSError("ollama down")
        return {"models": [{"name": "all-minilm:latest"}]}
    if path == "/api/ps":
        return {"models": [{"name": "all-minilm:latest"}] if state["loaded"] else []}
    if path == "/api/embed":
        state["loaded"] = True
        return {"embeddings": [[0.1, 0.2, 0.3]] * len(payload["input"])}
    if path == "/api/generate":
        assert payload["keep_alive"] == 0
        state["loaded"] = False
        return {"done": True}
    raise AssertionError(path)
app._ollama_json = fake_ollama
fah_calls = []
def fake_fahctl(*args, timeout=15):
    fah_calls.append(args)
    if args == ("pause",):
        state["fah_paused"] = True
    if args == ("fold",):
        state["fah_paused"] = False
    return ""
app._fahctl = fake_fahctl
app.fah_paused = lambda: state["fah_paused"]

app.init_db()
srv = ThreadingHTTPServer(("127.0.0.1", 18518), app.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:18518"

def post(body):
    req = urllib.request.Request(B + "/api/embed", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)

# limits
assert post({"texts": []})[0] == 400
assert post({"texts": ["x"] * 65})[0] == 400
assert post({"texts": ["x" * 501]})[0] == 400
assert post({"texts": ["  "]})[0] == 400
assert post({"nope": 1})[0] == 400

# model unavailable -> 503 and FAH never paused
state["available"] = False
code, j = post({"texts": ["music"]})
assert code == 503 and not j["ok"], (code, j)
assert fah_calls == [], fah_calls
state["available"] = True

# embed -> FAH paused once, keep_alive = 300s idle window, dim reported
code, j = post({"texts": ["music", "listen to songs"]})
assert code == 200 and j["ok"] and j["dim"] == 3 and j["count"] == 2, j
assert fah_calls == [("pause",)], fah_calls
embed_call = [c for c in calls if c[0] == "/api/embed"][-1]
assert embed_call[1]["keep_alive"] == "300s", embed_call
assert j["folding"]["paused_by_us"] is True and j["folding"]["model_loaded"] is True
assert "loads on demand" in j["folding"]["search"]
deadline1 = app._gate["deadline"]

# repeat within window: no second pause (no thrash), timer resets
time.sleep(1.1)
code, j = post({"text": "something relaxing"})
assert code == 200 and j["count"] == 1
assert fah_calls == [("pause",)], fah_calls
assert app._gate["deadline"] > deadline1 + 0.9, (deadline1, app._gate["deadline"])

# idle expiry path: unload only when loaded, then fold resumes
app.unload_ai_model()
assert state["loaded"] is False
n_gen = len([c for c in calls if c[0] == "/api/generate"])
app.unload_ai_model()  # already unloaded -> no second unload call
assert len([c for c in calls if c[0] == "/api/generate"]) == n_gen

# manual pause is never claimed/resumed by the gate
app._gate.update(paused_by_us=False, deadline=0)
state["fah_paused"] = True
fah_calls.clear()
code, j = post({"texts": ["music"]})
assert code == 200 and fah_calls == [], fah_calls
assert app._gate["paused_by_us"] is False

html = urllib.request.urlopen(B + "/").read().decode()
assert "no GPU model loaded yet" not in html
assert "semantic model loads on demand" in html
print("ALL PASS v1.5.0 embed/gate")
