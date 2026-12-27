"""v1.5.1 Aero layout tests: no name header, filling grid, phone input fits."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("INDEX_DB", "/tmp/indexer-test-v151.db")
import app  # noqa: E402

html = app.UI
assert app.VERSION == "1.5.1", app.VERSION
assert "<h1>" not in html, "in-app name header must be gone"
assert "AI File Indexer <span" not in html
assert "grid-template-columns:minmax(0,2fr) minmax(330px,1fr)" in html
assert "repeat(auto-fill,minmax(min(340px,100%),1fr))" in html
assert ".searchrow{flex-wrap:nowrap}" in html
assert ".searchrow input{flex:1 1 auto;min-width:0;width:100%}" in html
assert "size=40" not in html, "fixed-size input caused phone overflow"
assert "max-width:900px" not in html
assert "prefers-color-scheme:light" in html  # auto light/dark kept
for keep in ('id=q', 'id=out', 'id=up', 'id=upbtn', 'id=stats', 'id=fold',
             'id=gate', 'onclick=go()', 'classifyFirst()'):
    assert keep in html, keep
print("ALL PASS v1.5.1 layout")
