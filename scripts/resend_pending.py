#!/usr/bin/env python3
"""Resend saved, unemailed notes without logging into iCourse or calling an LLM."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api.emailer import Emailer
from src.data.database import Database
from src.runtime import config
from src.runtime.email_delivery import send_pending_summaries
from src.runtime.reporter import Reporter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("database does not exist")
    for name in ("SMTP_EMAIL", "SMTP_PASSWORD", "RECEIVER_EMAIL"):
        if not getattr(config, name):
            parser.error(f"{name} is required")
    db = Database(str(args.database))
    try:
        print(f"[Email recovery] Pending lectures: {len(db.get_unsent_lectures())}", flush=True)
        sent = send_pending_summaries(Emailer(), db, Reporter())
        remaining = len(db.get_unsent_lectures())
        print(f"[Email recovery] Remaining unsent lectures: {remaining}", flush=True)
        if not sent or remaining:
            raise SystemExit(1)
    finally:
        db.conn.close()


if __name__ == "__main__":
    main()
