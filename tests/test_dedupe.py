import os, sys, tempfile, pathlib
os.environ["INDEX_DB"]=tempfile.mktemp(suffix=".db")
os.environ["INDEX_FAH_GATE"]="0"
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import app
c=app.init_db()
rows=[("/mnt/onefive","00. Music/PVIII - S/07 Superbass.m4a","07 Superbass.m4a",6600000),
("/mnt/onetb","00. Music/PVIII - S/07 Superbass.m4a","07 Superbass.m4a",6600000),
("/mnt/onefive","00. Music/PVIII - S/TRNSFR/07 Superbass.m4a","07 Superbass.m4a",6630000),
("/mnt/onefive","00. Music/Other Song.m4a","Other Song.m4a",100)]
for root,rel,name,size in rows:
    c.execute("INSERT INTO files(root,rel,name,ext,size,mtime,folder,sensitive) VALUES(?,?,?,?,?,0,?,0)",
              (root,rel,name,".m4a",size,rel.split("/")[0]))
c.execute("INSERT INTO files_fts(files_fts) VALUES('rebuild')"); c.commit()
r=app.search("Super bass")
assert len(r)==1, r
assert r[0]["copies"]==1 and r[0]["drives"]==["ONETB"], r[0]  # ONETB-only since v1.4.0
assert "TRNSFR" not in r[0]["rel"] and r[0]["root"]=="/mnt/onetb"
assert len(r[0]["locations"])==1
html=app.UI
for needle in ["text-align:center","filepick","up.click()","Uploading","upstatus",
               "dlbtn","matchpct","paused for search","semantic model loads on demand","aria-label=\"Download ","prefers-color-scheme:light",
               "color-scheme:light dark","name=color-scheme","#1748b5","class=path"]:
    assert needle in html, needle
for gone in ["Show all","locations</summary>","Keyword search (CPU) for now","copies:",
             "⬇ Download","· match ","paused for AI","copies: ONEFIVE"]:
    assert gone not in html, gone
print("tests pass: ONETB-only search, ONETB primary, download icon button, auto light/dark")
