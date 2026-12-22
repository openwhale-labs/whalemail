"""Build standards-compliant RFC 822 MIME messages from Feishu Mail OpenAPI payloads.

Preserves original From/To/Cc/Reply-To/Subject/Date/Message-ID/In-Reply-To/References,
plain text and HTML bodies (without quote wrapping or prefix injection), inline CID images,
calendar invites, and regular attachments. Adds non-intrusive ``X-Whalemail-*`` audit headers.
"""

from __future__ import annotations

import base64
import html
import mimetypes
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr


@dataclass(frozen=True)
class AttachmentData:
    """Downloaded attachment or inline image payload."""

    filename: str
    content_type: str
    data: bytes
    is_inline: bool = False
    cid: str = ""


@dataclass(frozen=True)
class FailedAttachment:
    """Metadata for an attachment that could not be fetched or exceeded size limits."""

    filename: str
    reason: str


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _clean_header(value: str) -> str:
    """Strip CR/LF so EmailMessage header serialization never fails on malformed inputs."""
    return " ".join(str(value or "").splitlines()).strip()


def _format_address(entry: Mapping) -> str:
    addr = _clean_header(str(entry.get("mail_address") or ""))
    name = _clean_header(str(entry.get("name") or ""))
    if not addr:
        return ""
    return formataddr((name, addr)) if name else addr


def _format_address_list(entries: Sequence[Mapping] | None) -> str:
    formatted = [_format_address(e) for e in (entries or []) if isinstance(e, Mapping)]
    return ", ".join(a for a in formatted if a)


def _format_message_id(raw_id: str) -> str:
    cleaned = _clean_header(raw_id)
    if not cleaned:
        return ""
    cleaned = cleaned.strip("<>").strip()
    if not cleaned:
        return ""
    return f"<{cleaned}>"


def _format_reply_to(raw: object) -> str:
    if isinstance(raw, str):
        return _clean_header(raw)
    if isinstance(raw, Mapping):
        return _format_address(raw)
    if isinstance(raw, Sequence):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, Mapping):
                a = _format_address(item)
            else:
                a = _clean_header(str(item))
            if a:
                parts.append(a)
        return ", ".join(parts)
    return ""


def _split_mime_type(content_type: str, filename: str) -> tuple[str, str]:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if "/" not in ct:
        guessed, _ = mimetypes.guess_type(filename or "")
        ct = guessed or "application/octet-stream"
    maintype, subtype = ct.split("/", 1)
    if not maintype or not subtype:
        return "application", "octet-stream"
    return maintype, subtype


