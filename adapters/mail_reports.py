"""Identify Google aggregate reports addressed to configured report mailboxes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def is_google_dmarc_report(
    message: Mapping,
    report_domains: Iterable[str],
    report_addresses: Iterable[str] = (),
) -> bool:
    """Use exact address fields, never subject or body text, to scope an exclusion.

    Each entry in ``report_domains`` may be a bare domain (matching ``dmarc@<domain>``)
    or a full recipient address containing ``@`` (matching that exact address, e.g. when a
    domain's DMARC ``rua`` points to a mailbox like ``hi@noetherly.com``). Additional exact
    recipient addresses may also be passed via ``report_addresses``.
    """
    sender = message.get("head_from") or {}
    if str(sender.get("mail_address", "")).casefold() != "noreply-dmarc-support@google.com":
        return False
    recipients = {
        str(recipient.get("mail_address", "")).casefold() for recipient in message.get("to") or []
    }
    allowed: set[str] = set()
    for entry in report_domains:
        cleaned = entry.strip().casefold()
        if not cleaned:
            continue
        if "@" in cleaned:
            allowed.add(cleaned)
        else:
            allowed.add(f"dmarc@{cleaned}")
    for addr in report_addresses:
        cleaned = addr.strip().casefold()
        if cleaned:
            allowed.add(cleaned)
    return bool(recipients & allowed)
