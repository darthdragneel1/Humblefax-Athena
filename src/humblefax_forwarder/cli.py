"""Command-line interface for the HumbleFax incoming fax forwarder."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import asdict
from typing import Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import uvicorn

from .client import HumbleFaxClient
from .config import Settings
from .forwarder import FaxForwarder
from .poller import FaxPoller
from .server import create_app
from .store import ForwardedFaxStore


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _append_token_query(url: str, token: str) -> str:
    parsed = urlparse(url)
    query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query_params["token"] = token
    new_query = urlencode(query_params)
    return urlunparse(parsed._replace(query=new_query))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="humblefax-forwarder",
        description="Forward all incoming HumbleFax faxes to (833) 455-9540.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to a .env file (defaults to .env in current directory).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # serve
    serve_p = subparsers.add_parser(
        "serve",
        help="Run the FastAPI webhook receiver server.",
    )
    serve_p.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    serve_p.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")

    # poll
    poll_p = subparsers.add_parser(
        "poll",
        help="Poll HumbleFax GET /incomingFaxes and forward unseen faxes.",
    )
    poll_p.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Polling interval in seconds (overrides POLL_INTERVAL_SECONDS).",
    )
    poll_p.add_argument(
        "--since",
        type=int,
        default=None,
        help="Unix timestamp to backfill from on the first poll cycle.",
    )
    poll_p.add_argument(
        "--backfill-hours",
        type=float,
        default=None,
        help="Look back N hours from now on the first poll cycle.",
    )
    poll_p.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll cycle and exit.",
    )

    # forward
    fwd_p = subparsers.add_parser(
        "forward",
        help="Manually forward a single incoming fax ID immediately.",
    )
    fwd_p.add_argument("incoming_fax_id", help="HumbleFax incomingFaxId to forward.")
    fwd_p.add_argument(
        "--force",
        action="store_true",
        help="Re-forward even if the fax ID was already recorded as forwarded/skipped.",
    )

    # webhook
    wh_p = subparsers.add_parser(
        "webhook",
        help="Manage HumbleFax webhook registrations.",
    )
    wh_sub = wh_p.add_subparsers(dest="webhook_command", required=True)

    wh_sub.add_parser("list", help="List registered HumbleFax webhooks.")

    wh_reg = wh_sub.add_parser(
        "register",
        help="Register a webhook URL for IncomingFax.SendComplete.",
    )
    wh_reg.add_argument(
        "url",
        help="Public HTTPS/HTTP callback URL (e.g. https://example.com/webhook/humblefax).",
    )
    wh_reg.add_argument(
        "--append-secret",
        action="store_true",
        help="Append ?token=$WEBHOOK_SECRET to the registered URL if WEBHOOK_SECRET is set.",
    )

    wh_del = wh_sub.add_parser("delete", help="Delete a registered webhook by ID.")
    wh_del.add_argument("webhook_id", help="Webhook ID to delete.")

    # status
    status_p = subparsers.add_parser(
        "status",
        help="Show recent forwarding records from the local SQLite database.",
    )
    status_p.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of records to display (default: 20).",
    )

    return parser


def _make_client(settings: Settings) -> HumbleFaxClient:
    return HumbleFaxClient(
        access_key=settings.access_key,
        secret_key=settings.secret_key,
        base_url=settings.base_url,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    require_creds = args.command != "status"
    try:
        settings = Settings.from_env(args.env_file, require_credentials=require_creds)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    _configure_logging(settings.log_level)

    if args.command == "serve":
        app = create_app(settings=settings)
        uvicorn.run(app, host=args.host, port=args.port, log_level=settings.log_level.lower())
        return 0

    if args.command == "status":
        store = ForwardedFaxStore(settings.state_db_path)
        try:
            records = store.list_recent(limit=args.limit)
            print(
                json.dumps(
                    {
                        "state_db_path": str(settings.state_db_path),
                        "forward_to_number": settings.forward_to_number,
                        "count": len(records),
                        "records": records,
                    },
                    indent=2,
                )
            )
            return 0
        finally:
            store.close()

    if args.command == "webhook":
        with _make_client(settings) as client:
            if args.webhook_command == "list":
                webhooks = client.list_webhooks()
                print(json.dumps({"webhooks": webhooks}, indent=2))
                return 0
            if args.webhook_command == "register":
                target_url = args.url
                if args.append_secret:
                    if not settings.webhook_secret:
                        print(
                            "Configuration error: --append-secret requires WEBHOOK_SECRET to be set.",
                            file=sys.stderr,
                        )
                        return 2
                    target_url = _append_token_query(target_url, settings.webhook_secret)
                webhook = client.create_webhook(
                    target_url,
                    subscriptions=["IncomingFax.SendComplete"],
                )
                print(json.dumps({"webhook": webhook}, indent=2))
                return 0
            if args.webhook_command == "delete":
                result = client.delete_webhook(args.webhook_id)
                print(json.dumps(result, indent=2))
                return 0

    if args.command == "forward":
        store = ForwardedFaxStore(settings.state_db_path)
        try:
            with _make_client(settings) as client:
                forwarder = FaxForwarder(client, store, settings)
                result = forwarder.forward_fax(args.incoming_fax_id, force=args.force)
                print(json.dumps(asdict(result), indent=2))
                return 1 if result.outcome == "failed" else 0
        finally:
            store.close()

    if args.command == "poll":
        since_ts = args.since
        if args.backfill_hours is not None:
            if since_ts is not None:
                print(
                    "Argument error: pass either --since or --backfill-hours, not both.",
                    file=sys.stderr,
                )
                return 2
            since_ts = int(time.time() - (args.backfill_hours * 3600))

        interval = args.interval if args.interval is not None else settings.poll_interval_seconds
        if interval < 5:
            print("Argument error: --interval must be at least 5 seconds.", file=sys.stderr)
            return 2

        store = ForwardedFaxStore(settings.state_db_path)
        try:
            with _make_client(settings) as client:
                forwarder = FaxForwarder(client, store, settings)
                poller = FaxPoller(
                    client,
                    forwarder,
                    store,
                    poll_interval_seconds=interval,
                    overlap_seconds=settings.poll_overlap_seconds,
                )
                if args.once:
                    results = poller.poll_once(since=since_ts)
                    print(json.dumps([asdict(r) for r in results], indent=2))
                    return 1 if any(r.outcome == "failed" for r in results) else 0

                poller.run_forever(since=since_ts)
                return 0
        finally:
            store.close()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
