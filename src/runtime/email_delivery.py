"""Deliver pending notes and persist successful batches independently."""

import traceback


def send_pending_summaries(emailer, db, reporter, email_items=None) -> bool:
    items = list(email_items or [])
    unsent = db.get_unsent_lectures()
    if unsent:
        seen = {item["sub_id"] for item in items}
        for row in unsent:
            if row["sub_id"] not in seen:
                items.append({
                    "sub_id": row["sub_id"],
                    "course_title": row["course_title"],
                    "sub_title": row["sub_title"],
                    "date": row["date"],
                    "summary": row["summary"],
                })
                seen.add(row["sub_id"])
        reporter.email_recovered_unsent(len(unsent))

    if not (emailer and items):
        return True
    reporter.email_summary(len(items))
    try:
        sent = emailer.send(
            items,
            on_sent=lambda batch: db.mark_emailed_batch([item["sub_id"] for item in batch]),
        )
        if sent:
            return True
    except Exception:
        reporter.info("[Email] Failed to send:")
        traceback.print_exc()
    reporter.email_failed()
    return False
