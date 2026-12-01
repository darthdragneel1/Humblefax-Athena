# HumbleFax Incoming Fax Forwarder

A Python application that automatically forwards all incoming HumbleFax faxes to `(833) 455-9540` (`18334559540`) using the [HumbleFax REST API](https://api.humblefax.com/).

It supports both:
1. **Real-time Webhook Mode (`serve`)** — receives `IncomingFax.SendComplete` webhook events via FastAPI, returns `200 OK` immediately, and forwards the fax in the background.
2. **Polling Mode (`poll`)** — periodically polls `GET /incomingFaxes` with an overlap window and SQLite cursor (useful behind firewalls or as a fallback alongside webhooks).

Both modes share a SQLite state store (`humblefax_forwarder.db`) so every incoming fax ID is forwarded at most once, even if webhooks retry or webhook + polling modes run simultaneously.

---

## HumbleFax API Details Used

Built directly against the official specification at `https://api.humblefax.com/`:

- **Authentication**: HTTP Basic Auth (`HUMBLEFAX_ACCESS_KEY` as username, `HUMBLEFAX_SECRET_KEY` as password).
- **Rate Limiting**: HumbleFax enforces **5 requests/second** (exceeding triggers a 60-second IP block). The client paces requests at **4 req/sec** and retries `429` / `5xx` responses with exponential backoff.
- **Endpoints**:
  - `GET /incomingFax/{incomingFaxId}` — fetch incoming fax metadata.
  - `GET /incomingFax/{incomingFaxId}/download?fileFormat=pdf` — download the incoming fax PDF (checked against HumbleFax's 50 MB / `52,428,800` byte limit).
  - `GET /incomingFaxes` — search inbound faxes by Unix timestamp range (`timeFrom`, `timeTo`).
  - `POST /quickSendFax` — send the downloaded PDF via `multipart/form-data` (`jsonData` + file attachment) to `[18334559540]`.
  - `POST /webhook`, `GET /webhooks`, `DELETE /webhook/{webhookId}` — manage `IncomingFax.SendComplete` webhook subscriptions.
- **Safety Guards**:
  - **Loop prevention**: Skips forwarding if an incoming fax's `toNumber` or configured `HUMBLEFAX_FROM_NUMBER` matches `FORWARD_TO_NUMBER` (`18334559540`).
  - **Idempotency**: Atomically claims each `incoming_fax_id` in SQLite before downloading/sending.
  - **Webhook responsiveness**: Acknowledges valid webhook POSTs immediately with HTTP `200` (HumbleFax revokes webhooks after 24 hours of persistent non-2xx failures).

---

## Setup

### 1. Create and activate the virtual environment

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install ".[dev]"
```

### 2. Configure credentials

Copy `.env.example` to `.env` and fill in your HumbleFax API keys (generated in the HumbleFax dashboard under **API / Developer**):

```bash
cp .env.example .env
```

```env
HUMBLEFAX_ACCESS_KEY=your_access_key
HUMBLEFAX_SECRET_KEY=your_secret_key
FORWARD_TO_NUMBER=18334559540
```

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `HUMBLEFAX_ACCESS_KEY` | *(required)* | HumbleFax API Access Key (Basic Auth username). |
| `HUMBLEFAX_SECRET_KEY` | *(required)* | HumbleFax API Secret Key (Basic Auth password). |
| `FORWARD_TO_NUMBER` | `18334559540` | Destination fax number (`(833) 455-9540`). Accepts 10-digit or `1`-prefixed 11-digit formats. |
| `HUMBLEFAX_FROM_NUMBER` | `13133705660` | Fallback sender fax number (`(313) 370-5660`). Used if HumbleFax rejects external `fromNumber` values or if `TRY_ORIGINAL_FROM_NUMBER=false`. |
| `TRY_ORIGINAL_FROM_NUMBER` | `true` | Attempts to send with the original incoming fax's `fromNumber`; if HumbleFax returns HTTP 400 (because `QuickSendFax` only allows account-assigned numbers), automatically falls back to `HUMBLEFAX_FROM_NUMBER` (`13133705660`) and preserves the original sender number/name in `fromName`. |
| `HUMBLEFAX_BASE_URL` | `https://api.humblefax.com` | HumbleFax API base URL. |
| `STATE_DB_PATH` | `./humblefax_forwarder.db` | SQLite database path for deduplication and polling state. |
| `INCLUDE_COVERSHEET` | `false` | Set `true` to include a summary coversheet on forwarded faxes. |
| `FORWARD_PARTIAL_FAXES` | `true` | Forward faxes with status `"partial fax received"` (`false` skips them). |
| `FAX_RESOLUTION` | `Fine` | Outbound fax resolution (`Fine` or `Standard`). |
| `FAX_PAGE_SIZE` | `Letter` | Outbound page size (`Letter`, `Legal`, `A4`, `B4`). |
| `WEBHOOK_SECRET` | *(empty)* | Optional shared secret token checked against `?token=` or `X-Webhook-Token` on `POST /webhook/humblefax`. |
| `POLL_INTERVAL_SECONDS` | `30` | Interval between poll cycles (minimum `5`). |
| `POLL_OVERLAP_SECONDS` | `300` | Lookback overlap window on each poll cycle to avoid missing delayed faxes. |
| `MAX_RETRY_ATTEMPTS` | `5` | Maximum automatic retry attempts for a failed fax before skipping re-claims. |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Usage

All commands are exposed via `humblefax-forwarder` (or `python -m humblefax_forwarder`). Pass `--env-file /path/to/.env` before the subcommand if your `.env` file is elsewhere.

### Option A: Real-Time Webhook Server (Recommended)

1. Start the webhook server:
   ```bash
   humblefax-forwarder serve --host 0.0.0.0 --port 8000
   ```
   Endpoints exposed:
   - `GET /health` — returns `{"status": "ok", "forward_to": 18334559540}`
   - `POST /webhook/humblefax` — handles `IncomingFax.SendComplete` events

2. Register your public HTTPS URL with HumbleFax (note: HumbleFax rejects URLs resolving to private/privileged IP ranges; use a public domain, reverse proxy, or tunnel):
   ```bash
   humblefax-forwarder webhook register https://your-domain.example.com/webhook/humblefax
   ```
   If `WEBHOOK_SECRET` is configured, pass `--append-secret` to append `?token=$WEBHOOK_SECRET` automatically:
   ```bash
   humblefax-forwarder webhook register https://your-domain.example.com/webhook/humblefax --append-secret
   ```

3. Manage webhooks:
   ```bash
   humblefax-forwarder webhook list
   humblefax-forwarder webhook delete <webhook_id>
   ```

### Option B: Polling Mode (No Public URL Required)

Run the continuous polling daemon:

```bash
humblefax-forwarder poll
```

On its first run (with no saved cursor), the poller anchors its cursor at the current timestamp so it does not re-send historical faxes. To backfill recent faxes on startup:

```bash
# Backfill the last 24 hours, then continue polling
humblefax-forwarder poll --backfill-hours 24

# Or run a single poll cycle from a specific Unix timestamp and exit
humblefax-forwarder poll --since 1705092000 --once
```

### Manual Forward & Status Inspection

Forward a specific incoming fax ID immediately:

```bash
humblefax-forwarder forward 54321
# Or force re-sending an already recorded ID:
humblefax-forwarder forward 54321 --force
```

Inspect recent forwarding records stored in SQLite (does not require HumbleFax API credentials):

```bash
humblefax-forwarder status --limit 20
```

---

## Docker & GitHub Container Registry (Office Server Deployment)

This repository includes a `Dockerfile`, `docker-compose.yml`, and a GitHub Actions workflow (`.github/workflows/docker-publish.yml`) that runs `pytest` and publishes a multi-arch (`linux/amd64`, `linux/arm64`) container image to **GitHub Container Registry (`ghcr.io`)** on every push to `main` or `v*` tag.

The container defaults to **`poll` mode**, so it runs cleanly on a local office server behind NAT/firewalls without opening any inbound ports.

### 1. Push this repo to GitHub to build & publish the image

```bash
# Option A: Using GitHub CLI
gh auth login
gh repo create humblefax-athena --private --source=. --push

# Option B: Using an existing empty GitHub repository
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/humblefax-athena.git
git push -u origin main
```

Once pushed, GitHub Actions will run tests and publish:

```text
ghcr.io/YOUR_GITHUB_USERNAME/humblefax-athena:latest
```

### 2. Authenticate Docker on your local office server (for private repos)

If your GitHub repository/package is **private**, create a GitHub Personal Access Token (classic) with the `read:packages` scope and log in on your office server:

```bash
echo "YOUR_GHCR_PAT" | docker login ghcr.io -u YOUR_GITHUB_USERNAME --password-stdin
```

*(If you mark the package as **Public** under GitHub → Packages → Package settings, no `docker login` is needed on the office server.)*

### 3. Run on the local office server with Docker Compose

Copy `docker-compose.yml` onto your office server, set `image:` (or `HUMBLEFAX_IMAGE`) to `ghcr.io/YOUR_GITHUB_USERNAME/humblefax-athena:latest`, and fill in your `HUMBLEFAX_ACCESS_KEY` and `HUMBLEFAX_SECRET_KEY` either directly in `docker-compose.yml` or in a `.env` file alongside it:

```bash
export HUMBLEFAX_IMAGE=ghcr.io/YOUR_GITHUB_USERNAME/humblefax-athena:latest
docker compose pull
docker compose up -d
```

Or run directly with `docker run`:

```bash
docker run -d \
  --name humblefax-forwarder \
  --restart unless-stopped \
  --env-file .env \
  -v humblefax_data:/data \
  ghcr.io/YOUR_GITHUB_USERNAME/humblefax-athena:latest
```

### 4. Useful Docker operations

```bash
# View live forwarding logs
docker logs -f humblefax-forwarder

# Inspect recent forwarded faxes in the persistent /data SQLite DB
docker exec humblefax-forwarder humblefax-forwarder status --limit 20

# Pull the latest image from GitHub and restart
docker compose pull && docker compose up -d

# Optional: run the FastAPI webhook server instead (if exposed via reverse proxy/tunnel)
docker compose --profile webhook up -d humblefax-webhook
```

---

## Project Structure

```
.
├── .dockerignore
├── .env.example
├── .github/workflows/
│   └── docker-publish.yml
├── .gitignore
├── Dockerfile
├── README.md
├── docker-compose.yml
├── pyproject.toml
├── src/humblefax_forwarder/
│   ├── __init__.py
│   ├── __main__.py
│   ├── cli.py          # CLI subcommands (serve, poll, forward, webhook, status)
│   ├── client.py       # HumbleFax REST API client with rate limiting & retries
│   ├── config.py       # Environment config & US/CA fax number normalization
│   ├── forwarder.py    # Download, loop protection, and quickSendFax orchestration
│   ├── poller.py       # Polling fallback daemon with overlap window & cursor
│   ├── server.py       # FastAPI webhook receiver
│   └── store.py        # SQLite state store for idempotency & polling cursor
└── tests/
    ├── test_client.py
    ├── test_config.py
    ├── test_forwarder.py
    ├── test_poller.py
    ├── test_server.py
    └── test_store.py
```

---

## Running Tests

```bash
.venv/bin/pytest -v
```
