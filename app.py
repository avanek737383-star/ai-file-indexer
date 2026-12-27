#!/usr/bin/env python3
"""AI File Indexer — metadata index + search/download + upload auto-sort gate.
Stdlib only. Canonical instance: Dan PC (fedora), indexing the ONEFIVE/ONETB
SMB mounts at /mnt/onefive + /mnt/onetb, SQLite FTS5 database. Served over
Tailscale Serve HTTPS (fedora.taile72a68.ts.net:8517). Nightly 3:30 AM ET
systemd user timer rescans + prunes vanished files (v1.1.0, Dec 21 2026).
Uploads land in staging; classifier proposes a numbered folder; nothing is
filed until the user clicks OK or picks a folder manually (confirmation gate).
v1.5.1 (Dec 27 2026): Aero app-ification layout only — in-app name header
removed (Aero title bar names the app), window-filling two-column desktop
grid (search/results + upload) with multi-column results that scroll
inside the panel, single column on phone, and the phone search input no
longer overflows the right edge. No function/data changes.
v1.5.0 (Dec 26 2026): shared semantic embedding endpoint POST /api/embed
backed by local Ollama all-minilm (384-dim, ~74 MB VRAM) for the Service
Launcher's meaning-based search. The Dec 21 folding gate now does the full
dance Andrew described: an embed request pauses Dan's FAH GPU folding
(only if folding was running; a manual pause is never claimed or resumed),
the model loads on demand with keep_alive = the 5-minute idle window, every
request resets that timer, and at idle expiry the model is explicitly
unloaded before folding resumes. No model is loaded at startup or by file
search; file search itself stays FTS5 keyword on CPU. Input limits:
<=64 texts, <=500 chars each, <=64 KB body. Ollama is localhost-only; the
endpoint inherits this app's tailnet-only exposure.
v1.4.0 (Dec 22 2026): classify-before-upload — filename proposal shown and
confirmed before any bytes move, then XHR upload with real percent/MB/
speed/ETA progress streamed to disk; upload activity holds the folding
idle timer (no countdown mid-upload, stable status); search/index scope
is ONETB only (ONEFIVE no longer searched), uploads file to ONETB.
v1.3.4 (Dec 22 2026): match confidence is a large percent immediately
left of the download button (same visual weight as the button), removed
from the small metadata line; folding status wording is truthful —
paused for search, keyword (CPU), no GPU model loaded yet.
v1.3.3 (Dec 22 2026): download is a classic download-icon button at the
right of each result (the light-blue text link was unreadable in light
mode); primary copy/download is ONETB, one ONETB location + size shown;
auto light/dark via prefers-color-scheme with contrast-checked text,
links, muted text, inputs and the download button in both themes.
v1.3.2 (Dec 22 2026): results show one file + download only — copy-count/
locations expandable UI removed per Andrew (redundancy stays behind the
scenes); keyword-search hint line under the search box removed.
v1.3.1 (Dec 22 2026): Enter searches; phrase queries with no exact AND match
fall back to ranked partial (OR) matches instead of "No matches"; keyword-
search honesty hint under the search box (semantic search is the next phase).
v1.3.0 (Dec 22 2026): search results dedupe by file identity (name+size) across
drives/paths — one result, copy locations expandable; centered layout; styled
file picker; Upload & classify opens the picker when nothing is selected and
shows progress/status instead of silently doing nothing.
v1.2.0 (Dec 21 2026): UTF-8 charset everywhere (Safari mojibake fix) and the
AI-activity folding gate — a search/upload query pauses Dan's FAH GPU folding,
each query resets a 5-minute idle timer, then any AI model unloads (none is
loaded yet: search is FTS5 keyword on CPU; the unload hook is ready for the
semantic upgrade) and folding resumes. Only resumes folding it paused itself;
a systemd fail-safe timer resumes even if this process dies.
"""
import os, re, json, sqlite3, hashlib, mimetypes, shutil, subprocess, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, unquote
from pathlib import Path

VERSION = "1.5.1"
ROOTS = [p for p in os.environ.get("INDEX_ROOTS", "/mnt/onetb").split(":") if p]
DB = os.environ.get("INDEX_DB", str(Path(__file__).parent / "index.db"))
STAGING = Path(os.environ.get("INDEX_STAGING", str(Path(__file__).parent / "staging")))
FILE_ROOT = os.environ.get("INDEX_FILE_ROOT", ROOTS[0] if ROOTS else ".")
PORT = int(os.environ.get("PORT", "8488"))
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".git", "__pycache__", "_quarantine_dupes"}
SENSITIVE = ("13. Important", "14. Product Keys", "02. Counseling")


# ---- AI-activity folding gate (Andrew, Dec 21 2026; semantic Dec 26) ----
# A query pauses Dan's FAH GPU folding so AI work gets the GPU; 5 idle
# minutes later the model unloads and folding resumes. Since v1.5.0 the
# model is real: Ollama all-minilm embeddings for Service Launcher
# semantic search, loaded on demand only (keep_alive = idle window, so
# Ollama's own expiry and the gate deadline agree), explicitly unloaded
# at idle expiry before folding resumes. File search stays FTS5 keyword
# on CPU and never loads the model. xmrig CPU mining is untouched.
FAH_GATE = os.environ.get("INDEX_FAH_GATE", "1") == "1"
AI_IDLE_SECONDS = int(os.environ.get("INDEX_AI_IDLE_SECONDS", "300"))
GATE_STATE = Path(os.environ.get("INDEX_GATE_STATE",
                                 str(Path(__file__).parent / "fah-gate-state.json")))
