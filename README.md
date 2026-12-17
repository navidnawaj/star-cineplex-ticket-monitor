# Star Cineplex Ticket Release Monitor

Monitors Star Cineplex (`starcineplex.com`) for newly released tickets/showtimes and sends instant **Email** and **SMS** alerts.

## How It Works (Senior Scraper Architecture)
- **Direct API Scraping (`api.kichole.com`)**: `starcineplex.com` is a client-side Next.js app that loads showtimes from `https://api.kichole.com/inventory/api/shows?movieId=...`. Polling the JSON API directly avoids headless browser overhead and reduces bandwidth by >95%.
- **Anti-Block Protections**:
  - Randomized polling jitter (`30s ± 25%` by default — respects Cloudflare's `s-maxage=5` edge cache).
  - Conditional HTTP requests (`ETag` / `If-None-Match` & `If-Modified-Since` -> `304 Not Modified`).
  - Realistic Chrome/Edge browser headers + optional `curl_cffi` Chrome TLS fingerprint impersonation.
  - Exponential backoff on `429` (respecting `Retry-After`) and automatic cooldown on `403` / Cloudflare challenges.
  - Optional HTTP/SOCKS5 proxy support (`PROXY_URL`).
- **Zero-Duplicate State Tracking**: Persists notified show IDs atomically in `state.json`, alerting on newly released showtimes or sold-out shows that restock.

## Setup
1. Copy `.env.example` to `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Edit `.env` with your Email (e.g. Gmail App Password) and SMS credentials (Twilio or a Bangladesh HTTP SMS gateway like BulkSMSBD/SSLWireless).
3. *(Optional, recommended for Cloudflare TLS fingerprint matching)*:
   ```powershell
   pip install -r requirements.txt
   pip install curl_cffi
   ```

## Testing & Running
- **Run unit & integration tests**:
  ```powershell
  python -m unittest discover -s tests -v
  ```
- **Single live check (dry-run, no Email/SMS sent)**:
  ```powershell
  python monitor.py --once --dry-run
  ```
- **Simulate a ticket release (dry-run)**:
  ```powershell
  python monitor.py --simulate-release --dry-run
  ```
- **Send a real test Email & SMS using your `.env` credentials**:
  ```powershell
  python monitor.py --test-notify
  ```
- **Start continuous monitoring**:
  ```powershell
  python monitor.py
  ```
