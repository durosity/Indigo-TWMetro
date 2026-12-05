# Changelog

## v1.00.0 — 2026-12-05

First public release.

- Metro Station / Platform device with station and platform pickers, optional destination filter and 1–5 trains
- Always (active hours) or On demand live-update modes, with local countdowns between polls
- "Live data unavailable" status when the Nexus feed is empty network-wide, distinct from "No trains"
- Brief proxy errors retried quietly; an error is logged only after 3 consecutive failures, then exponential backoff
- Train Due Within and Live Data Unavailable triggers; Start/Stop Live Updates and Refresh Now actions
- Live data via the community Tyne and Wear Metro API proxy
