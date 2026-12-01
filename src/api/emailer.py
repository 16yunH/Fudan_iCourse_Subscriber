import re
import smtplib
import ssl
import time
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Callable
import requests
from io import BytesIO
from PIL import Image
from collections import OrderedDict
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.mime.application import MIMEApplication
from email.policy import SMTP
from html import escape
from email.utils import formataddr
from urllib.parse import quote

import markdown
from pygments.formatters import HtmlFormatter

from src.runtime import config

_MD_EXTENSIONS= ["tables", "fenced_code", "nl2br", "sane_lists", "codehilite"]

_MD_EXTENSION_CONFIGS = {
    "codehilite": {
        "guess_lang": False,
        "linenums": False,
        "css_class": "highlight",
    }
}

_PYGMENTS_CSS = HtmlFormatter(style="friendly").get_style_defs(".highlight")

_EMAIL_CSS = """\
body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
                 "Helvetica Neue", Arial, sans-serif;
    font-size: 15px;
    line-height: 1.7;
    color: #1a1a1a;
    max-width: 800px;
    margin: 0 auto;
    padding: 20px;
}
h2 {
    color: #2c3e50;
    border-bottom: 2px solid #3498db;
    padding-bottom: 8px;
    margin-top: 32px;
}
h3 {
    color: #34495e;
    margin-top: 24px;
}
h3 small {
    color: #7f8c8d;
    font-weight: normal;
}
h4 { color: #555; margin-top: 18px; }
hr {
    border: none;
    border-top: 1px solid #e0e0e0;
    margin: 28px 0;
}
strong { color: #c0392b; }
table {
    border-collapse: collapse;
    width: 100%;
    margin: 12px 0;
}
th, td {
    border: 1px solid #ddd;
    padding: 8px 12px;
    text-align: left;
}
th {
    background: #f5f6fa;
    font-weight: 600;
}
tr:nth-child(even) { background: #fafafa; }
pre {
    background: #f8f8f8;
    border: 1px solid #e0e0e0;
    border-radius: 4px;
    padding: 12px 16px;
    overflow-x: auto;
    font-size: 13px;
    line-height: 1.5;
}
code {
    font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
    font-size: 13px;
}
p code {
    background: #f0f0f0;
    padding: 2px 5px;
    border-radius: 3px;
}
blockquote {
    border-left: 4px solid #3498db;
    margin: 12px 0;
    padding: 8px 16px;
    background: #f8f9fa;
    color: #555;
}
ul, ol { padding-left: 24px; }
li { margin-bottom: 4px; }
"""

_MIN_INLINE_HEIGHT = 13  # minimum logical height for inline formulas (px)

_IMAGE_CACHE: dict[str, tuple] = {}


def _fetch_latex_image(url: str, dpi: int = 300) -> tuple:
    """Fetch rendered LaTeX image, return (width, height, png_bytes).

    Width/height are logical display pixels (DPI-adjusted).
    Returns (None, None, None) on failure.
    """
    if url in _IMAGE_CACHE:
        return _IMAGE_CACHE[url]

    try:
        scale_factor = dpi / 96.0
        response = requests.get(url, timeout=10)
        response.raise_for_status()

        img = Image.open(BytesIO(response.content))
        logical_width = max(1, int(img.width / scale_factor))
        logical_height = max(1, int(img.height / scale_factor))

        result = (logical_width, logical_height, response.content)
        _IMAGE_CACHE[url] = result
        return result
    except Exception as e:
        print(f"[LaTeX Render] Image fetch failed: {e}")
        return None, None, None


def _prefetch_latex_images(urls: list[str], dpi: int = 300) -> None:
    """Pre-fetch multiple LaTeX images concurrently.

    Results are stored in ``_IMAGE_CACHE`` so that subsequent calls to
    ``_fetch_latex_image`` become instant cache hits.
    """
    uncached = [u for u in urls if u not in _IMAGE_CACHE]
    if not uncached:
        return
    with ThreadPoolExecutor(max_workers=min(len(uncached), 8)) as pool:
        futures = {pool.submit(_fetch_latex_image, u, dpi): u for u in uncached}
        for future in as_completed(futures):
            future.result()  # trigger any exception logging inside _fetch_latex_image


