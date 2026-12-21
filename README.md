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
- v1.0.0 (Dec 19, 2026): built on NUC; moved to Dan Dec 20 after its SSD
  rebuild; 128k files, search/download/upload-gate verified.
- v1.1.0 (Dec 21, 2026): Dan declared canonical; nightly rescan timer +
  prune of vanished files; Tailscale Serve HTTPS; Service Launcher entry.
