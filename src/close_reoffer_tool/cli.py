from __future__ import annotations

import argparse
import json
import logging

from .clients import CloseClient, GeminiClient, TimelinesClient
from .config import get_settings
from .db import create_db_engine, init_db, session_scope
from .service import ReofferService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone Close re-offer tool")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="command", required=True)

    init_db_cmd = sub.add_parser("init-db", help="Create local tables")
    init_db_cmd.set_defaults(command="init-db")

    build_cmd = sub.add_parser("build", help="Build re-offer drafts and tasks")
    build_cmd.add_argument("--dry-run", action="store_true")
    build_cmd.add_argument("--limit", type=int, default=None)

    send_cmd = sub.add_parser("send", help="Send completed re-offer drafts")
    send_cmd.add_argument("--dry-run", action="store_true")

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
        service = ReofferService(
            settings=settings,
            session=session,
            close_client=CloseClient(settings),
            timelines_client=TimelinesClient(settings),
            gemini_client=GeminiClient(settings),
        )
        if args.command == "build":
            result = service.build(dry_run=args.dry_run, limit=args.limit)
        else:
            result = service.send_ready(dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False))
    return 0
