# Public Browser Mirror (MVP)

A small remote Chromium browser exposed through a web UI. FastAPI hosts the API/UI; Playwright controls Chromium. The public page is a screenshot-based remote viewport with click, keyboard, and scroll forwarding.

> **Important:** This is an MVP, not a hardened public browsing service. Keep access-token protection enabled, deploy behind HTTPS, and do not expose it to anonymous users. Do not use it for banking, passwords, or sensitive sessions. The included SSRF checks are best-effort, not a complete security boundary.

## Features

- Remote Chromium session per connected user (in-memory sessions)
- Navigate to HTTP/HTTPS sites
- Screenshot polling (~1.2 seconds)
- Click, type, Enter/Backspace, scroll, back/forward/reload
- Session inactivity cleanup
- Access-token authentication
- Basic outbound URL / DNS guard

## Run locally (Docker)

1. Install Docker Desktop.
2. Copy `.env.example` to `.env` and set a long secret.
3. Build and run:

```bash
docker build -t public-browser-mirror .
docker run --rm -p 10000:10000 --env-file .env public-browser-mirror
```

4. Open http://localhost:10000 and enter the `BROWSER_ACCESS_TOKEN` value from `.env`.

## Run locally (Python)

Requires Python 3.10+ and Linux dependencies for Chromium, or use Docker for the most reproducible setup.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

Set environment variables:

**PowerShell**
```powershell
$env:BROWSER_ACCESS_TOKEN="replace-with-a-long-random-secret"
$env:PLAYWRIGHT_HEADLESS="true"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**macOS/Linux**
```bash
export BROWSER_ACCESS_TOKEN="replace-with-a-long-random-secret"
export PLAYWRIGHT_HEADLESS=true
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000.

## Deploy to Render

### Blueprint (recommended)

1. Push this repository to GitHub.
2. In Render, choose **New → Blueprint** and select the repository.
3. Render reads `render.yaml`, builds the Docker image, and generates `BROWSER_ACCESS_TOKEN`.
4. Open the deployed `https://<service>.onrender.com` URL.
5. In the service's Environment page, reveal/copy `BROWSER_ACCESS_TOKEN` and enter it in the browser UI.

### Manual Docker Web Service

- Runtime: Docker
- Dockerfile: `Dockerfile`
- Health check path: `/health`
- Environment variables:
  - `BROWSER_ACCESS_TOKEN`: long random secret (required)
  - `SESSION_TTL_SECONDS`: `1800`
  - `MAX_SESSIONS`: `5`
  - `PLAYWRIGHT_HEADLESS`: `true`

The service listens on `$PORT` (default 10000).

## API

All `/api/*` endpoints require `X-Access-Token`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/sessions` | Create a browser session |
| POST | `/api/sessions/{id}/navigate` | Navigate to URL |
| GET | `/api/sessions/{id}/screenshot` | Current JPEG screenshot |
| POST | `/api/sessions/{id}/click` | Click at 1365×850 viewport coordinates |
| POST | `/api/sessions/{id}/scroll` | Scroll |
| POST | `/api/sessions/{id}/type` | Type text |
| POST | `/api/sessions/{id}/key` | Press Playwright keyboard key |
| POST | `/api/sessions/{id}/back` | Back |
| POST | `/api/sessions/{id}/forward` | Forward |
| POST | `/api/sessions/{id}/reload` | Reload |
| DELETE | `/api/sessions/{id}` | Close session |

## Current limitations

- Screenshot polling is not video streaming; expect latency and bandwidth usage.
- The UI uses a fixed 1365×850 remote viewport scaled to the browser panel.
- Session state is in memory. Restarting/redeploying the service closes all sessions.
- One Render instance only; no cross-instance session routing.
- No file upload/download, clipboard, audio, video, multiple tabs, cookies export, or persistent profiles.
- The DNS/IP guard is defense-in-depth only. Chromium subresources, redirects, DNS rebinding, IPv6 edge cases, and proxy/network behavior need additional isolation before production.
- A shared access token grants access to create sessions. For a multi-user production product, add user accounts, rate limits, per-user quotas, audit logs, and stronger network egress controls.
- Render instance sizing matters: Chromium is memory-intensive. Start with a paid instance and low `MAX_SESSIONS`; monitor memory before increasing concurrency.

## Production hardening checklist

1. Replace shared token with per-user authentication and session ownership.
2. Enforce outbound network policy at container/network level (block RFC1918, loopback, link-local, metadata endpoints, private IPv6 and internal DNS); do not rely only on app-level URL validation.
3. Add rate limiting and maximum navigation/page lifetime.
4. Add per-session CPU/memory limits and a worker queue.
5. Disable downloads, permissions, camera/microphone, and dangerous browser capabilities unless explicitly needed.
6. Add CSRF/origin protections if cookie authentication is introduced.
7. Add structured logs without recording page contents or credentials.
