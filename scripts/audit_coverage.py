#!/usr/bin/env python3
"""Read-only comparison of published lectures, saved notes and delivery markers.

Only dates, counts and timing measurements are emitted. Course text, account
details, cookies and signed media URLs are never included in the report.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime
import io
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def caption_timing(segments):
    intervals = sorted(
        (max(0, int(segment["start_ms"])), max(0, int(segment["end_ms"])))
        for segment in segments if segment.get("text", "").strip()
    )
    intervals = [(start, end) for start, end in intervals if end >= start]
    if not intervals:
        return {"segments": 0}
    start, end = intervals[0]
    covered = 0
    gaps = []
    for next_start, next_end in intervals[1:]:
        if next_start > end:
            covered += end - start
            gaps.append((end / 1000, next_start / 1000))
            start, end = next_start, next_end
        else:
            end = max(end, next_end)
    covered += end - start
    return {
        "segments": len(intervals),
        "first_second": intervals[0][0] / 1000,
        "last_second": end / 1000,
        "captioned_seconds": covered / 1000,
        "max_internal_gap_seconds": max((b - a for a, b in gaps), default=0),
        "gaps_over_five_minutes": [[a, b] for a, b in gaps if b - a > 300],
    }


def within_window(lecture, since, through):
    try:
        recorded = date.fromisoformat(lecture.get("date", ""))
    except ValueError:
        return False
    return since <= recorded <= through


def login():
    from src.api.icourse import ICourseClient
    from src.api.webvpn import SecondFactorError, WebVPNSession
    for attempt in range(1, 11):
        vpn = WebVPNSession()
        try:
            with redirect_stdout(io.StringIO()):
                vpn.login()
                vpn.authenticate_icourse()
                if not ICourseClient(vpn).check_alive():
                    raise RuntimeError("iCourse session is not ready")
            print("[Coverage audit] School authentication succeeded", flush=True)
            return vpn
        except SecondFactorError:
            vpn.session.close()
            raise SystemExit("School second-factor authentication needs attention") from None
        except Exception as error:
            vpn.session.close()
            print(f"[Coverage audit] Login attempt {attempt}/10: {type(error).__name__}", flush=True)
            if attempt == 10:
                raise SystemExit("School authentication remained unavailable") from None
            time.sleep(5)


def published_stream(client, course_id, sub_id):
    """Only inspect media explicitly exposed by a successful public playback API.

    Do not use the application's fallback paths for unreleased/review-gated
    recordings: an unsuccessful API response is an audit limitation.
    """
    response = client.vpn.get(
        client.base_url + "/courseapi/v3/portal-home-setting/get-sub-info",
        params={"course_id": course_id, "sub_id": sub_id}, timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != 0:
        return None, "playback_not_released_or_not_authorized"
    info = result.get("data") or {}
    videos = info.get("video_list") or {}
    videos = videos.values() if isinstance(videos, dict) else videos
    urls = [video.get("preview_url") for video in videos if isinstance(video, dict)]
    urls.extend(value for value in (info.get("playurl") or {}).values() if isinstance(value, str))
    url = next((value for value in urls if isinstance(value, str)
                and urlparse(value).scheme in ("http", "https")
                and urlparse(value).path.lower().endswith(".mp4")), None)
    if url is None:
        return None, "no_published_media_url"
    now = info.get("now")
    now = int(now) if str(now).isdigit() else None
    signed = client.sign_video_url(url, now=now)
    return client.get_stream_params(signed), "ready"


def probe_duration(stream):
    url, headers = stream
    try:
        process = subprocess.run([
            "ffprobe", "-v", "error", "-probesize", "1048576",
            "-analyzeduration", "1000000", "-headers", headers,
            "-show_entries", "format=duration", "-of", "json", url,
        ], capture_output=True, text=True, timeout=20)
        if process.returncode:
            return {"status": "probe_failed"}
        duration = float(json.loads(process.stdout)["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            return {"status": "invalid_duration"}
        return {"status": "ok", "duration_seconds": round(duration, 2)}
    except subprocess.TimeoutExpired:
        return {"status": "probe_timed_out"}
    except (KeyError, ValueError, OSError):
        return {"status": "probe_unavailable"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--since", type=date.fromisoformat, required=True)
    parser.add_argument("--through", type=date.fromisoformat)
    args = parser.parse_args()
    through = args.through or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if not args.database.is_file() or through < args.since:
        parser.error("a saved database and a valid date window are required")

    from src.api.icourse import ICourseClient
    from src.runtime import config
    if not config.COURSE_IDS:
        parser.error("COURSE_IDS is required")
    conn = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    client = ICourseClient(login())
    reports = []
    futures = []
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for course_id in config.COURSE_IDS:
                print(f"[Coverage audit] Checking course {course_id}", flush=True)
                try:
                    if not client.check_alive():
                        client.vpn.session.close()
                        client = ICourseClient(login())
                    with redirect_stdout(io.StringIO()):
                        detail = client.get_course_detail(course_id)
                except Exception as error:
                    reports.append({"course_id": course_id, "error": type(error).__name__})
                    continue
                stored = {row["sub_id"]: dict(row) for row in conn.execute(
                    "SELECT sub_id, sub_title, date, length(transcript) AS transcript_chars, "
                    "length(summary) AS summary_chars, processed_at IS NOT NULL AS processed, "
                    "emailed_at IS NOT NULL AS marked_emailed, error_stage "
                    "FROM lectures WHERE course_id=?", (course_id,),
                )}
                report = {"course_id": course_id, "title": detail["title"], "lectures": []}
                due = [lecture for lecture in detail["lectures"]
                       if within_window(lecture, args.since, through)]
                report["future_count"] = sum(lecture.get("date", "") > through.isoformat()
                                             for lecture in detail["lectures"])
                titles = Counter(lecture["sub_title"] for lecture in due)
                report["duplicate_titles"] = {title: count for title, count in titles.items() if count > 1}
                for lecture in sorted(due, key=lambda item: (item["date"], item["sub_title"])):
                    sub_id = str(lecture["sub_id"])
                    saved = stored.get(sub_id)
                    record = {
                        "sub_id": sub_id, "title": lecture["sub_title"], "date": lecture["date"],
                        "has_playback": lecture["has_playback"], "saved": saved,
                    }
                    report["lectures"].append(record)
                    status_counts = dict(conn.execute(
                        "SELECT ocr_status, count(*) FROM ppt_pages WHERE sub_id=? GROUP BY ocr_status",
                        (sub_id,),
                    ).fetchall())
                    record["saved_ppt_status_counts"] = status_counts
                    record["saved_ppt_last_second"] = conn.execute(
                        "SELECT max(created_sec) FROM ppt_pages WHERE sub_id=?", (sub_id,),
                    ).fetchone()[0]
                    if not lecture["has_playback"]:
                        continue
                    try:
                        segments = client.get_transcript_segments(sub_id)
                        record["current_official_caption_status"] = "available" if segments else "unavailable"
                        if segments:
                            record["current_official_caption_timing"] = caption_timing(segments)
                            text = " ".join(segment["text"] for segment in segments)
                            record["current_official_caption_chars"] = len(text)
                            previous = conn.execute("SELECT transcript FROM lectures WHERE sub_id=?", (sub_id,)).fetchone()
                            record["stored_text_matches_current_official"] = bool(previous and previous[0] == text)
                        record["current_ppt_count"] = len(client.get_ppt_list(course_id, sub_id))
                    except Exception as error:
                        record["caption_or_ppt_probe_error"] = type(error).__name__
                    try:
                        with redirect_stdout(io.StringIO()):
                            stream, status = published_stream(client, course_id, sub_id)
                        if stream:
                            futures.append((record, pool.submit(probe_duration, stream)))
                        else:
                            record["media_probe"] = {"status": status}
                    except Exception as error:
                        record["media_probe"] = {"status": type(error).__name__}
                expected_ids = {str(lecture["sub_id"]) for lecture in due}
                report["stored_notes_not_in_current_due_list"] = [
                    row for sub_id, row in stored.items()
                    if args.since.isoformat() <= (row["date"] or "") <= through.isoformat()
                    and sub_id not in expected_ids
                ]
                reports.append(report)
            for record, future in futures:
                record["media_probe"] = future.result()
                duration = record["media_probe"].get("duration_seconds")
                timing = record.get("current_official_caption_timing", {})
                if duration and timing.get("segments"):
                    timing["tail_gap_seconds"] = round(max(0, duration - timing["last_second"]), 2)
                    timing["caption_end_fraction"] = round(timing["last_second"] / duration, 4)
    finally:
        client.vpn.session.close()
        conn.close()
    print("COVERAGE_WINDOW=" + json.dumps({"since": args.since.isoformat(), "through": through.isoformat()}))
    for report in reports:
        print("COVERAGE_COURSE=" + json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