def html_to_plain_fallback(html_body: str) -> str:
    """Generate a readable plain-text fallback when Feishu only provides HTML."""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", html_body)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|hr)>", "\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def _decode_calendar(raw_cal: str) -> bytes | None:
    s = (raw_cal or "").strip()
    if not s:
        return None
    if "BEGIN:VCALENDAR" in s:
        return s.encode("utf-8")
    try:
        padded = s + "=" * (-len(s) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        if b"BEGIN:VCALENDAR" in decoded:
            return decoded
    except Exception:
        return None
    return None


def _build_missing_attachments_notice(
    failed: Sequence[FailedAttachment], source_mailbox: str
) -> tuple[str, str]:
    lines = [
        f"[whalemail notice] Some attachments could not be imported from {source_mailbox}; "
        "open the original message in Feishu Mail to download them:"
    ]
    for item in failed:
        lines.append(f"- {item.filename}: {item.reason}")
    plain_banner = "\n".join(lines) + "\n\n---\n\n"

    html_items = "".join(
        f"<li><strong>{html.escape(item.filename)}</strong>: {html.escape(item.reason)}</li>"
        for item in failed
    )
    html_banner = (
        '<div style="border:1px solid #d97706;background:#fffbeb;padding:10px 12px;'
        'margin-bottom:12px;font-family:sans-serif;font-size:13px;">'
        f"<strong>[whalemail notice]</strong> Some attachments could not be imported from "
        f"<code>{html.escape(source_mailbox)}</code>; open the original message in Feishu Mail:"
        f"<ul style=\"margin:6px 0 0 18px;padding:0;\">{html_items}</ul></div>"
    )
    return plain_banner, html_banner


def build_rfc822_message(
    feishu_msg: Mapping,
    *,
    source_mailbox: str,
    source_folder: str = "INBOX",
    attachments: Sequence[AttachmentData] = (),
    failed_attachments: Sequence[FailedAttachment] = (),
) -> bytes:
    """Reconstruct a clean RFC 822 MIME message (bytes) from a Feishu message payload."""
    msg = EmailMessage()

    head_from = feishu_msg.get("head_from") or {}
    from_val = _format_address(head_from) if isinstance(head_from, Mapping) else ""
    if from_val:
        msg["From"] = from_val

    to_val = _format_address_list(feishu_msg.get("to"))
    if to_val:
        msg["To"] = to_val

    cc_val = _format_address_list(feishu_msg.get("cc"))
    if cc_val:
        msg["Cc"] = cc_val

    reply_to_val = _format_reply_to(feishu_msg.get("reply_to"))
    if reply_to_val:
        msg["Reply-To"] = reply_to_val

    subject = _clean_header(str(feishu_msg.get("subject") or ""))
    msg["Subject"] = subject

    internal_date = feishu_msg.get("internal_date")
    if internal_date:
        try:
            dt = datetime.fromtimestamp(int(str(internal_date)) / 1000.0, tz=timezone.utc)
            msg["Date"] = format_datetime(dt, usegmt=True)
        except (ValueError, OSError):
            pass

    smtp_mid = _format_message_id(str(feishu_msg.get("smtp_message_id") or ""))
    if smtp_mid:
        msg["Message-ID"] = smtp_mid

    in_reply_to = _format_message_id(str(feishu_msg.get("in_reply_to") or ""))
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to

    references = _clean_header(str(feishu_msg.get("references") or ""))
    if references:
        msg["References"] = references

    # Non-intrusive audit headers (never alter visible body/subject)
    msg["X-Whalemail-Reconciled"] = "true"
    msg["X-Whalemail-Source-Mailbox"] = _clean_header(source_mailbox)
    msg["X-Whalemail-Source-Folder"] = _clean_header(source_folder)
    feishu_mid = _clean_header(str(feishu_msg.get("message_id") or ""))
    if feishu_mid:
        msg["X-Whalemail-Feishu-Message-Id"] = feishu_mid

    sec = feishu_msg.get("security_level")
    if isinstance(sec, Mapping):
        sec_parts = [
            f"{k}={sec[k]}"
            for k in ("spam_banner_type", "risk_banner_level", "risk_banner_reason")
            if sec.get(k)
        ]
        if sec_parts:
            msg["X-Whalemail-Original-Security"] = _clean_header("; ".join(sec_parts))

    plain_body = str(feishu_msg.get("body_plain_text") or "")
    html_body = str(feishu_msg.get("body_html") or "")

    if html_body and not plain_body.strip():
        plain_body = html_to_plain_fallback(html_body)

    if failed_attachments:
        plain_banner, html_banner = _build_missing_attachments_notice(
            failed_attachments, source_mailbox
        )
        plain_body = plain_banner + plain_body
        if html_body:
            html_body = html_banner + html_body

    inline_parts = [a for a in attachments if a.is_inline]
    regular_parts = [a for a in attachments if not a.is_inline]

    if html_body:
        msg.set_content(plain_body, subtype="plain", charset="utf-8")
        msg.add_alternative(html_body, subtype="html", charset="utf-8")
        if inline_parts:
            html_payload = msg.get_payload()[-1]
            for part in inline_parts:
                mt, st = _split_mime_type(part.content_type, part.filename)
                cid = _clean_header(part.cid).strip("<>")
                kwargs: dict = {"maintype": mt, "subtype": st, "filename": part.filename or None}
                if cid:
                    kwargs["cid"] = f"<{cid}>"
                html_payload.add_related(part.data, **kwargs)
    else:
        msg.set_content(plain_body, subtype="plain", charset="utf-8")

    cal_bytes = _decode_calendar(str(feishu_msg.get("body_calendar") or ""))
    if cal_bytes:
        msg.add_attachment(
            cal_bytes,
            maintype="text",
            subtype="calendar",
            filename="invite.ics",
        )

    for part in regular_parts:
        mt, st = _split_mime_type(part.content_type, part.filename)
        msg.add_attachment(
            part.data,
            maintype=mt,
            subtype=st,
            filename=part.filename or "attachment.bin",
        )

    return msg.as_bytes()
