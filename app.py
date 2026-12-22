#!/usr/bin/env python3
"""AI File Indexer — metadata index + search/download + upload auto-sort gate.
Stdlib only. Canonical instance: Dan PC (fedora), indexing the ONEFIVE/ONETB
SMB mounts at /mnt/onefive + /mnt/onetb, SQLite FTS5 database. Served over
Tailscale Serve HTTPS (fedora.taile72a68.ts.net:8517). Nightly 3:30 AM ET
systemd user timer rescans + prunes vanished files (v1.1.0, Dec 21 2026).
Uploads land in staging; classifier proposes a numbered folder; nothing is
filed until the user clicks OK or picks a folder manually (confirmation gate).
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
import os, re, json, sqlite3, hashlib, mimetypes, shutil, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, unquote
from pathlib import Path

VERSION = "1.3.4"
ROOTS = [p for p in os.environ.get("INDEX_ROOTS", "/media/onefive:/media/onetb").split(":") if p]
DB = os.environ.get("INDEX_DB", str(Path(__file__).parent / "index.db"))
STAGING = Path(os.environ.get("INDEX_STAGING", str(Path(__file__).parent / "staging")))
FILE_ROOT = os.environ.get("INDEX_FILE_ROOT", ROOTS[0] if ROOTS else ".")
PORT = int(os.environ.get("PORT", "8488"))
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".git", "__pycache__", "_quarantine_dupes"}
SENSITIVE = ("13. Important", "14. Product Keys", "02. Counseling")


# ---- AI-activity folding gate (Andrew, Dec 21 2026) -----------------------
# A query pauses Dan's FAH GPU folding so AI work gets the GPU; 5 idle
# minutes later the model unloads and folding resumes. Honest state: search
# is FTS5 keyword on CPU today, no GPU model is loaded — unload_ai_model()
# is the hook the semantic upgrade will fill. xmrig CPU mining is untouched.
FAH_GATE = os.environ.get("INDEX_FAH_GATE", "1") == "1"
AI_IDLE_SECONDS = int(os.environ.get("INDEX_AI_IDLE_SECONDS", "300"))
GATE_STATE = Path(os.environ.get("INDEX_GATE_STATE",
                                 str(Path(__file__).parent / "fah-gate-state.json")))
_gate_lock = threading.Lock()
_gate = {"paused_by_us": False, "deadline": 0, "last_query": 0,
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

def unload_ai_model():
    # No GPU model loaded yet (FTS5 keyword search). Semantic upgrade hooks
    # its model unload here so the 5-minute idle rule frees VRAM for FAH.
    print("AI idle: unload hook (no model loaded)", flush=True)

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

def gate_tick():
    """Background: after AI_IDLE_SECONDS of inactivity, unload + resume."""
    while True:
        time.sleep(2)
        with _gate_lock:
            if (_gate["paused_by_us"] and _gate["deadline"]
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
    with _gate_lock:
        if not _gate["paused_by_us"] and time.time() - _gate["probed"] > 10:
            _gate["probed"] = time.time()
            _gate["fah_paused"] = fah_paused()
        left = max(0, int(_gate["deadline"] - time.time())) \
            if _gate["paused_by_us"] and _gate["deadline"] else 0
        return {"gate": FAH_GATE, "paused_by_us": _gate["paused_by_us"],
                "fah_paused": _gate["fah_paused"], "resumes_in": left,
                "idle_seconds": AI_IDLE_SECONDS, "note": _gate["note"],
                "model_loaded": False,
                "search": "FTS5 keyword (CPU) — no GPU model loaded yet"}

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
        ORDER BY rank LIMIT ?""", (fts_q, limit*6)).fetchall()
    if not rows and len(terms) > 1:
        # Phrase like "the cool swing jazz song": no file contains every
        # word. Fall back to any-word matches, ranked by term coverage.
        or_q = " OR ".join(f'"{t}"*' for t in terms)
        rows = c.execute("""SELECT f.*, bm25(files_fts) rank FROM files_fts
            JOIN files f ON f.id=files_fts.rowid WHERE files_fts MATCH ?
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
:root{color-scheme:light dark}*{box-sizing:border-box}body{font-family:system-ui;max-width:900px;margin:auto;padding:16px;background:#111;color:#eee}
h1{text-align:center} .center{text-align:center} .card{background:#1d1d24;padding:14px;border-radius:14px;margin:10px 0}
.card h3{text-align:center;margin-top:4px}
input,select,button{font-size:16px;padding:10px;border-radius:10px}
.row{display:flex;flex-wrap:wrap;gap:10px;justify-content:center;align-items:center}
.row input[type=text],.row input:not([type]){flex:1 1 260px;max-width:520px}
a{color:#9db9ff}.muted{color:#b8b8c2;font-size:13px}
input,select{background:#2a2a35;color:#eee;border:1px solid #666}
.result{display:flex;align-items:center;gap:12px}
.result .meta{flex:1;min-width:0;overflow-wrap:anywhere}
.path{color:#d6d6de;font-size:13px}
.dlbtn{flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;
 width:48px;height:48px;border-radius:12px;background:#6d4bd8;color:#fff;text-decoration:none}
.dlbtn:hover{background:#7d5be0}.dlbtn:focus-visible{outline:3px solid #9db9ff;outline-offset:2px}
.dlbtn svg{width:26px;height:26px}
.matchpct{flex:0 0 auto;font-size:26px;font-weight:700;line-height:1;min-width:66px;text-align:right}
@media(max-width:560px){.matchpct{font-size:22px;min-width:56px}.dlbtn{width:44px;height:44px}}
button{background:#6d4bd8;color:#fff;border:0;cursor:pointer}
button:disabled{opacity:.55;cursor:wait}
.filepick{display:inline-block;background:#2a2a35;color:#eee;border:1px solid #555;
 padding:10px 14px;border-radius:10px;cursor:pointer;font-size:16px}
.filepick:hover{border-color:#8ab4ff}
#up{position:absolute;left:-9999px;width:1px;height:1px;opacity:0}
#upname{color:#aaa;font-size:14px;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#upstatus{text-align:center;margin-top:10px;min-height:1.2em}
@media(prefers-color-scheme:light){body{background:#f6f6f8;color:#111}.card{background:#fff}
 .muted,#upname{color:#444}.path{color:#333}a{color:#1748b5}
 input,select{background:#fff;color:#111;border-color:#888}
 .filepick{background:#eee;color:#111;border-color:#999}
 .dlbtn{background:#5b3dc4;color:#fff}.dlbtn:hover{background:#6d4bd8}
 .dlbtn:focus-visible{outline-color:#1748b5}}
</style>
<h1>🗂️ AI File Indexer <span class=muted>v__V__</span></h1>
<p class="muted center" id=stats>Loading index…</p><p class="muted center" id=fold>Checking folding status…</p>
<div class=card><h3>Find a file</h3>
<div class=row><input id=q size=40 placeholder="e.g. super bass, fishbeck pdf, xp drivers" onkeydown="if(event.key==='Enter')go()">
<button onclick=go()>Search</button></div>
<div id=out></div></div>
<div class=card><h3>Add a file (auto-sort)</h3>
<div class=row><label class=filepick for=up id=uplabel>📁 Choose file</label>
<input type=file id=up onchange=picked()><span id=upname>No file selected</span>
<button id=upbtn onclick=upload()>Upload &amp; classify</button></div>
<p class=muted id=upstatus></p><div id=gate></div></div>
<script>
fetch('/api/stats').then(r=>r.json()).then(s=>stats.textContent=s.count.toLocaleString()+' files indexed · '+s.roots.join(' + '));
const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let foldDeadline=0;
async function foldStatus(){try{let f=await fetch('/api/folding').then(r=>r.json());
 foldDeadline=f.paused_by_us?Date.now()+f.resumes_in*1000:0;
 fold.textContent=f.paused_by_us?'⏸️ Folding paused for search · resumes after 5:00 idle'
  :(f.fah_paused?'⏸️ Folding paused (not by indexer)':'▶️ Folding running · a query pauses it for search, resumes after 5 min idle')
  +' · keyword search (CPU) — no GPU model loaded yet; semantic is the next phase';}catch(e){}}
setInterval(()=>{if(foldDeadline){let s=Math.max(0,Math.round((foldDeadline-Date.now())/1000));
 fold.textContent='⏸️ Folding paused for search · resumes in '+Math.floor(s/60)+':'+String(s%60).padStart(2,'0')+' if idle'
 +' · keyword search (CPU) — no GPU model loaded yet; semantic is the next phase';if(!s)foldStatus();}},1000);
foldStatus();setInterval(foldStatus,15000);
async function go(){out.innerHTML='<p class="muted center">Searching…</p>';foldStatus();
 let r=await fetch('/api/search?q='+encodeURIComponent(q.value)).then(r=>r.json());
 out.innerHTML=r.results.map(f=>
  '<div class="card result"><div class=meta><b>'+esc(f.name)+'</b> <span class=muted>'+(f.size/1048576).toFixed(1)+' MB · '+esc(f.folder)+'</span><br><span class=path>'+esc(f.rel)+'</span>'
  +(f.sensitive?'<br><span class=muted>🔒 sensitive folder — download disabled here</span>':'')+'</div>'
  +'<span class=matchpct aria-label="Match '+Math.round(f.score*100)+' percent">'+Math.round(f.score*100)+'%</span>'
  +(f.sensitive?'':'<a class=dlbtn href="/api/download?id='+f.id+'" download aria-label="Download '+esc(f.name)+'" title="Download"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><path d="m6.5 10 5.5 5.5L17.5 10"/><path d="M4 20h16"/></svg></a>')
  +'</div>').join('')||'<p class="muted center">No matches.</p>'}
function picked(){let f=up.files[0];
 upname.textContent=f?f.name+' ('+(f.size/1048576).toFixed(1)+' MB)':'No file selected';
 upstatus.textContent=f?'Ready — tap Upload & classify.':'';}
async function upload(){let f=up.files[0];
 if(!f){upstatus.textContent='Pick a file first — opening the file picker…';up.click();return;}
 upbtn.disabled=true;gate.innerHTML='';
 upstatus.textContent='⏳ Uploading '+f.name+' and classifying…';foldStatus();
 try{let fd=new FormData();fd.append('file',f);
  let r=await fetch('/api/upload',{method:'POST',body:fd});
  let j=await r.json();
  if(!r.ok||j.error)throw new Error(j.error||('upload failed ('+r.status+')'));
  upstatus.textContent='✅ Uploaded — here is where I think it belongs:';
  showGate(j);
 }catch(e){upstatus.textContent='⚠️ Upload failed: '+e.message+' — try again.';}
 finally{upbtn.disabled=false;}}
function showGate(r){gate.innerHTML=`<div class=card>🤔 I think <b>${esc(r.name)}</b> belongs in <b>${esc(r.proposed)}</b>
 <span class=muted>(${esc(r.why)}, ${Math.round(r.confidence*100)}% confident)</span><br><br>
 <div class=row><button onclick="confirm(${r.id},'${r.proposed}')">✅ OK, file it there</button>
 <select id=pick>${r.folders.map(f=>`<option ${f==r.proposed?'selected':''}>${esc(f)}</option>`).join('')}</select>
 <button onclick="confirm(${r.id},pick.value)">File in selected folder</button></div></div>`}
async function confirm(id,folder){gate.innerHTML='<p class="muted center">Filing…</p>';
 let r=await fetch('/api/confirm',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({id,folder})}).then(r=>r.json());
 gate.innerHTML='<div class=card>'+(r.ok?'✅ Filed to '+esc(r.filed_to):'⚠️ '+esc(r.error))+'</div>';
 if(r.ok){up.value='';picked();upstatus.textContent='';}}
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
            c = init_db(); row = c.execute("SELECT COUNT(*) n FROM files").fetchone()
            self.send_json({"count": row["n"], "roots": ROOTS, "version": VERSION,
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
        if u.path == "/api/upload":
            gate_query()
            length = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(length)
            m = re.search(rb'filename="([^"]+)"', body)
            if not m: return self.send_json({"error": "no file"}, 400)
            name = Path(m.group(1).decode("utf-8", errors="replace")).name
            start = body.find(b"\r\n\r\n", m.start()) + 4
            end = body.rfind(b"\r\n--")
            STAGING.mkdir(parents=True, exist_ok=True)
            staged = STAGING / f"{int(time.time())}-{name}"; staged.write_bytes(body[start:end])
            folder, why, conf = classify(name)
            c = init_db(); cur = c.execute("INSERT INTO uploads(name,staged,proposed,why,confidence,ts) VALUES(?,?,?,?,?,?)",
                (name, str(staged), folder, why, conf, time.time())); c.commit()
            self.send_json({"id": cur.lastrowid, "name": name, "proposed": folder, "why": why,
                            "confidence": conf, "folders": folders()})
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
        elif u.path == "/api/rescan":
            self.send_json(scan())
        else: self.send_json({"error": "nope"}, 404)

if __name__ == "__main__":
    import sys
    if "--scan" in sys.argv: print(scan())
    else:
        init_db(); gate_startup(); print(f"AI File Indexer v{VERSION} on :{PORT} roots={ROOTS}", flush=True)
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