_gate_lock = threading.Lock()
_gate = {"paused_by_us": False, "deadline": 0, "last_query": 0, "active_uploads": 0,
         "fah_paused": None, "note": "folding", "probed": 0}

def _fahctl(*args, timeout=15):
    try:
        r = subprocess.run(["fahctl", *args], capture_output=True,
                           text=True, timeout=timeout)
        return r.stdout
    except Exception:
        return ""

def fah_paused():
    """True/False from FAHClient state, None if unreachable."""
    try:
        st = json.loads(_fahctl("state"))
        return bool(st["groups"][""]["config"]["paused"])
    except Exception:
        return None

EMBED_MODEL = os.environ.get("INDEX_EMBED_MODEL", "all-minilm")
OLLAMA_URL = os.environ.get("INDEX_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
EMBED_MAX_TEXTS = 64
EMBED_MAX_CHARS = 500
EMBED_MAX_BODY = 65536
_model_probe = {"t": 0, "loaded": None}
_model_probe_lock = threading.Lock()

def _ollama_json(path, payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(OLLAMA_URL + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def model_loaded(force=False):
    """True/False from Ollama /api/ps (5s cache), None if unreachable."""
    with _model_probe_lock:
        if not force and time.time() - _model_probe["t"] < 5:
            return _model_probe["loaded"]
    try:
        ps = _ollama_json("/api/ps", timeout=3)
        loaded = any(str(m.get("name", "")).split(":")[0] == EMBED_MODEL.split(":")[0]
                     for m in ps.get("models", []))
    except Exception:
        loaded = None
    with _model_probe_lock:
        _model_probe.update(t=time.time(), loaded=loaded)
    return loaded

def embed_available():
    """Ollama reachable and the embed model pulled — checked BEFORE the
    folding gate pauses anything, so a dead model never pauses FAH."""
    try:
        tags = _ollama_json("/api/tags", timeout=3)
        return any(str(m.get("name", "")).split(":")[0] == EMBED_MODEL.split(":")[0]
                   for m in tags.get("models", []))
    except Exception:
        return False

def embed_texts(texts):
    """Embed via local Ollama. keep_alive = the gate idle window, so the
    model auto-unloads 5 idle minutes after the last request even if this
    process dies; the gate also unloads explicitly before resuming FAH."""
    out = _ollama_json("/api/embed",
                       {"model": EMBED_MODEL, "input": texts,
                        "keep_alive": f"{AI_IDLE_SECONDS}s"},
                       timeout=30)
    vecs = out.get("embeddings") or []
    if len(vecs) != len(texts) or not vecs or not vecs[0]:
        raise RuntimeError("ollama returned no embeddings")
    with _model_probe_lock:
        _model_probe.update(t=time.time(), loaded=True)
    return vecs

def unload_ai_model():
    # Explicit unload at idle expiry (Andrew's 5-minute rule): only when
    # Ollama says the model is actually loaded, so we never load-then-
    # unload a cold model or claim an unload that did not happen.
    if model_loaded(force=True) is not True:
        print("AI idle: embed model not loaded, nothing to unload", flush=True)
        return
    try:
        _ollama_json("/api/generate",
                     {"model": EMBED_MODEL, "prompt": "", "keep_alive": 0},
                     timeout=15)
        with _model_probe_lock:
            _model_probe.update(t=time.time(), loaded=False)
        print(f"AI idle: {EMBED_MODEL} unloaded", flush=True)
    except Exception as e:
        print(f"AI idle: {EMBED_MODEL} unload failed ({e}); "
              "keep_alive expiry will still free it", flush=True)

def _gate_save():
    try:
        GATE_STATE.write_text(json.dumps(
            {"paused_by_us": _gate["paused_by_us"],
             "deadline": _gate["deadline"]}), encoding="utf-8")
    except OSError:
        pass

def gate_query():
    """Called on each search/upload query: pause folding, reset idle timer."""
    if not FAH_GATE:
        return
    with _gate_lock:
        _gate["last_query"] = time.time()
        _gate["deadline"] = time.time() + AI_IDLE_SECONDS
        paused = fah_paused()
        _gate["fah_paused"] = paused
        if paused is False and not _gate["paused_by_us"]:
            _fahctl("pause")
            _gate["paused_by_us"] = True
            _gate["fah_paused"] = True
            print("AI query: FAH folding paused", flush=True)
        # If FAH was already paused (Andrew/manual), we do not claim it and
        # will not resume it — only folding we paused gets resumed.
        _gate["note"] = ("folding paused for AI" if _gate["paused_by_us"]
                         else "folding already paused (not by indexer)")
        _gate_save()

def gate_upload_start():
    gate_query()
    with _gate_lock: _gate["active_uploads"] += 1

def gate_upload_activity():
    with _gate_lock:
        _gate["last_query"] = time.time()
        _gate["deadline"] = time.time() + AI_IDLE_SECONDS

def gate_upload_end():
    with _gate_lock:
        _gate["active_uploads"] = max(0, _gate["active_uploads"] - 1)
        _gate["last_query"] = time.time()
        _gate["deadline"] = time.time() + AI_IDLE_SECONDS

def gate_tick():
    """Background: after AI_IDLE_SECONDS of inactivity, unload + resume."""
    while True:
        time.sleep(2)
        with _gate_lock:
            if (_gate["paused_by_us"] and _gate["deadline"]
                    and not _gate["active_uploads"]
                    and time.time() >= _gate["deadline"]):
                unload_ai_model()
                _fahctl("fold")
                _gate["paused_by_us"] = False
                _gate["deadline"] = 0
                _gate["fah_paused"] = False
                _gate["note"] = "folding"
                _gate_save()
                print("AI idle timeout: FAH folding resumed", flush=True)

def gate_status():
    loaded = model_loaded()
    with _gate_lock:
        if not _gate["paused_by_us"] and time.time() - _gate["probed"] > 10:
            _gate["probed"] = time.time()
            _gate["fah_paused"] = fah_paused()
        left = max(0, int(_gate["deadline"] - time.time())) \
            if _gate["paused_by_us"] and _gate["deadline"] and not _gate["active_uploads"] else 0
        return {"gate": FAH_GATE, "paused_by_us": _gate["paused_by_us"],
                "fah_paused": _gate["fah_paused"], "resumes_in": left,
                "idle_seconds": AI_IDLE_SECONDS, "note": _gate["note"],
                "active_uploads": _gate["active_uploads"],
                "model": EMBED_MODEL,
                "model_loaded": loaded,
                "search": ("file search FTS5 keyword (CPU); semantic "
                           f"{EMBED_MODEL} loads on demand, unloads after "
                           f"{max(1, AI_IDLE_SECONDS // 60)} min idle")}

def gate_startup():
    # Recover from a crash/restart mid-pause: if our saved deadline already
    # passed, resume folding now; otherwise keep counting down. The systemd
    # fail-safe timer covers the process being dead entirely.
    try:
        saved = json.loads(GATE_STATE.read_text(encoding="utf-8"))
    except Exception:
        saved = {}
    if saved.get("paused_by_us"):
        if time.time() >= saved.get("deadline", 0):
            unload_ai_model(); _fahctl("fold")
            print("AI gate startup: stale pause expired, folding resumed",
                  flush=True)
        else:
            _gate["paused_by_us"] = True
            _gate["deadline"] = saved["deadline"]
            _gate["fah_paused"] = True
            _gate["note"] = "folding paused for AI"
    threading.Thread(target=gate_tick, daemon=True).start()

# ---- classifier: extension + keyword rules mapped to Andrew's numbered layout
RULES = [
 (r"\.(mp3|m4a|flac|wav|ogg|opus)$", "00. All Music Playlists Revamped LOCAL", "audio file"),
 (r"\.(jpg|jpeg|png|heic|gif|webp)$", "35. Wallpapers", "image (wallpaper/photo — confirm)"),
 (r"\.(iso|img)$", "08 Software/02. OS & VM Images", "disc/VM image"),
 (r"\.(exe|msi|dmg|pkg|appimage)$", "08 Software/03. Installers - Windows", "installer"),
 (r"\.(apk)$", "06. APKs", "Android package"),
 (r"\.(ipa)$", "27. iPAs", "iOS package"),
 (r"\.(gba|gbc|gb|nds|3ds|n64|z64|sfc|smc|nes|wbfs|rvz)$", "01. Portable Dev. Roms & BIOS", "ROM"),
 (r"\.(mp4|mkv|mov|avi|webm)$", "09. Movies - all consolidated", "video"),
 (r"\.(pdf)$", "10. Cheatsheets", "PDF document"),
 (r"w-?2|tax|1099", "05. Backups", "tax document"),
 (r"resume|cv\b", "13. Important Documents-20260504T145721Z-3-001", "resume/important doc"),
 (r"fishbeck", "24. Fishbeck", "Fishbeck keyword"),
 (r"wallpaper", "35. Wallpapers", "wallpaper keyword"),
 (r"\.(zip|7z|rar|tar|gz)$", "08 Software", "archive"),
 (r"\.(docx?|xlsx?|pptx?|txt|md)$", "05. Backups", "document"),
]
def classify(filename, hint=""):
    name = filename.lower(); text = (filename + " " + hint).lower()
    for pat, folder, why in sorted(RULES, key=lambda r: 0 if ("keyword" in r[2] or "tax" in r[2] or "resume" in r[2]) else 1):
        if re.search(pat, text if "keyword" in why or "tax" in why or "resume" in why else name):
            return folder, why, 0.85
    return "33. Misc", "no rule matched — needs your call", 0.3

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c
def init_db():
    c = db()
    c.executescript("""CREATE TABLE IF NOT EXISTS files(
      id INTEGER PRIMARY KEY, root TEXT, rel TEXT, name TEXT, ext TEXT,
      size INTEGER, mtime REAL, folder TEXT, sensitive INTEGER,
      UNIQUE(root, rel));
      CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(name, rel, folder, content=files, content_rowid=id);
      CREATE TABLE IF NOT EXISTS uploads(id INTEGER PRIMARY KEY, name TEXT, staged TEXT,
      proposed TEXT, why TEXT, confidence REAL, status TEXT DEFAULT 'pending', filed_to TEXT, ts REAL);
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);""")
    c.commit(); return c

def scan(roots=ROOTS, limit=None):
    c = init_db(); n = 0; t0 = time.time(); seen = set(); scanned = []
    for root in roots:
        if not os.path.isdir(root): continue
        scanned.append(root)
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith("._")]
            for f in files:
                if f.startswith("._") or f == ".DS_Store": continue
                p = os.path.join(dirpath, f); rel = os.path.relpath(p, root)
                try: st = os.stat(p)
                except OSError: continue
                folder = rel.split(os.sep)[0]; seen.add((root, rel))
                c.execute("INSERT OR REPLACE INTO files(root,rel,name,ext,size,mtime,folder,sensitive) VALUES(?,?,?,?,?,?,?,?)",
                    (root, rel, f, os.path.splitext(f)[1].lower(), st.st_size, st.st_mtime, folder,
                     int(any(folder.startswith(s) for s in SENSITIVE))))
                n += 1
                if limit and n >= limit: break
            if limit and n >= limit: break
        if limit and n >= limit: break
    pruned = 0
    if not limit:
        # Prune rows whose files vanished since the last scan. Only roots
        # actually walked this run are pruned, so an unmounted drive can
        # never wipe its own index rows.
        for root in scanned:
            stale = [r["id"] for r in c.execute(
                "SELECT id, rel FROM files WHERE root=?", (root,))
                if (root, r["rel"]) not in seen]
            pruned += len(stale)
            c.executemany("DELETE FROM files WHERE id=?", [(i,) for i in stale])
    if not limit and scanned:
        ph = ",".join("?" * len(scanned))
        cur = c.execute(f"DELETE FROM files WHERE root NOT IN ({ph})", scanned)
        pruned += cur.rowcount
    c.execute("INSERT INTO files_fts(files_fts) VALUES('rebuild')")
    c.execute("INSERT OR REPLACE INTO meta VALUES('indexed_at',?)", (str(time.time()),))
    c.execute("INSERT OR REPLACE INTO meta VALUES('count',?)", (str(n),))
    c.execute("INSERT OR REPLACE INTO meta VALUES('pruned_last',?)", (str(pruned),))
    c.commit(); c.close()
    return {"indexed": n, "pruned": pruned, "seconds": round(time.time()-t0, 1)}

def _drive_label(root):
    r = str(root).lower()
    if "onefive" in r: return "ONEFIVE"
    if "onetb" in r: return "ONETB"
    return Path(root).name.upper() or str(root)

def search(q, limit=50):
    c = init_db()
    terms = [t for t in re.findall(r"[A-Za-z0-9]+", q.lower()) if len(t) > 1]
    if not terms: return []
    fts_q = " AND ".join(f'"{t}"*' for t in terms) + ' OR "' + "".join(terms) + '*"'
    rows = c.execute("""SELECT f.*, bm25(files_fts) rank FROM files_fts
        JOIN files f ON f.id=files_fts.rowid WHERE files_fts MATCH ?
        AND f.root LIKE '%onetb%'
        ORDER BY rank LIMIT ?""", (fts_q, limit*6)).fetchall()
    if not rows and len(terms) > 1:
        # Phrase like "the cool swing jazz song": no file contains every
        # word. Fall back to any-word matches, ranked by term coverage.
        or_q = " OR ".join(f'"{t}"*' for t in terms)
        rows = c.execute("""SELECT f.*, bm25(files_fts) rank FROM files_fts
            JOIN files f ON f.id=files_fts.rowid WHERE files_fts MATCH ?
            AND f.root LIKE '%onetb%'
            ORDER BY rank LIMIT ?""", (or_q, limit*6)).fetchall()
    # Dedupe by file identity (name+size; no content hash in index): the same
    # file mirrored on ONEFIVE+ONETB, or duplicated under another folder, is
    # redundancy behind the scenes — show ONE result, no locations UI.
    groups, out = {}, []
    for r in rows:
        d = dict(r)
        # Identity: same name + size within 2% (mirrored copies can differ a
        # hair from metadata rewrites — e.g. Superbass 6,618,750 vs 6,651,697).
        key = None
        for k in groups:
            if k[0] == d["name"].lower() and abs(k[1] - d["size"]) <= max(1048576, 0.02 * max(k[1], d["size"])):
                key = k; break
        if key is None:
            key = (d["name"].lower(), d["size"])
        hits = sum(t in (d["name"]+" "+d["rel"]).lower() for t in terms)
        phrase = " ".join(terms) in d["name"].lower().replace("_"," ").replace("-"," ")
        d["score"] = round(min(1.0, hits/len(terms) + (0.5 if phrase else 0)), 2)
        loc = {"id": d["id"], "root": d["root"], "drive": _drive_label(d["root"]),
               "rel": d["rel"], "sensitive": d["sensitive"]}
        if key in groups:
            g = groups[key]
            if all((l["root"], l["rel"]) != (loc["root"], loc["rel"]) for l in g["locations"]):
                g["locations"].append(loc)
            g["score"] = max(g["score"], d["score"])
            continue
        d["locations"] = [loc]; groups[key] = d; out.append(d)
    for d in out:
        # Primary copy: prefer ONETB (the one location shown/downloaded), avoid TRNSFR.
        d["locations"].sort(key=lambda l: (l["drive"] != "ONETB",
            "trnsfr" in l["rel"].lower(), len(l["rel"])))
        primary = d["locations"][0]
        d["id"], d["root"], d["rel"] = primary["id"], primary["root"], primary["rel"]
        d["sensitive"] = primary["sensitive"]
        d["copies"] = len(d["locations"])
        d["drives"] = sorted({l["drive"] for l in d["locations"]})
    out.sort(key=lambda d: (-d["score"], d["rank"]))
    return out[:limit]

def folders():
    base = Path(FILE_ROOT)
    return sorted([p.name for p in base.iterdir() if p.is_dir() and p.name not in SKIP_DIRS]) if base.exists() else []

UI = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name=viewport content="width=device-width,initial-scale=1">
<meta name=color-scheme content="light dark">
<title>AI File Indexer</title></head><body><style>
:root{color-scheme:light dark}*{box-sizing:border-box}
html,body{height:100%}
body{font-family:system-ui;margin:0;padding:14px;background:#111;color:#eee;
 display:flex;flex-direction:column;gap:10px;min-height:100dvh}
.center{text-align:center}
.statusbar{display:flex;flex-wrap:wrap;gap:2px 18px;align-items:center;flex:0 0 auto}
.layout{display:grid;gap:12px;flex:1;min-height:0;grid-template-columns:minmax(0,1fr)}
.card{background:#1d1d24;padding:16px;border-radius:14px;margin:0;min-width:0}
.card h3{margin:2px 0 12px;font-size:19px}
input,select,button{font-size:16px;padding:10px;border-radius:10px;max-width:100%}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.searchrow{flex-wrap:nowrap}
.searchrow input{flex:1 1 auto;min-width:0;width:100%}
.searchrow button{flex:0 0 auto}
.row select{flex:1 1 180px;min-width:0}
a{color:#9db9ff}.muted{color:#b8b8c2;font-size:13px}
input,select{background:#2a2a35;color:#eee;border:1px solid #666;min-width:0}
#out{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(340px,100%),1fr));
 gap:10px;align-content:start;margin-top:12px}
#out>.card{margin:0}#out>.center{grid-column:1/-1}
.result{display:flex;align-items:center;gap:12px}
.result .meta{flex:1;min-width:0;overflow-wrap:anywhere}
.path{color:#d6d6de;font-size:13px}
.dlbtn{flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;
 width:48px;height:48px;border-radius:12px;background:#6d4bd8;color:#fff;text-decoration:none}
.dlbtn:hover{background:#7d5be0}.dlbtn:focus-visible{outline:3px solid #9db9ff;outline-offset:2px}
.dlbtn svg{width:26px;height:26px}
.matchpct{flex:0 0 auto;font-size:26px;font-weight:700;line-height:1;min-width:66px;text-align:right}
@media(max-width:560px){.matchpct{font-size:22px;min-width:56px}.dlbtn{width:44px;height:44px}
 body{padding:10px}.card{padding:12px}}
@media(min-width:900px){body{height:100dvh;overflow:hidden}
 .layout{grid-template-columns:minmax(0,2fr) minmax(330px,1fr)}
 .layout>.card{display:flex;flex-direction:column;min-height:0;overflow-y:auto}
 #out{flex:1;min-height:0;overflow-y:auto;padding-right:2px}
 #out:has(>.center:only-child){align-content:center}
 .uploadcard>.row{flex:1;flex-direction:column;align-items:stretch;flex-wrap:nowrap}
 .uploadcard .filepick{flex:1;display:flex;align-items:center;justify-content:center;
  font-size:20px;border-style:dashed;border-width:2px}
 .uploadcard #upname{flex:0 0 auto;text-align:center}
 .uploadcard #upbtn{padding:16px;font-size:18px}}
button{background:#6d4bd8;color:#fff;border:0;cursor:pointer}
button:disabled{opacity:.55;cursor:wait}
.filepick{flex:0 0 auto;display:inline-block;background:#2a2a35;color:#eee;border:1px solid #555;
 padding:10px 14px;border-radius:10px;cursor:pointer;font-size:16px}
.filepick:hover{border-color:#8ab4ff}
#up{position:absolute;left:-9999px;width:1px;height:1px;opacity:0}
#upname{flex:1 1 120px;min-width:0;color:#aaa;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#upbtn{flex:0 0 auto}
#upstatus{margin-top:10px;min-height:1.2em}
#upbarwrap{display:none;height:18px;background:#2a2a35;border-radius:9px;overflow:hidden;margin:10px 0;width:100%}
#upbar{height:100%;width:0;background:#6d4bd8;transition:width .2s}
#gate .card{margin-top:10px}
@media(prefers-color-scheme:light){body{background:#f6f6f8;color:#111}.card{background:#fff}
 .muted,#upname{color:#444}.path{color:#333}a{color:#1748b5}
 input,select{background:#fff;color:#111;border-color:#888}
 .filepick{background:#eee;color:#111;border-color:#999}
 .dlbtn{background:#5b3dc4;color:#fff}.dlbtn:hover{background:#6d4bd8}
 .dlbtn:focus-visible{outline-color:#1748b5}}
</style>
<div class=statusbar><span class=muted id=stats>Loading index…</span><span class=muted id=fold>Checking folding status…</span></div>
<main class=layout>
<section class="card searchcard"><h3>Find a file</h3>
<div class="row searchrow"><input id=q placeholder="e.g. super bass, fishbeck pdf, xp drivers" onkeydown="if(event.key==='Enter')go()">
<button onclick=go()>Search</button></div>
<div id=out><p class="muted center">Search results will appear here.</p></div></section>
<section class="card uploadcard"><h3>Add a file (auto-sort)</h3>
<div class=row><label class=filepick for=up id=uplabel>📁 Choose file</label>
<input type=file id=up onchange=picked()><span id=upname>No file selected</span>
<button id=upbtn onclick=classifyFirst()>Classify &amp; upload</button></div>
<p class=muted id=upstatus></p><div id=upbarwrap><div id=upbar></div></div><div id=gate></div></section>
</main>
<script>
fetch('/api/stats').then(r=>r.json()).then(s=>stats.textContent=s.count.toLocaleString()+' files indexed · '+s.roots.join(' + '));
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let foldDeadline=0;
async function foldStatus(){try{let f=await fetch('/api/folding').then(r=>r.json());
 foldDeadline=(f.paused_by_us&&!f.active_uploads)?Date.now()+f.resumes_in*1000:0;
 fold.textContent=f.active_uploads?'⏸️ Folding paused — upload in progress (idle timer held)'
  :f.paused_by_us?'⏸️ Folding paused for search · resumes after 5:00 idle'
  :(f.fah_paused?'⏸️ Folding paused (not by indexer)':'▶️ Folding running · a query pauses it for search, resumes after 5 min idle')
  +' · file search keyword (CPU) · semantic model loads on demand, unloads after 5 min idle';}catch(e){}}
setInterval(()=>{if(foldDeadline){let s=Math.max(0,Math.round((foldDeadline-Date.now())/1000));
 fold.textContent='⏸️ Folding paused for search · resumes in '+Math.floor(s/60)+':'+String(s%60).padStart(2,'0')+' if idle'
 +' · file search keyword (CPU) · semantic model loads on demand, unloads after 5 min idle';if(!s)foldStatus();}},1000);
foldStatus();setInterval(foldStatus,15000);
async function go(){out.innerHTML='<p class="muted center">Searching…</p>';foldStatus();
 let r=await fetch('/api/search?q='+encodeURIComponent(q.value)).then(r=>r.json());
 out.innerHTML=r.results.map(f=>
  '<div class="card result"><div class=meta><b>'+esc(f.name)+'</b> <span class=muted>'+(f.size/1048576).toFixed(1)+' MB · '+esc(f.folder)+'</span><br><span class=path>'+esc(f.rel)+'</span>'
  +(f.sensitive?'<br><span class=muted>🔒 sensitive folder — download disabled here</span>':'')+'</div>'
  +'<span class=matchpct aria-label="Match '+Math.round(f.score*100)+' percent">'+Math.round(f.score*100)+'%</span>'
  +(f.sensitive?'':'<a class=dlbtn href="/api/download?id='+f.id+'" download aria-label="Download '+esc(f.name)+'" title="Download"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><path d="m6.5 10 5.5 5.5L17.5 10"/><path d="M4 20h16"/></svg></a>')
  +'</div>').join('')||'<p class="muted center">No matches.</p>'}
let proposal=null;
function picked(){let f=up.files[0];proposal=null;gate.innerHTML='';upbarwrap.style.display='none';
 upname.textContent=f?f.name+' ('+(f.size/1048576).toFixed(1)+' MB)':'No file selected';
 upstatus.textContent=f?'Classifying by filename before upload…':'';
 if(f)classifyFirst();}
async function classifyFirst(){let f=up.files[0];
 if(!f){upstatus.textContent='Pick a file first — opening the file picker…';up.click();return;}
 upstatus.textContent='Classifying '+f.name+' by filename (nothing uploaded yet)…';foldStatus();
 try{let j=await fetch('/api/classify?name='+encodeURIComponent(f.name)+'&size='+f.size).then(r=>r.json());
  proposal=j;upstatus.textContent='Here is where I think it belongs — confirm before upload:';
  gate.innerHTML=`<div class=card>🤔 <b>${esc(f.name)}</b> → <b>${esc(j.proposed)}</b>
  <span class=muted>(${esc(j.why)}, ${Math.round(j.confidence*100)}% confident, ONETB)</span><br><br>
  <div class=row><button onclick="uploadTo('${j.proposed}')">✅ OK, upload there</button>
  <select id=pick>${j.folders.map(x=>`<option ${x==j.proposed?'selected':''}>${esc(x)}</option>`).join('')}</select>
  <button onclick="uploadTo(pick.value)">Upload to selected folder</button>
  <button onclick="cancelProposal()">✖ Cancel — wrong file / don't upload</button></div></div>`;
 }catch(e){upstatus.textContent='⚠️ Classify failed: '+e.message;}}
function cancelProposal(){proposal=null;gate.innerHTML='';up.value='';
 upname.textContent='No file selected';upstatus.textContent='Cancelled — nothing was uploaded.';}
let activeXhr=null;
function cancelUpload(){if(activeXhr)activeXhr.abort();}
function uploadTo(folder){let f=up.files[0];if(!f)return;
 upbtn.disabled=true;gate.innerHTML='';upbarwrap.style.display='block';upbar.style.width='0%';
 let t0=Date.now(),lastT=t0,lastB=0;
 let xhr=new XMLHttpRequest();activeXhr=xhr;
 gate.innerHTML='<div class=row><button onclick=cancelUpload()>✖ Cancel upload</button></div>';
 xhr.open('POST','/api/upload?name='+encodeURIComponent(f.name)+'&folder='+encodeURIComponent(folder));
 xhr.upload.onprogress=e=>{if(!e.lengthComputable)return;
  let pct=Math.round(e.loaded/e.total*100),now=Date.now();
  let speed=(e.loaded-lastB)/Math.max(1,(now-lastT)/1000);lastB=e.loaded;lastT=now;
  let eta=speed>0?Math.round((e.total-e.loaded)/speed):0;
  upbar.style.width=pct+'%';
  upstatus.textContent='⬆️ Uploading '+f.name+': '+pct+'% · '+(e.loaded/1048576).toFixed(1)+' / '+(e.total/1048576).toFixed(1)+' MB'
   +(speed>0?' · '+(speed/1048576).toFixed(1)+' MB/s · ~'+eta+'s left':'');};
 xhr.onload=()=>{upbtn.disabled=false;if(xhr.status)gate.innerHTML='';foldStatus();
  try{let j=JSON.parse(xhr.responseText);
   if(xhr.status>=200&&xhr.status<300&&j.ok){upbar.style.width='100%';activeXhr=null;
    upstatus.textContent='✅ Uploaded and filed to '+j.filed_to;
    gate.innerHTML='<div class=row><button onclick="undoUpload('+j.id+')">↩ Undo — delete that file</button></div>';
    up.value='';upname.textContent='No file selected';}
   else throw new Error(j.error||('upload failed ('+xhr.status+')'));
  }catch(e){upstatus.textContent='⚠️ Upload failed: '+e.message+' — nothing filed, try again.';}};
 xhr.onerror=()=>{upbtn.disabled=false;activeXhr=null;gate.innerHTML='';upstatus.textContent='⚠️ Upload failed (network) — nothing filed, partial removed.';foldStatus();};
 xhr.onabort=()=>{upbtn.disabled=false;activeXhr=null;gate.innerHTML='';upbarwrap.style.display='none';
  upstatus.textContent='✖ Upload cancelled — partial file removed server-side, nothing filed.';foldStatus();};
 xhr.ontimeout=()=>{upbtn.disabled=false;upstatus.textContent='⚠️ Upload timed out — nothing filed, try again.';foldStatus();};
 upstatus.textContent='⬆️ Uploading '+f.name+': 0%';foldStatus();
 xhr.send(f);}
async function undoUpload(id){gate.innerHTML='<p class="muted center">Removing…</p>';
 let j=await fetch('/api/undo',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({id})}).then(r=>r.json());
 gate.innerHTML='';upbarwrap.style.display='none';
 upstatus.textContent=j.ok?'↩ Undone — deleted '+j.removed:'⚠️ Undo failed: '+j.error;}
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8"); self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path); qs = parse_qs(u.query)
        if u.path == "/":
            b = UI.replace("__V__", VERSION).encode("utf-8"); self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
        elif u.path == "/api/stats":
            c = init_db(); row = c.execute("SELECT COUNT(*) n FROM files WHERE root LIKE '%onetb%'").fetchone()
            self.send_json({"count": row["n"], "roots": ["ONETB"], "version": VERSION,
                            "folding": gate_status()})
        elif u.path == "/api/classify":
            name = Path(qs.get("name", [""])[0]).name
            if name: gate_query()
            folder, why, conf = classify(name)
            self.send_json({"name": name, "proposed": folder, "why": why,
                            "confidence": conf, "folders": folders(),
                            "folding": gate_status()})
        elif u.path == "/api/folding":
            self.send_json(gate_status())
        elif u.path == "/api/search":
            q = qs.get("q", [""])[0]
            if q.strip(): gate_query()
            self.send_json({"results": search(q), "folding": gate_status()})
        elif u.path == "/api/download":
            c = init_db(); r = c.execute("SELECT * FROM files WHERE id=?", (qs.get("id", ["0"])[0],)).fetchone()
            if not r or r["sensitive"]: return self.send_json({"error": "not available"}, 403)
            p = Path(r["root"]) / r["rel"]
            if not str(p.resolve()).startswith(str(Path(r["root"]).resolve())) or not p.is_file():
                return self.send_json({"error": "gone"}, 404)
            self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            self.send_header("Content-Disposition",
                "attachment; filename*=UTF-8''" + quote(p.name))
            self.send_header("Content-Length", p.stat().st_size); self.end_headers()
            with open(p, "rb") as fh: shutil.copyfileobj(fh, self.wfile, 1024*256)
        else: self.send_json({"error": "nope"}, 404)
    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/embed":
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0 or length > EMBED_MAX_BODY:
                return self.send_json({"ok": False, "error": "body too large"}, 413)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self.send_json({"ok": False, "error": "invalid JSON"}, 400)
            texts = data.get("texts")
            if texts is None and isinstance(data.get("text"), str):
                texts = [data["text"]]
            if (not isinstance(texts, list) or not texts
                    or len(texts) > EMBED_MAX_TEXTS
                    or any(not isinstance(t, str) or not t.strip()
                           or len(t) > EMBED_MAX_CHARS for t in texts)):
                return self.send_json(
                    {"ok": False,
                     "error": f"texts must be 1-{EMBED_MAX_TEXTS} strings, "
                              f"each 1-{EMBED_MAX_CHARS} chars"}, 400)
            if not embed_available():
                # Model/Ollama down: say so WITHOUT pausing folding.
                return self.send_json(
                    {"ok": False, "error": f"embedding model {EMBED_MODEL} unavailable",
                     "model": EMBED_MODEL, "model_loaded": model_loaded()}, 503)
            # The dance: pause folding first (gate), then load/embed; each
            # request resets the 5-minute idle timer; gate_tick unloads
            # the model and resumes folding at expiry.
            gate_query()
            try:
                vecs = embed_texts(texts)
            except Exception as e:
                return self.send_json(
                    {"ok": False, "error": f"embed failed: {e}",
                     "model": EMBED_MODEL}, 502)
            self.send_json({"ok": True, "model": EMBED_MODEL,
                            "dim": len(vecs[0]), "count": len(vecs),
                            "embeddings": vecs, "folding": gate_status()})
        elif u.path == "/api/upload":
            qs2 = parse_qs(u.query)
            name = Path(qs2.get("name", [""])[0]).name
            folder = qs2.get("folder", [""])[0]
            length = int(self.headers.get("Content-Length", 0))
            if not name or not folder:
                return self.send_json({"ok": False, "error": "name and confirmed folder required"}, 400)
            if folder.split("/")[0] not in folders():
                return self.send_json({"ok": False, "error": "unknown folder"}, 400)
            gate_upload_start()
            try:
                STAGING.mkdir(parents=True, exist_ok=True)
                staged = STAGING / f"{int(time.time())}-{name}"
                remaining = length
                with open(staged, "wb") as fh:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024*256, remaining))
                        if not chunk: raise IOError("upload truncated")
                        fh.write(chunk); remaining -= len(chunk)
                        gate_upload_activity()
                folder_c, why, conf = classify(name)
                dest_dir = Path(FILE_ROOT) / folder; dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / name
                if dest.exists(): dest = dest_dir / f"{dest.stem}-{int(time.time())}{dest.suffix}"
                shutil.move(str(staged), dest)
                c = init_db(); cur = c.execute("INSERT INTO uploads(name,staged,proposed,why,confidence,status,filed_to,ts) VALUES(?,?,?,?,?,'filed',?,?)",
                    (name, str(staged), folder, why, conf, str(dest), time.time())); c.commit()
                self.send_json({"ok": True, "id": cur.lastrowid, "filed_to": str(dest), "bytes": length})
            except Exception as e:
                try:
                    if 'staged' in dir() and staged.exists(): staged.unlink()
                except Exception: pass
                try: self.send_json({"ok": False, "error": str(e), "partial_removed": True}, 500)
                except Exception: pass
            finally:
                gate_upload_end()
        elif u.path == "/api/confirm":
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            c = init_db(); r = c.execute("SELECT * FROM uploads WHERE id=? AND status='pending'", (data.get("id"),)).fetchone()
            if not r: return self.send_json({"ok": False, "error": "upload not pending"})
            folder = data.get("folder", r["proposed"])
            if folder.split("/")[0] not in folders() and "/" not in folder:
                return self.send_json({"ok": False, "error": "unknown folder"})
            dest_dir = Path(FILE_ROOT) / folder; dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / r["name"]
            if dest.exists(): dest = dest_dir / f"{dest.stem}-{int(time.time())}{dest.suffix}"
            shutil.move(r["staged"], dest)
            c.execute("UPDATE uploads SET status='filed', filed_to=? WHERE id=?", (str(dest), r["id"])); c.commit()
            self.send_json({"ok": True, "filed_to": str(dest)})
        elif u.path == "/api/undo":
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            c = init_db(); r = c.execute("SELECT * FROM uploads WHERE id=? AND status='filed'", (data.get("id"),)).fetchone()
            if not r: return self.send_json({"ok": False, "error": "upload not found or already undone"})
            dest = Path(r["filed_to"])
            if not str(dest.resolve()).startswith(str(Path(FILE_ROOT).resolve())):
                return self.send_json({"ok": False, "error": "refusing path outside ONETB"})
            if dest.is_file(): dest.unlink()
            c.execute("UPDATE uploads SET status='undone' WHERE id=?", (r["id"],)); c.commit()
            self.send_json({"ok": True, "removed": str(dest)})
        elif u.path == "/api/rescan":
            self.send_json(scan())
        else: self.send_json({"error": "nope"}, 404)

if __name__ == "__main__":
    import sys
    if "--scan" in sys.argv: print(scan())
    else:
        init_db(); gate_startup(); print(f"AI File Indexer v{VERSION} on :{PORT} roots={ROOTS}", flush=True)
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
