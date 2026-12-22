"""Offline tests for Feishu -> RFC 822 MIME reconstruction."""

from __future__ import annotations

import base64
from email import policy
from email.parser import BytesParser

from adapters.feishu.mime_builder import (
    AttachmentData,
    FailedAttachment,
    build_rfc822_message,
)


def _parse(raw: bytes):
    return BytesParser(policy=policy.default).parsebytes(raw)


def test_preserves_original_headers_and_clean_body():
    feishu_msg = {
        "message_id": "aDJ2UkVZWDQwbDBxdVQvOUFsMXRJdk95WHFZPQ==",
        "smtp_message_id": "20261221104503.944d79556a8ea44e@gh-mail.duolingo.com",
        "subject": "Thank you for applying to Duolingo!",
        "internal_date": "1797849916928",
        "head_from": {"mail_address": "no-reply@duolingo.com", "name": "Duolingo"},
        "to": [{"mail_address": "hi@noetherly.com", "name": ""}],
        "cc": [{"mail_address": "cc@example.com", "name": "CC Person"}],
        "reply_to": "recruiting@duolingo.com",
        "in_reply_to": "prev@duolingo.com",
        "references": "<prev@duolingo.com>",
        "body_plain_text": "Hi Jensen,\nWe've received your application.",
        "body_html": "<div><p>Hi Jensen,</p><p>We've received your application.</p></div>",
        "security_level": {"spam_banner_type": "ANTI_SPAM"},
    }
    raw = build_rfc822_message(feishu_msg, source_mailbox="hi@noetherly.com")
    parsed = _parse(raw)

    assert "no-reply@duolingo.com" in parsed["From"]
    assert "hi@noetherly.com" in parsed["To"]
    assert "cc@example.com" in parsed["Cc"]
    assert parsed["Reply-To"] == "recruiting@duolingo.com"
    assert parsed["Subject"] == "Thank you for applying to Duolingo!"
    assert not parsed["Subject"].startswith("Fwd:")
    assert parsed["Message-ID"] == "<20261221104503.944d79556a8ea44e@gh-mail.duolingo.com>"
    assert parsed["In-Reply-To"] == "<prev@duolingo.com>"
    assert parsed["References"] == "<prev@duolingo.com>"
    assert parsed["Date"]
    assert parsed["X-Whalemail-Reconciled"] == "true"
    assert parsed["X-Whalemail-Source-Mailbox"] == "hi@noetherly.com"
    assert parsed["X-Whalemail-Feishu-Message-Id"] == "aDJ2UkVZWDQwbDBxdVQvOUFsMXRJdk95WHFZPQ=="
    assert "spam_banner_type=ANTI_SPAM" in parsed["X-Whalemail-Original-Security"]

    plain = parsed.get_body(preferencelist=("plain",)).get_content()
    html = parsed.get_body(preferencelist=("html",)).get_content()
    assert "We've received your application." in plain
    assert not any(line.startswith("> ") for line in plain.splitlines())
    assert "lark-mail-quote" not in html
    assert "<p>Hi Jensen,</p>" in html


def test_inline_cid_images_and_regular_attachments():
    feishu_msg = {
        "message_id": "mid-att",
        "smtp_message_id": "att@example.com",
        "subject": "中文主题 · Invoice #42",
        "internal_date": "1797849916000",
        "head_from": {"mail_address": "billing@vendor.com", "name": "账单通知"},
        "to": [{"mail_address": "admin@arrway.com", "name": ""}],
        "body_plain_text": "See attached invoice.",
        "body_html": '<p>Logo: <img src="cid:logo1@vendor.com"></p>',
    }
    atts = [
        AttachmentData(
            filename="logo.png",
            content_type="image/png",
            data=b"\x89PNG\r\n\x1a\nfake",
            is_inline=True,
            cid="logo1@vendor.com",
        ),
        AttachmentData(
            filename="invoice.pdf",
            content_type="application/pdf",
            data=b"%PDF-1.4 fake",
            is_inline=False,
        ),
    ]
    raw = build_rfc822_message(feishu_msg, source_mailbox="admin@arrway.com", attachments=atts)
    parsed = _parse(raw)

    assert parsed["Subject"] == "中文主题 · Invoice #42"
    assert "billing@vendor.com" in parsed["From"]

    cids = [part["Content-ID"] for part in parsed.walk() if part["Content-ID"]]
    assert "<logo1@vendor.com>" in cids

    attached_files = [
        (part.get_filename(), part.get_payload(decode=True))
        for part in parsed.iter_attachments()
    ]
    assert ("invoice.pdf", b"%PDF-1.4 fake") in attached_files


def test_html_only_synthesizes_plain_and_failed_attachments_banner():
    feishu_msg = {
        "message_id": "mid-html",
        "smtp_message_id": "html@example.com",
        "subject": "Large file",
        "head_from": {"mail_address": "sender@example.com", "name": ""},
        "to": [{"mail_address": "hi@noetherly.com", "name": ""}],
        "body_plain_text": "",
        "body_html": "<p>Hello <b>world</b></p>",
    }
    raw = build_rfc822_message(
        feishu_msg,
        source_mailbox="hi@noetherly.com",
        failed_attachments=[FailedAttachment(filename="big.zip", reason="exceeds max size")],
    )
    parsed = _parse(raw)
    plain = parsed.get_body(preferencelist=("plain",)).get_content()
    html = parsed.get_body(preferencelist=("html",)).get_content()
    assert "big.zip" in plain
    assert "Hello world" in plain
    assert "big.zip" in html
    assert "exceeds max size" in html


def test_calendar_invite_attached_from_base64url():
    ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    encoded = base64.urlsafe_b64encode(ics.encode("utf-8")).decode("ascii").rstrip("=")
    feishu_msg = {
        "message_id": "mid-cal",
        "smtp_message_id": "cal@example.com",
        "subject": "Interview invite",
        "head_from": {"mail_address": "hr@company.com", "name": "HR"},
        "to": [{"mail_address": "hi@noetherly.com", "name": ""}],
        "body_plain_text": "Join us.",
        "body_calendar": encoded,
    }
    raw = build_rfc822_message(feishu_msg, source_mailbox="hi@noetherly.com")
    parsed = _parse(raw)
    cal_parts = [p for p in parsed.walk() if p.get_content_type() == "text/calendar"]
    assert len(cal_parts) == 1
    assert b"BEGIN:VCALENDAR" in cal_parts[0].get_payload(decode=True)
