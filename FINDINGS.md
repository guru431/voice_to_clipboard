# Findings — voice_to_clipboard
Side observations, `open` only. Review monthly. Stale >90 days → alert.
Newest first. Done entries are deleted (the trail is in `git log`); rejected ones move to [FINDINGS-archive.md](FINDINGS-archive.md).

## 2026-12-25 · Migrate the service health probe to HTTPS [P2]
**Context:** The Debian release now binds the application to loopback behind its HTTPS proxy.
**What:** The scheduled monitoring check still connects to TCP port 43171 from another host. That connection fails while `/vtc/health` returns HTTP 200.
**Proposal:** Monitor `/vtc/health` through the HTTPS proxy and require HTTP 200 with `{"ok": true}`.
**Status:** open
