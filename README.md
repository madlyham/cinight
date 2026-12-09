# Cinight

**Cinight** (Cinema + Night) is a lightweight, self-hosted web companion for **Jellyfin**, **Radarr**, **Sonarr**, and **Bazarr**.

## Features
- **Permanent Watch Vault:** Syncs live from Jellyfin and keeps your watch history forever (even after Maintainerr deletes watched files).
- **1–10 Ratings + Structured Anti-Profile:** Rate per movie installment (with TMDB franchise arcs) and per TV season, plus log positive traits (*strict game rules*, *unreliable narrator*) and hard drop reasons (*cheating subplot*, *snail pacing*).
- **Trope Firewall:** Pairs TMDB metadata/keywords with the free **DoesTheDogDie (DTDD) API** (cached 30 days in SQLite) to flag dealbreaker tropes before anything touches your downloader.
- **Pitch Cards + Human Approval Gate:** Clean Pitch Cards with **`Approve → Radarr/Sonarr`** and **`Kill + Reason`** buttons that feed straight back into your taste rubric.
- **Series Radar (Wait Until Season Finishes Airing):** Tracks mid-watch and ongoing shows, refusing to queue TV seasons until all episodes have aired plus a safety buffer.
- **Movie Night Partner Chat (Google AI Studio Free API):** Strictly bounded to 2 typed commands (`save_rating`, `create_download_request`) — zero shell access, zero host media mounts, zero autonomous downloads.

## Quick Start
1. Copy `.env.example` to `.env` (`chmod 600 .env`) and fill in your local Jellyfin, Radarr, Sonarr, TMDB, Gemini, and optional DTDD keys.
2. Copy `docker-compose.example.yml` to `docker-compose.yml` and ensure the external Docker network matches your media stack.
3. Run `docker compose up -d --build` and open `http://<your-tailscale-host>:8088`.
