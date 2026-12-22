"""Gmail API message importer and label helper (stdlib urllib, gmail.modify scope).

Imports reconstructed RFC 822 MIME messages directly into Gmail via ``users.messages.import``
with ``uploadType=multipart``, bypassing SMTP forwarding so original headers (From/Subject/Date/
Message-ID), bodies, inline images and attachments are preserved without ``SENT`` pollution or
quote wrapping.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

import net
from adapters.gmail.gmail_reader import client

_UPLOAD_IMPORT_URL = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/import"


def list_labels(token: str) -> list[dict]:
    """Return all labels in the authenticated Gmail account."""
    res = client._get(token, "/labels")
    return list(res.get("labels") or [])


def ensure_label(token: str, name: str, cache: dict[str, str] | None = None) -> str:
    """Return the Gmail label ID for ``name``, creating the user label if absent."""
    if cache is not None and name in cache:
        return cache[name]

    labels = list_labels(token)
    for lb in labels:
        lb_name = lb.get("name", "")
        lb_id = lb.get("id", "")
        if lb_name and lb_id and cache is not None:
            cache[lb_name] = lb_id
        if lb_name == name and lb_id:
            return lb_id

    payload = {
        "name": name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    try:
        created = client._post(token, "/labels", payload)
        lb_id = str(created["id"])
    except urllib.error.HTTPError as e:
        if e.code == 409:
            e.close()
            for lb in list_labels(token):
                if lb.get("name") == name and lb.get("id"):
                    lb_id = str(lb["id"])
                    break
            else:
                raise
        else:
            raise

    if cache is not None:
        cache[name] = lb_id
    return lb_id


def build_multipart_related(metadata: dict, raw_mime: bytes, boundary: str | None = None) -> tuple[bytes, str]:
    """Assemble a Google APIs ``multipart/related`` upload body for ``messages.import``."""
    b = boundary or f"whalemail_{uuid.uuid4().hex}"
    meta_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    parts = [
        f"--{b}\r\n".encode("ascii"),
        b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
        meta_bytes,
        b"\r\n",
        f"--{b}\r\n".encode("ascii"),
        b"Content-Type: message/rfc822\r\n\r\n",
        raw_mime,
        b"\r\n",
        f"--{b}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/related; boundary={b}"


def import_message(
    token: str,
    raw_mime: bytes,
    *,
    label_ids: list[str],
    never_mark_spam: bool = True,
    process_for_calendar: bool = True,
    internal_date_source: str = "receivedTime",
    timeout: int = 90,
) -> dict:
    """Import an RFC 822 MIME message via ``users.messages.import`` (``gmail.modify``).

    ``internal_date_source`` should be ``"receivedTime"`` for live reconciliation (surfaces late
    arrivals at the top of INBOX) or ``"dateHeader"`` for historical backfill.
    """
    if internal_date_source not in {"receivedTime", "dateHeader"}:
        raise ValueError(f"unsupported internal_date_source: {internal_date_source!r}")

    params = {
        "uploadType": "multipart",
        "neverMarkSpam": "true" if never_mark_spam else "false",
        "processForCalendar": "true" if process_for_calendar else "false",
        "internalDateSource": internal_date_source,
    }
    url = f"{_UPLOAD_IMPORT_URL}?{urllib.parse.urlencode(params)}"
    body, content_type = build_multipart_related({"labelIds": list(label_ids)}, raw_mime)

    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", content_type)
    req.add_header("Content-Length", str(len(body)))

    try:
        return net.urlopen_json(req, timeout=timeout, retries=2)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        e.close()
        raise RuntimeError(f"Gmail messages.import HTTP {e.code}: {detail or e.reason}") from e
