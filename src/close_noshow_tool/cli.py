from __future__ import annotations

import argparse
import json
import logging

from .clients import CloseClient, GoogleCalendarClient
from .config import get_settings
from .db import create_db_engine, init_db, session_scope
from .service import NoShowService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone Close no-show automation tool")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="command", required=True)

    init_db_cmd = sub.add_parser("init-db", help="Create local tables")
    init_db_cmd.set_defaults(command="init-db")

    sync_cmd = sub.add_parser("sync", help="Detect no-shows and release completed automation tasks")
    sync_cmd.add_argument("--dry-run", action="store_true")
    sync_cmd.add_argument("--limit", type=int, default=None)

    cleanup_cmd = sub.add_parser("cleanup-duplicates", help="Close duplicate automation tasks for one lead")
    cleanup_cmd.add_argument("--lead-id", required=True)
    cleanup_cmd.add_argument("--dry-run", action="store_true")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, str(args.log_level).upper(), logging.INFO))

    settings = get_settings()
    engine = create_db_engine(settings)
    init_db(engine)

    if args.command == "init-db":
        print(json.dumps({"status": "ok"}))
        return 0

    with session_scope(engine) as session:
        service = NoShowService(
            settings=settings,
            session=session,
            close_client=CloseClient(settings),
            gcal_client=GoogleCalendarClient(settings),
        )
        if args.command == "sync":
            result = service.sync(dry_run=args.dry_run, limit=args.limit)
        else:
            result = service.cleanup_duplicates(lead_id=args.lead_id, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False))
    return 0