def _md_to_html(md_text: str, cid_images: dict | None = None) -> str:
    """Convert Markdown to styled HTML, rendering LaTeX math as images.

    Processing order: extract LaTeX → markdown convert → restore as <img>.
    This prevents the markdown engine from corrupting backslash escapes.

    Args:
        md_text: Markdown source text.
        cid_images: When provided (dict), download images and embed via CID
                    references instead of external URLs.  The dict is populated
                    with {cid_name: png_bytes} entries for the caller to attach
                    to the MIME message.
    """
    latex_map: dict[str, str] = {}
    counter = 0

    def _stash(match):
        nonlocal counter
        key = f"\x00LATEX{counter}\x00"
        counter += 1
        latex_map[key] = match.group(0)
        return key

    def _stash_block(match):
        """Stash \\[...\\] as $$...$$ for uniform downstream handling."""
        nonlocal counter
        key = f"\x00LATEX{counter}\x00"
        counter += 1
        latex_map[key] = "$$" + match.group(1) + "$$"
        return key

    def _stash_inline(match):
        """Stash \\(...\\) as $...$ for uniform downstream handling."""
        nonlocal counter
        key = f"\x00LATEX{counter}\x00"
        counter += 1
        latex_map[key] = "$" + match.group(1) + "$"
        return key

    # Extract LaTeX in order: block first, then inline
    # 1) $$...$$ block formulas
    text = re.sub(r"\$\$(.+?)\$\$", _stash, md_text, flags=re.DOTALL)
    # 2) \[...\] block formulas (normalize to $$...$$)
    text = re.sub(r"\\\[(.+?)\\\]", _stash_block, text, flags=re.DOTALL)
    # 3) $...$ inline formulas (not $$)
    text = re.sub(r"(?<!\$)\$(?!\$)(.+?)(?<!\$)\$(?!\$)", _stash, text)
    # 4) \(...\) inline formulas (normalize to $...$)
    text = re.sub(r"\\\((.+?)\\\)", _stash_inline, text)

    html = markdown.markdown(
        text,
        extensions=_MD_EXTENSIONS,
        extension_configs=_MD_EXTENSION_CONFIGS,
    )

    # Build URL list and pre-fetch all LaTeX images concurrently
    # Each entry: (url, latex_content, is_block)
    latex_info: dict[str, tuple[str, str, bool]] = {}
    for key, original in latex_map.items():
        is_block = original.startswith("$$")
        latex_content = original[2:-2] if is_block else original[1:-1]
        prefix = r"\dpi{300}\bg{white}" if is_block else r"\dpi{300}\bg{white}\inline"
        url = f"https://latex.codecogs.com/png.latex?{prefix}%20{quote(latex_content)}"
        latex_info[key] = (url, latex_content, is_block)

    _prefetch_latex_images([info[0] for info in latex_info.values()])

    for key, (url, latex_content, is_block) in latex_info.items():
        w, h, img_data = _fetch_latex_image(url)

        if is_block:
            if w and h:
                src = _resolve_src(url, img_data, cid_images)
                img_tag = (
                    f'<div style="text-align:center;margin:16px 0">'
                    f'<img src="{src}" alt="{escape(latex_content)}" '
                    f'width="{w}" height="{h}" '
                    f'style="width:{w}px;height:{h}px;max-width:none;'
                    f'vertical-align:middle;border:none;display:inline-block;">'
                    f'</div>'
                )
            else:
                img_tag = (
                    f'<div style="text-align:center;margin:16px 0">'
                    f'<code>{escape(latex_content)}</code></div>'
                )
        else:
            if w and h:
                # Enforce minimum height so formulas aren't smaller than text
                if h < _MIN_INLINE_HEIGHT:
                    scale = _MIN_INLINE_HEIGHT / h
                    w = max(1, int(w * scale))
                    h = _MIN_INLINE_HEIGHT

                src = _resolve_src(url, img_data, cid_images)
                img_tag = (
                    f'<img src="{src}" alt="{escape(latex_content)}" '
                    f'width="{w}" height="{h}" '
                    f'style="width:{w}px;height:{h}px;max-width:none;'
                    f'vertical-align:-3px;border:none;margin:0 2px;">'
                )
            else:
                img_tag = f'<code>{escape(latex_content)}</code>'

        html = html.replace(key, img_tag)

    return html


def _resolve_src(url: str, img_data: bytes | None,
                 cid_images: dict | None) -> str:
    """Return a CID reference if embedding, otherwise the original URL."""
    if cid_images is not None and img_data:
        cid = "latex-" + hashlib.sha256(img_data).hexdigest()
        cid_images.setdefault(cid, img_data)
        return f"cid:{cid}"
    return url


