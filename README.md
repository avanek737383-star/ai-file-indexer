# AI File Indexer

Metadata index + search/download + upload auto-sort gate over Andrew's
ONEFIVE/ONETB drives. Stdlib-only Python, SQLite FTS5.

**Canonical instance: Dan PC** (`fedora`, OptiPlex 9020) — declared canonical
Dec 21, 2026. The original NUC copy was retired to a dated cold-backup
archive that day; Dan is the only live instance.

- URL: https://fedora.taile72a68.ts.net:8517/ (Tailscale Serve HTTPS,
  tailnet-only; plain HTTP on the tailnet IP still answers for health checks)
- Service Launcher: listed in the NUC hub (https://nucwol3-ssd.taile72a68.ts.net:8462/)
- Run: systemd user service `ai-file-indexer.service` on Dan (linger on,
  auto-returns after reboot), app binds :8517, roots `/mnt/onefive:/mnt/onetb`
- Freshness: nightly rescan + prune via `ai-file-indexer-rescan.timer`
  (3:30 AM ET, Persistent=true) POSTing `/api/rescan`; result JSON lands in
  the user journal. Prune only touches roots actually walked, so an
  unmounted drive never wipes its index rows.
- Uploads: staging + classifier proposes a numbered folder; nothing is
  filed until Andrew confirms or picks manually (confirmation gate).
- Sensitive folders (Important / Product Keys / Counseling): download
  disabled by design.
- Version: see VERSION.

## History
- v1.5.1 (Dec 27 2026): Aero app-ification layout only — in-app name
  header removed, window-filling two-column desktop grid with
  multi-column results scrolling inside the panel, single column on
  phone, phone search input overflow fixed. No function/data changes.
- v1.5.0 (Dec 26 2026): shared semantic embedding endpoint
  `POST /api/embed` (local Ollama `all-minilm`, 384-dim) powering Service
  Launcher meaning-based search ("listen to songs" finds the Jukebox).
  The folding gate does the full dance: embed request pauses FAH (only a
  pause it owns; manual pauses untouched), model loads on demand with
  keep_alive = 5-minute idle window, each request resets the timer, idle
  expiry explicitly unloads the model then resumes folding; the fail-safe
  timer unloads too. Model unavailable = 503 with folding untouched.
  Limits: <=64 texts, <=500 chars each, <=64 KB body. File search stays
  FTS5 keyword on CPU and never loads the model.
- v1.0.0 (Dec 19, 2026): built on NUC; moved to Dan Dec 20 after its SSD
  rebuild; 128k files, search/download/upload-gate verified.
- v1.1.0 (Dec 21, 2026): Dan declared canonical; nightly rescan timer +
  prune of vanished files; Tailscale Serve HTTPS; Service Launcher entry.
- v1.2.0 (Dec 21 2026): UTF-8 charset in header + meta (Safari mojibake
  fix: emoji/middots rendered as weird characters); AI-activity folding
  gate — a search/upload query pauses Dan's FAH GPU folding, each query
  resets a 5-minute idle timer, then the AI model unloads and folding
  resumes. Honest state: search is FTS5 keyword on CPU, no GPU model is
  loaded yet; the unload hook is ready for the semantic upgrade. Only
  resumes folding the indexer itself paused (manual pause untouched);
  `ai-file-indexer-fah-failsafe.timer` resumes after the deadline even if
  the indexer dies. UI shows folding status + resume countdown.
  xmrig CPU mining is never touched by the gate.
