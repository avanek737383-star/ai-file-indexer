#!/usr/bin/env python3
"""AI File Indexer — metadata index + search/download + upload auto-sort gate.
Stdlib only. Canonical instance: Dan PC (fedora), indexing the ONEFIVE/ONETB
SMB mounts at /mnt/onefive + /mnt/onetb, SQLite FTS5 database. Served over
Tailscale Serve HTTPS (fedora.taile72a68.ts.net:8517). Nightly 3:30 AM ET
systemd user timer rescans + prunes vanished files (v1.1.0, Dec 21 2026).
Uploads land in staging; classifier proposes a numbered folder; nothing is
filed until the user clicks OK or picks a folder manually (confirmation gate).
"""
import os, re, json, sqlite3, hashlib, mimetypes, shutil, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote, unquote
from pathlib import Path

VERSION = "1.1.0"
ROOTS = [p for p in os.environ.get("INDEX_ROOTS", "/media/onefive:/media/onetb").split(":") if p]
DB = os.environ.get("INDEX_DB", str(Path(__file__).parent / "index.db"))
STAGING = Path(os.environ.get("INDEX_STAGING", str(Path(__file__).parent / "staging")))
FILE_ROOT = os.environ.get("INDEX_FILE_ROOT", ROOTS[0] if ROOTS else ".")
PORT = int(os.environ.get("PORT", "8488"))
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".git", "__pycache__", "_quarantine_dupes"}
SENSITIVE = ("13. Important", "14. Product Keys", "02. Counseling")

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

def search(q, limit=50):
    c = init_db()
    terms = [t for t in re.findall(r"[A-Za-z0-9]+", q.lower()) if len(t) > 1]
    if not terms: return []
    fts_q = " AND ".join(f'"{t}"*' for t in terms) + ' OR "' + "".join(terms) + '*"'
    rows = c.execute("""SELECT f.*, bm25(files_fts) rank FROM files_fts
        JOIN files f ON f.id=files_fts.rowid WHERE files_fts MATCH ?
        ORDER BY rank LIMIT ?""", (fts_q, limit*3)).fetchall()
    # dedupe same rel across drives, prefer ONEFIVE; score by term coverage
    seen, out = {}, []
    for r in rows:
        d = dict(r); key = d["rel"].lower()
        hits = sum(t in (d["name"]+" "+d["rel"]).lower() for t in terms)
        phrase = " ".join(terms) in d["name"].lower().replace("_"," ").replace("-"," ")
        d["score"] = round(min(1.0, hits/len(terms) + (0.5 if phrase else 0)), 2)
        if key in seen:
            seen[key]["copies"] += 1; continue
        d["copies"] = 1; seen[key] = d; out.append(d)
    out.sort(key=lambda d: (-d["score"], d["rank"]))
    return out[:limit]

def folders():
    base = Path(FILE_ROOT)
    return sorted([p.name for p in base.iterdir() if p.is_dir() and p.name not in SKIP_DIRS]) if base.exists() else []

UI = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>AI File Indexer</title><style>body{font-family:system-ui;max-width:900px;margin:auto;padding:16px;background:#111;color:#eee}
input,select,button{font-size:16px;padding:10px;border-radius:10px} .card{background:#1d1d24;padding:14px;border-radius:14px;margin:10px 0}
a{color:#8ab4ff} .muted{color:#aaa;font-size:13px} button{background:#6d4bd8;color:#fff;border:0}</style>
<h1>🗂️ AI File Indexer <span class=muted>v__V__</span></h1><p class=muted id=stats></p>
<div class=card><h3>Find a file</h3><input id=q size=40 placeholder="e.g. super bass, fishbeck pdf, xp drivers">
<button onclick=go()>Search</button><div id=out></div></div>
<div class=card><h3>Add a file (auto-sort)</h3><input type=file id=up>
<button onclick=upload()>Upload &amp; classify</button><div id=gate></div></div>
<script>
fetch('/api/stats').then(r=>r.json()).then(s=>stats.textContent=s.count+' files indexed · '+s.roots.join(' + '));
async function go(){out.innerHTML='Searching…';let r=await fetch('/api/search?q='+encodeURIComponent(q.value)).then(r=>r.json());
 out.innerHTML=r.results.map(f=>`<div class=card><b>${f.name}</b> <span class=muted>${(f.size/1048576).toFixed(1)} MB · ${f.folder} · ${f.copies} drive cop${f.copies>1?'ies':'y'} · match ${Math.round(f.score*100)}%</span><br><span class=muted>${f.rel}</span><br>${f.sensitive?'🔒 sensitive folder — download disabled here':'<a href="/api/download?id='+f.id+'">⬇ Download</a>'}</div>`).join('')||'No matches.'}
async function upload(){let fd=new FormData();fd.append('file',up.files[0]);
 let r=await fetch('/api/upload',{method:'POST',body:fd}).then(r=>r.json());showGate(r)}
function showGate(r){gate.innerHTML=`<div class=card>🤔 I think <b>${r.name}</b> belongs in <b>${r.proposed}</b>
 <span class=muted>(${r.why}, ${Math.round(r.confidence*100)}% confident)</span><br><br>
 <button onclick="confirm(${r.id},'${r.proposed}')">✅ OK, file it there</button>
 <select id=pick>${r.folders.map(f=>`<option ${f==r.proposed?'selected':''}>${f}</option>`).join('')}</select>
 <button onclick="confirm(${r.id},pick.value)">File in selected folder</button></div>`}
async function confirm(id,folder){let r=await fetch('/api/confirm',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({id,folder})}).then(r=>r.json());gate.innerHTML='<div class=card>'+(r.ok?'✅ Filed to '+r.filed_to:'⚠️ '+r.error)+'</div>'}
</script>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path); qs = parse_qs(u.query)
        if u.path == "/":
            b = UI.replace("__V__", VERSION).encode(); self.send_response(200)
            self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", len(b)); self.end_headers(); self.wfile.write(b)
        elif u.path == "/api/stats":
            c = init_db(); row = c.execute("SELECT COUNT(*) n FROM files").fetchone()
            self.send_json({"count": row["n"], "roots": ROOTS, "version": VERSION})
        elif u.path == "/api/search":
            self.send_json({"results": search(qs.get("q", [""])[0])})
        elif u.path == "/api/download":
            c = init_db(); r = c.execute("SELECT * FROM files WHERE id=?", (qs.get("id", ["0"])[0],)).fetchone()
            if not r or r["sensitive"]: return self.send_json({"error": "not available"}, 403)
            p = Path(r["root"]) / r["rel"]
            if not str(p.resolve()).startswith(str(Path(r["root"]).resolve())) or not p.is_file():
                return self.send_json({"error": "gone"}, 404)
            self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{p.name}"')
            self.send_header("Content-Length", p.stat().st_size); self.end_headers()
            with open(p, "rb") as fh: shutil.copyfileobj(fh, self.wfile, 1024*256)
        else: self.send_json({"error": "nope"}, 404)
    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/upload":
            length = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(length)
            m = re.search(rb'filename="([^"]+)"', body)
            if not m: return self.send_json({"error": "no file"}, 400)
            name = Path(m.group(1).decode(errors="ignore")).name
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
        init_db(); print(f"AI File Indexer v{VERSION} on :{PORT} roots={ROOTS}")
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