class Emailer:
    """Send course summary emails via QQ SMTP SSL."""

    def __init__(self, max_message_bytes: int = 8 * 1024 * 1024,
                 min_send_interval: float = 5.0):
        if max_message_bytes <= 0:
            raise ValueError("max_message_bytes must be positive")
        if min_send_interval < 0:
            raise ValueError("min_send_interval must be non-negative")
        self.host = config.SMTP_HOST
        self.port = config.SMTP_PORT
        self.sender = config.SMTP_EMAIL
        self.password = config.SMTP_PASSWORD
        self.receiver = config.RECEIVER_EMAIL
        self.max_message_bytes = max_message_bytes
        self.min_send_interval = min_send_interval
        self._smtp = None
        self._smtp_unavailable = False
        self._last_send_at = None

    def send(self, items: list[dict], *,
             on_sent: Callable[[list[dict]], None] | None = None) -> bool:
        """Send course summaries in bounded messages.

        Each course is delivered separately and split further when the encoded
        MIME payload is too large. ``on_sent`` runs immediately after each
        successful message, so callers can persist partial delivery progress.
        An oversized single lecture is delivered as a Markdown attachment.
        """
        courses: OrderedDict[str, list[dict]] = OrderedDict()
        for item in items:
            courses.setdefault(item["course_title"], []).append(item)
        success = True
        self._smtp_unavailable = False
        try:
            for lectures in courses.values():
                if not self._send_batch(lectures, on_sent):
                    success = False
                if self._smtp_unavailable:
                    break
            return success
        finally:
            self._close_smtp()

    def _deliver(self, message, items, on_sent) -> bool | None:
        """Return None for a size rejection; False for other delivery failures."""
        payload = message.as_bytes(policy=SMTP)
        if len(payload) > self.max_message_bytes:
            return None
        try:
            sent = self._send_payload(payload, str(message["Subject"]))
        except smtplib.SMTPResponseException:
            # _send_payload only propagates explicit message-size rejections.
            return None
        if sent and on_sent is not None:
            # Keep persistence failures outside the SMTP retry loop.
            on_sent(items)
        return sent

    def _send_batch(self, items, on_sent) -> bool:
        if self._smtp_unavailable:
            return False
        result = self._deliver(self._build_message(items), items, on_sent)
        if result is not None:
            return result
        if len(items) > 1:
            middle = len(items) // 2
            print(f"[Emailer] Splitting oversized message with {len(items)} lectures")
            left = self._send_batch(items[:middle], on_sent)
            right = self._send_batch(items[middle:], on_sent)
            return left and right
        print("[Emailer] Oversized lecture: sending complete notes as Markdown")
        result = self._deliver(self._build_markdown_attachment(items[0]), items, on_sent)
        if result is None:
            print("[Emailer] Markdown attachment also exceeds the message limit")
            return False
        return result

    def _build_markdown_attachment(self, item):
        message = MIMEMultipart("mixed")
        message["Subject"] = f"[FiCS] {item['course_title']} — {item['sub_title']}（Markdown）"
        message["From"] = formataddr(("iCourse Subscriber", self.sender))
        message["To"] = self.receiver
        message.attach(MIMEText(
            "本节笔记的公式图片较多，完整内容已作为 Markdown 附件发送。",
            "plain", "utf-8",
        ))
        attachment = MIMEApplication(item["summary"].encode("utf-8"), "octet-stream")
        attachment.add_header("Content-Disposition", "attachment", filename="lecture-notes.md")
        message.attach(attachment)
        return message

    def _build_message(self, items: list[dict]):
        """Build one email containing the supplied lecture summaries.

        LaTeX formulas are rendered as PNG images and embedded directly into
        the email via CID attachments, so they display on all clients
        (including mobile) without loading external images.

        Args:
            items: List of dicts, each with keys:
                   course_title, sub_title, date, summary
                   Optional key:
                   is_update — bool, True for re-summarized lectures (v2
                               PPT-aware format replacing an older v1 summary).
                               Adds an "（含 PPT 识别·更新）" subject suffix and
                               an inline 更新 badge per affected lecture.

        Returns:
            A MIME message ready for size checking and delivery.
        """
        any_update = any(item.get("is_update") for item in items)

        # Group by course (preserve insertion order)
        courses: OrderedDict[str, list[dict]] = OrderedDict()
        for item in items:
            courses.setdefault(item["course_title"], []).append(item)

        # Subject
        parts = [f"{ct} ({len(lecs)})" for ct, lecs in courses.items()]
        subject = f"[FiCS] {', '.join(parts)}"
        if any_update:
            subject += "（含 PPT 识别·更新）"

        # Plain text (Markdown as-is, readable without rendering)
        plain_sections = []
        for course_title, lectures in courses.items():
            plain_sections.append(f"{'=' * 40}")
            plain_sections.append(f"课程：{course_title}")
            plain_sections.append(f"{'=' * 40}")
            for lec in lectures:
                tag = "[更新] " if lec.get("is_update") else ""
                plain_sections.append(
                    f"\n--- {tag}{lec['sub_title']} ({lec['date']}) ---\n"
                )
                plain_sections.append(lec["summary"])
        plain = "\n".join(plain_sections)

        # HTML (Markdown → styled HTML with CID-embedded LaTeX images)
        cid_images: dict[str, bytes] = {}

        # Pre-compute one anchor ID per course so TOC and headings stay in sync
        course_anchors = {
            course_title: f"course-{i}"
            for i, course_title in enumerate(courses)
        }

        # Build table of contents
        toc_items = [
            f'<li><a href="#{anchor}" style="color:#3498db;text-decoration:none;">'
            f"{escape(course_title)}</a></li>"
            for course_title, anchor in course_anchors.items()
        ]
        toc_html = (
            '<nav style="background:#f8f9fa;border:1px solid #e0e0e0;'
            'border-radius:6px;padding:16px 20px;margin-bottom:28px;">'
            '<strong style="color:#2c3e50;font-size:16px;">目录</strong>'
            '<ol style="margin:8px 0 0;padding-left:20px;">'
            + "\n".join(toc_items)
            + "</ol></nav>"
        )

        update_badge = (
            '<span style="background:#ff9800;color:white;padding:2px 8px;'
            'border-radius:3px;font-size:12px;margin-right:8px;'
            'vertical-align:middle;">更新</span>'
        )

        body_parts = [toc_html]
        for course_title, lectures in courses.items():
            anchor = course_anchors[course_title]
            body_parts.append(f'<h2 id="{anchor}">{escape(course_title)}</h2>')
            for lec in lectures:
                badge = update_badge if lec.get("is_update") else ""
                body_parts.append(
                    f"<h3>{badge}{escape(lec['sub_title'])} "
                    f"<small>({escape(lec['date'])})</small></h3>"
                )
                body_parts.append(
                    _md_to_html(lec["summary"], cid_images=cid_images)
                )
                body_parts.append("<hr>")

        html = (
            "<!DOCTYPE html>"
            "<html><head><meta charset='utf-8'>"
            f"<style>{_EMAIL_CSS}\n{_PYGMENTS_CSS}</style>"
            "</head><body>"
            + "\n".join(body_parts)
            + "</body></html>"
        )

        # Build MIME: related > alternative > (plain, html) + image attachments
        msg = MIMEMultipart("related")
        msg["Subject"] = subject
        msg["From"] = formataddr(("iCourse Subscriber", self.sender))
        msg["To"] = self.receiver

        msg_alt = MIMEMultipart("alternative")
        msg_alt.attach(MIMEText(plain, "plain", "utf-8"))
        msg_alt.attach(MIMEText(html, "html", "utf-8"))
        msg.attach(msg_alt)

        # Attach CID images
        for cid, png_data in cid_images.items():
            img_part = MIMEImage(png_data, "png")
            img_part.add_header("Content-ID", f"<{cid}>")
            img_part.add_header("Content-Disposition", "inline",
                                filename=f"{cid}.png")
            msg.attach(img_part)

        if cid_images:
            print(f"[Emailer] Embedded {len(cid_images)} LaTeX images as CID")
        return msg

    def _connection(self):
        if self._smtp is None:
            self._smtp = smtplib.SMTP_SSL(
                self.host, self.port, timeout=60,
                context=ssl.create_default_context(),
            )
            print("[Emailer] SMTP TLS connection established; authenticating")
            self._smtp.login(self.sender, self.password)
            print("[Emailer] SMTP session authenticated")
        return self._smtp

    def _close_smtp(self, graceful=True):
        server, self._smtp = self._smtp, None
        if server is None:
            return
        try:
            if graceful:
                server.quit()
        except (smtplib.SMTPException, OSError):
            # QUIT happens after messages have already been acknowledged.
            pass
        finally:
            server.close()

    def _send_payload(self, payload: bytes, subject: str) -> bool:
        for attempt in range(3):
            phase = "connect/login"
            try:
                if self._last_send_at is not None:
                    delay = self.min_send_interval - (time.monotonic() - self._last_send_at)
                    if delay > 0:
                        time.sleep(delay)
                server = self._connection()
                phase = "submit"
                refused = server.sendmail(self.sender, self.receiver, payload)
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
                self._last_send_at = time.monotonic()
                print(f"[Emailer] Sent: {subject}")
                return True
            except Exception as e:
                if isinstance(e, smtplib.SMTPResponseException) and e.smtp_code == 552:
                    error = e.smtp_error
                    error = error.decode(errors="replace") if isinstance(error, bytes) else str(error)
                    if any(text in error.lower() for text in (
                        "message too large", "message size", "too big", "exceeds size",
                    )):
                        print("[Emailer] Server rejected message size; splitting")
                        raise
                self._close_smtp(graceful=False)
                print(f"[Emailer] Attempt {attempt + 1}/3 failed during {phase}: {e}")
                if attempt < 2:
                    # Avoid repeated rapid authentication after a disconnect.
                    delay = (30, 60)[attempt] if phase == "connect/login" else (5, 20)[attempt]
                    time.sleep(delay)
                elif phase == "connect/login":
                    self._smtp_unavailable = True

        print("[Emailer] All send attempts failed.")
        return False
