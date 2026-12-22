#!/usr/bin/env python3
"""Feishu (Lark) -> Gmail Plan B reconciliation via Gmail API ``users.messages.import``.

Instead of SMTP re-forwarding via ``lark-cli mail +forward`` (which triggers Gmail ``SENT``
aliasing, ``> `` quote wrapping, and ``Fwd:`` subject mangling), this reconciler:
  1. Auto-discovers accessible Feishu mailboxes (minus an explicit exclude list).
  2. Scans each mailbox's INBOX (and optionally SPAM) with pagination, arrival grace period,
     and an outage-aware lookback window (no 72h cliff).
  3. Checks Gmail via ``rfc822msgid`` + sender/subject fallback.
  4. For missing mail, fetches full Feishu message + inline images + attachments, assembles a
     clean RFC 822 MIME message preserving original headers, and imports it into Gmail via
     ``users.messages.import`` (``neverMarkSpam=true``, ``Whalemail/Reconciled`` label, INBOX,
     never ``SENT``).
  5. Retries failures without marking terminal state and alerts Telegram on consecutive failures
     or repeated run-level errors.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import settings  # noqa: E402
from adapters.feishu.client import (  # noqa: E402
    DEFAULT_MAX_ATTACHMENT_BYTES,
    FeishuMailClient,
    download_attachment_bytes,
    parse_triage_date,
)
from adapters.feishu.mime_builder import (  # noqa: E402
    AttachmentData,
    FailedAttachment,
    build_rfc822_message,
    html_to_plain_fallback,
)
from adapters.gmail.gmail_reader import auth, client, importer  # noqa: E402
from adapters.mail_reports import is_google_dmarc_report  # noqa: E402
from digest import i18n, notify  # noqa: E402

STATE_PATH = ROOT / "data" / "runtime" / "reconcile-state.json"
HEALTH_PATH = ROOT / "data" / "runtime" / "reconcile-health.json"
LOCK_PATH = ROOT / "data" / "runtime" / "reconcile.lock"

RECONCILED_LABEL = "Whalemail/Reconciled"
FEISHU_SPAM_LABEL = "Whalemail/Feishu-Spam"

STATE_RETENTION_DAYS = 90
DEFAULT_WINDOW_HOURS = 168
MAX_OUTAGE_CATCHUP_HOURS = 720
DEFAULT_GRACE_SECONDS = 180
DEFAULT_MAX_ATTEMPTS = 6
HEALTH_ALERT_THRESHOLD = 3
HEALTH_ALERT_REMIND_EVERY = 12

TERMINAL_STATUSES = {
    "ok",
    "imported",
    "excluded/google-dmarc",
    "spam_archived",
    "gmail_spam",
    "gmail_trash",
    "spam",
    "trash",
    "seeded",
    "import_exhausted",
    "missing/forwarded=True",
}

SENSITIVE_KEYWORDS_RE = re.compile(
    r"\b("
    r"payment|invoice|receipt|billing|subscription|charge|refund|dispute|payout|"
    r"verify|verification|security|password|passkey|login|sign[- ]?in|2fa|otp|code|"
    r"accesskey|access[- ]?key|credential|suspend|suspended|terminated|termination|"
    r"hold|fraud|unauthorized|alert|action required|urgent|"
    r"interview|application|offer|candidate|recruiting|recruiter|hiring|assessment|"
    r"contract|agreement|docusign|legal|compliance|tax"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class ReconcileStats:
    checked: int = 0
    imported: int = 0
    spam_archived: int = 0
    gmail_spam_or_trash: int = 0
    skipped_grace: int = 0
    skipped_reports: int = 0
    failed: int = 0
    run_errors: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, "") or default).strip()


def _require(name: str) -> str:
    v = _env(name)
    if not v:
        sys.exit(f"{name} is not set (see .env.example)")
    return v


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_state(path: Path | None = None) -> dict[str, dict]:
    p = path or STATE_PATH
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict[str, dict], path: Path | None = None) -> None:
    p = path or STATE_PATH
    cutoff = time.time() - STATE_RETENTION_DAYS * 86400
    pruned = {
        k: v
        for k, v in state.items()
        if isinstance(v, dict)
        and (v.get("ts", 0) > cutoff or v.get("status") == "import_failed")
    }
    _atomic_write_json(p, pruned)


def load_health(path: Path | None = None) -> dict:
    p = path or HEALTH_PATH
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_health(health: dict, path: Path | None = None) -> None:
    _atomic_write_json(path or HEALTH_PATH, health)


def is_terminal_state(entry: dict | None) -> bool:
    if not isinstance(entry, dict):
        return False
    return str(entry.get("status") or "") in TERMINAL_STATUSES


def effective_window_hours(requested_hours: int, health: dict, now_ts: float) -> int:
    """Extend lookback automatically when recovering from an outage longer than window_hours."""
    last_ok = float(health.get("last_ok_ts") or 0)
    if last_ok <= 0:
        return requested_hours
    elapsed_hours = int((now_ts - last_ok) // 3600) + 24
    if elapsed_hours <= requested_hours:
        return requested_hours
    return min(MAX_OUTAGE_CATCHUP_HOURS, elapsed_hours)


def resolve_mailboxes(
    feishu: FeishuMailClient,
    configured: str,
    exclude: list[str],
    cli_mailboxes: list[str] | None = None,
) -> list[str]:
    if cli_mailboxes:
        out: list[str] = []
        for item in cli_mailboxes:
            out.extend(_split_csv(item))
        return out

    excluded = {e.casefold() for e in exclude}
    if configured.casefold() == "auto":
        discovered = feishu.accessible_mailboxes()
        return [mb for mb in discovered if mb.casefold() not in excluded]

    return [mb for mb in _split_csv(configured) if mb.casefold() not in excluded]


def _classify_gmail(token: str, query: str) -> str:
    """Query Gmail (including Spam/Trash) and return ok / spam / trash / missing."""
    r = client._get(token, "/messages", {"q": query, "maxResults": 3, "includeSpamTrash": "true"})
    msgs = r.get("messages") or []
    if not msgs:
        return "missing"
    labels: set[str] = set()
    for m in msgs:
        d = client._get(token, f"/messages/{m['id']}", {"format": "minimal"})
        labels.update(d.get("labelIds") or [])
    if "SPAM" in labels:
        return "spam"
    if labels == {"TRASH"}:
        return "trash"
    return "ok"


def gmail_status(
    token: str, smtp_message_id: str, from_addr: str, subject: str, epoch_ms: int
) -> str:
    """Check Gmail by exact RFC 822 Message-ID first, then sender+subject within +-10 minutes."""
    clean_mid = (smtp_message_id or "").strip().strip("<>").strip()
    if clean_mid:
        st = _classify_gmail(token, f"rfc822msgid:{clean_mid}")
        if st != "missing":
            return st
    if not (from_addr and subject and epoch_ms):
        return "missing"
    sub = " ".join(subject.replace('"', " ").split("|")[0].split()).strip()
    if len(sub) > 40:
        cut = sub[:40]
        sub = cut.rsplit(" ", 1)[0] if " " in cut else cut
    if not sub:
        return "missing"
    ts = epoch_ms // 1000
    q = f'from:{from_addr} "{sub}" after:{ts - 600} before:{ts + 600}'
    return _classify_gmail(token, q)


def _format_sender(msg: dict, fallback: str = "") -> str:
    hf = msg.get("head_from") or {}
    addr = str(hf.get("mail_address") or "").strip()
    name = str(hf.get("name") or "").strip()
    if name and addr:
        return f"{name} <{addr}>"
    if addr:
        return addr
    return fallback


def _extract_sender_addr(msg: dict, fallback: str = "") -> str:
    hf = msg.get("head_from") or {}
    addr = str(hf.get("mail_address") or "").strip()
    if addr:
        return addr
    if "<" in fallback:
        return fallback.split("<")[-1].rstrip(">").strip()
    return fallback.strip()


def _format_local_date(epoch_ms: int, fallback: str = "") -> str:
    if epoch_ms > 0:
        dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc).astimezone(settings.tz())
        return dt.strftime("%Y-%m-%d %H:%M")
    return fallback or "unknown"


def _body_preview(msg: dict, limit: int = 400) -> str:
    plain = str(msg.get("body_plain_text") or "").strip()
    if not plain:
        html_body = str(msg.get("body_html") or "")
        if html_body:
            plain = html_to_plain_fallback(html_body)
    compact = " ".join(plain.split())
    if len(compact) > limit:
        return compact[: limit - 1].rstrip() + "…"
    return compact


def is_sensitive_spam(msg: dict) -> bool:
    """Detect potentially important mail caught in Feishu SPAM (billing, security, hiring)."""
    subject = str(msg.get("subject") or "")
    sender = _format_sender(msg)
    preview = _body_preview(msg, limit=250)
    return bool(SENSITIVE_KEYWORDS_RE.search(f"{subject} {sender} {preview}"))


def fetch_attachments_for_message(
    feishu: FeishuMailClient,
    mailbox: str,
    message_id: str,
    attachments_meta: list[dict],
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
) -> tuple[list[AttachmentData], list[FailedAttachment]]:
    """Download all attachments and inline images for a message, isolating oversized/failed items."""
    if not attachments_meta:
        return [], []

    valid_ids = [str(a.get("id") or "") for a in attachments_meta if a.get("id")]
    urls: dict[str, str] = {}
    failed_url_reasons: dict[str, str] = {}
    if valid_ids:
        urls, failed_url_reasons = feishu.get_attachment_download_urls(
            mailbox, message_id, valid_ids
        )

    downloaded: list[AttachmentData] = []
    failed: list[FailedAttachment] = []

    for meta in attachments_meta:
        aid = str(meta.get("id") or "")
        filename = str(meta.get("filename") or aid or "attachment.bin")
        content_type = str(meta.get("content_type") or "")
        is_inline = bool(meta.get("is_inline"))
        cid = str(meta.get("cid") or "")

        if not aid:
            failed.append(FailedAttachment(filename=filename, reason="missing attachment_id"))
            continue
        if aid in failed_url_reasons:
            failed.append(FailedAttachment(filename=filename, reason=failed_url_reasons[aid]))
            continue
        url = urls.get(aid)
        if not url:
            failed.append(FailedAttachment(filename=filename, reason="no download_url returned"))
            continue

        try:
            raw_bytes = download_attachment_bytes(url, max_bytes=max_bytes)
            downloaded.append(
                AttachmentData(
                    filename=filename,
                    content_type=content_type,
                    data=raw_bytes,
                    is_inline=is_inline,
                    cid=cid,
                )
            )
        except Exception as e:
            failed.append(FailedAttachment(filename=filename, reason=str(e)))

    return downloaded, failed


def post_telegram_chunks(header: str, items: list[str], *, max_len: int = 3800) -> None:
    """Send Telegram notifications split into safe chunks so no item is silently dropped."""
    if not items:
        return
    chunks: list[str] = []
    current = header
    for item in items:
        candidate = f"{current}\n\n{item}"
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current != header:
                chunks.append(current)
            if len(header) + 2 + len(item) <= max_len:
                current = f"{header}\n\n{item}"
            else:
                chunks.append(f"{header}\n\n{item[: max_len - len(header) - 4]}…")
                current = header
    if current != header:
        chunks.append(current)
    for chunk in chunks:
        notify.post(chunk)


def _import_single_message(
    *,
    feishu: FeishuMailClient,
    token: str,
    label_cache: dict[str, str],
    mailbox: str,
    folder: str,
    message_id: str,
    full_msg: dict | None,
    internal_date_source: str,
    dry_run: bool,
) -> tuple[dict, dict | None, list[AttachmentData], list[FailedAttachment]]:
    """Fetch full Feishu message + attachments, assemble MIME, and import into Gmail."""
    msg = full_msg or feishu.fetch_message_full(mailbox, message_id)
    attachments_meta = list(msg.get("attachments") or [])
    if dry_run:
        return msg, None, [], []

    downloaded, failed_atts = fetch_attachments_for_message(
        feishu, mailbox, message_id, attachments_meta
    )
    raw_mime = build_rfc822_message(
        msg,
        source_mailbox=mailbox,
        source_folder=folder,
        attachments=downloaded,
        failed_attachments=failed_atts,
    )

    if folder.upper() == "SPAM":
        spam_label_id = importer.ensure_label(token, FEISHU_SPAM_LABEL, cache=label_cache)
        label_ids = [spam_label_id]
    else:
        recon_label_id = importer.ensure_label(token, RECONCILED_LABEL, cache=label_cache)
        label_ids = ["INBOX", "UNREAD", recon_label_id]

    res = importer.import_message(
        token,
        raw_mime,
        label_ids=label_ids,
        never_mark_spam=True,
        process_for_calendar=True,
        internal_date_source=internal_date_source,
    )
    if not res.get("labelIds"):
        res = {**res, "labelIds": list(label_ids)}
    return msg, res, downloaded, failed_atts


def _process_candidate(
    *,
    feishu: FeishuMailClient,
    token: str,
    label_cache: dict[str, str],
    state: dict[str, dict],
    stats: ReconcileStats,
    mailbox: str,
    folder: str,
    mid: str,
    info: dict,
    triage_fallback: dict | None,
    report_domains: list[str],
    report_addresses: list[str],
    now_ms: int,
    grace_seconds: int,
    internal_date_source: str,
    dry_run: bool,
    seed: bool,
    backfill: bool,
    force_single: bool,
    max_attempts: int,
    full_msg_preloaded: dict | None = None,
) -> None:
    if info.get("message_state") not in (None, 1):
        return

    if is_google_dmarc_report(info, report_domains, report_addresses):
        stats.skipped_reports += 1
        if not dry_run:
            state[mid] = {
                "ts": time.time(),
                "status": "excluded/google-dmarc",
                "mailbox": mailbox,
            }
        print(f"  skipped (Google DMARC report): {mailbox} {mid}")
        return

    epoch_ms = int(info.get("internal_date") or 0)
    if not force_single and not backfill and epoch_ms > 0:
        age_ms = now_ms - epoch_ms
        if age_ms < grace_seconds * 1000:
            stats.skipped_grace += 1
            return

    smtp_id = str(info.get("smtp_message_id") or "").strip()
    if not smtp_id:
        subj = str(info.get("subject") or (triage_fallback or {}).get("subject") or "")[:60]
        print(f"  skipped (no smtp_message_id): {mailbox} {subj}", file=sys.stderr)
        return

    if seed:
        if not dry_run:
            state[mid] = {"ts": time.time(), "status": "seeded", "mailbox": mailbox}
        return

    stats.checked += 1
    fallback_from = str((triage_fallback or {}).get("from") or "")
    fallback_date = str((triage_fallback or {}).get("date") or info.get("date_formatted") or "")
    sender_display = _format_sender(info, fallback_from)
    from_addr = _extract_sender_addr(info, fallback_from)
    subject = str(info.get("subject") or (triage_fallback or {}).get("subject") or "(no subject)")
    date_str = _format_local_date(epoch_ms, fallback_date)

    st = gmail_status(token, smtp_id, from_addr, subject, epoch_ms)
    if st == "ok":
        if not dry_run:
            state[mid] = {"ts": time.time(), "status": "ok", "mailbox": mailbox, "folder": folder}
        if force_single:
            print(f"  already in Gmail (ok): [{mailbox}/{folder}] {date_str} {sender_display} | {subject}")
        return

    if st in {"spam", "trash"}:
        stats.gmail_spam_or_trash += 1
        if folder.upper() == "INBOX":
            preview = _body_preview(full_msg_preloaded or info, limit=300)
            where = i18n.t("recon.where_spam" if st == "spam" else "recon.where_trash")
            alert = i18n.t(
                "recon.gmail_spam",
                where=where,
                mailbox=mailbox,
                sender=sender_display,
                subject=subject,
                date=date_str,
            )
            if preview:
                alert += i18n.t("recon.preview", preview=preview)
            stats.alerts.append(alert)
            print(f"  gmail {st}: [{mailbox}] {date_str} {sender_display} | {subject}")
        if not dry_run:
            state[mid] = {
                "ts": time.time(),
                "status": f"gmail_{st}",
                "mailbox": mailbox,
                "folder": folder,
            }
        return

    # st == "missing"
    if dry_run:
        if folder.upper() == "SPAM":
            stats.spam_archived += 1
            print(f"  [dry-run] would archive Feishu SPAM: [{mailbox}] {date_str} {sender_display} | {subject}")
        else:
            stats.imported += 1
            print(f"  [dry-run] would import to INBOX: [{mailbox}] {date_str} {sender_display} | {subject}")
        return

    prev = state.get(mid) if isinstance(state.get(mid), dict) else {}
    prev_attempts = int(prev.get("attempts") or 0) if prev.get("status") == "import_failed" else 0

    try:
        full_msg, imported_res, downloaded, failed_atts = _import_single_message(
            feishu=feishu,
            token=token,
            label_cache=label_cache,
            mailbox=mailbox,
            folder=folder,
            message_id=mid,
            full_msg=full_msg_preloaded,
            internal_date_source=internal_date_source,
            dry_run=False,
        )
        gmail_id = str((imported_res or {}).get("id") or "")
        gmail_labels = list((imported_res or {}).get("labelIds") or [])

        if folder.upper() == "SPAM":
            stats.spam_archived += 1
            state[mid] = {
                "ts": time.time(),
                "status": "spam_archived",
                "mailbox": mailbox,
                "folder": folder,
                "gmail_id": gmail_id,
                "gmail_labels": gmail_labels,
            }
            print(f"  archived Feishu SPAM -> {gmail_id}: [{mailbox}] {date_str} {sender_display} | {subject}")
            if is_sensitive_spam(full_msg):
                alert = i18n.t(
                    "recon.feishu_spam_sensitive",
                    mailbox=mailbox,
                    sender=sender_display,
                    subject=subject,
                    date=date_str,
                )
                preview = _body_preview(full_msg, limit=300)
                if preview:
                    alert += i18n.t("recon.preview", preview=preview)
                stats.alerts.append(alert)
        else:
            stats.imported += 1
            state[mid] = {
                "ts": time.time(),
                "status": "imported",
                "mailbox": mailbox,
                "folder": folder,
                "gmail_id": gmail_id,
                "gmail_labels": gmail_labels,
                "failed_attachments": [f.filename for f in failed_atts],
            }
            print(
                f"  imported -> {gmail_id} labels={gmail_labels}: "
                f"[{mailbox}] {date_str} {sender_display} | {subject}"
            )
            alert = i18n.t(
                "recon.imported",
                mailbox=mailbox,
                sender=sender_display,
                subject=subject,
                date=date_str,
            )
            preview = _body_preview(full_msg, limit=400)
            if preview:
                alert += i18n.t("recon.preview", preview=preview)
            regular_names = [a.filename for a in downloaded if not a.is_inline]
            if regular_names:
                alert += i18n.t("recon.attachments", attachments=", ".join(regular_names))
            if failed_atts:
                alert += i18n.t(
                    "recon.failed_attachments",
                    attachments=", ".join(f"{f.filename} ({f.reason})" for f in failed_atts),
                )
            stats.alerts.append(alert)
    except Exception as e:
        attempts = prev_attempts + 1
        stats.failed += 1
        exhausted = attempts >= max_attempts
        status = "import_exhausted" if exhausted else "import_failed"
        err_text = str(e)[:300]
        state[mid] = {
            "ts": time.time(),
            "status": status,
            "attempts": attempts,
            "last_error": err_text,
            "mailbox": mailbox,
            "folder": folder,
            "from": sender_display,
            "subject": subject,
        }
        print(
            f"  import failed ({attempts}/{max_attempts}) [{mailbox}/{folder}] "
            f"{sender_display} | {subject}: {err_text}",
            file=sys.stderr,
        )
        if exhausted:
            stats.alerts.append(
                i18n.t(
                    "recon.exhausted",
                    attempts=attempts,
                    mailbox=mailbox,
                    sender=sender_display,
                    subject=subject,
                    date=date_str,
                    error=err_text,
                )
            )
        elif attempts >= 2:
            stats.alerts.append(
                i18n.t(
                    "recon.failed",
                    attempts=attempts,
                    max_attempts=max_attempts,
                    mailbox=mailbox,
                    sender=sender_display,
                    subject=subject,
                    date=date_str,
                    error=err_text,
                )
            )


def _update_health_and_notify(
    health: dict,
    *,
    run_errors: list[str],
    now_ts: float,
    dry_run: bool,
    no_notify: bool,
) -> None:
    if dry_run:
        return
    health["last_run_ts"] = now_ts
    if run_errors:
        prev_fail = int(health.get("consecutive_failures") or 0)
        count = prev_fail + 1
        health["consecutive_failures"] = count
        health["last_error"] = "; ".join(run_errors)[:500]
        should_alert = count == HEALTH_ALERT_THRESHOLD or (
            count > HEALTH_ALERT_THRESHOLD
            and (count - HEALTH_ALERT_THRESHOLD) % HEALTH_ALERT_REMIND_EVERY == 0
        )
        if should_alert and not no_notify:
            last_ok_ts = float(health.get("last_ok_ts") or 0)
            last_ok_str = (
                datetime.fromtimestamp(last_ok_ts, tz=timezone.utc)
                .astimezone(settings.tz())
                .strftime("%Y-%m-%d %H:%M")
                if last_ok_ts > 0
                else "never"
            )
            try:
                notify.post(
                    i18n.t(
                        "recon.health_down",
                        count=count,
                        last_ok=last_ok_str,
                        error=health["last_error"],
                    )
                )
                health["alerted_down"] = True
            except Exception as ne:
                print(f"  failed to post health alert to Telegram: {ne}", file=sys.stderr)
    else:
        prev_fail = int(health.get("consecutive_failures") or 0)
        was_alerted = bool(health.get("alerted_down"))
        health["consecutive_failures"] = 0
        health["last_ok_ts"] = now_ts
        health["last_error"] = ""
        health["alerted_down"] = False
        if was_alerted and prev_fail > 0 and not no_notify:
            try:
                notify.post(i18n.t("recon.health_recovered", count=prev_fail))
            except Exception as ne:
                print(f"  failed to post recovery alert to Telegram: {ne}", file=sys.stderr)
    save_health(health)


def reconcile(
    *,
    window_hours: int,
    grace_seconds: int,
    dry_run: bool,
    seed: bool = False,
    backfill: bool = False,
    no_notify: bool = False,
    include_spam: bool = True,
    cli_mailboxes: list[str] | None = None,
    only_message_id: str = "",
) -> int:
    settings.load_env()
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = LOCK_PATH.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("reconcile skipped: another instance is already running")
        lock_fh.close()
        return 0
    try:
        return _reconcile_locked(
            window_hours=window_hours,
            grace_seconds=grace_seconds,
            dry_run=dry_run,
            seed=seed,
            backfill=backfill,
            no_notify=no_notify,
            include_spam=include_spam,
            cli_mailboxes=cli_mailboxes,
            only_message_id=only_message_id,
        )
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def _reconcile_locked(
    *,
    window_hours: int,
    grace_seconds: int,
    dry_run: bool,
    seed: bool = False,
    backfill: bool = False,
    no_notify: bool = False,
    include_spam: bool = True,
    cli_mailboxes: list[str] | None = None,
    only_message_id: str = "",
) -> int:
    now_ts = time.time()
    now_ms = int(now_ts * 1000)

    health = load_health()
    state = load_state()
    stats = ReconcileStats()
    label_cache: dict[str, str] = {}

    profile = _require("WHALEMAIL_RECON_LARK_PROFILE")
    cli = _env("WHALEMAIL_LARK_CLI", "lark-cli")
    configured_mailboxes = _env("WHALEMAIL_RECON_MAILBOXES", "auto")
    exclude_mailboxes = _split_csv(_env("WHALEMAIL_RECON_EXCLUDE_MAILBOXES"))
    report_domains = _split_csv(_env("WHALEMAIL_RECON_ARCHIVED_REPORT_DOMAINS"))
    report_addresses = _split_csv(_env("WHALEMAIL_RECON_ARCHIVED_REPORT_ADDRESSES"))
    max_attempts = int(_env("WHALEMAIL_RECON_MAX_ATTEMPTS", str(DEFAULT_MAX_ATTEMPTS)))
    token_path = _env("WHALEMAIL_GMAIL_TOKEN", str(ROOT / "config" / "token.json"))

    internal_date_source = "dateHeader" if backfill else "receivedTime"
    feishu = FeishuMailClient(profile=profile, cli=cli)

    try:
        token = auth.load_access_token(token_path)
        mailboxes = resolve_mailboxes(feishu, configured_mailboxes, exclude_mailboxes, cli_mailboxes)
    except Exception as e:
        stats.run_errors.append(str(e))
        print(f"fatal setup error: {e}", file=sys.stderr)
        if not only_message_id:
            _update_health_and_notify(
                health, run_errors=stats.run_errors, now_ts=now_ts, dry_run=dry_run, no_notify=no_notify
            )
        return 1

    if only_message_id:
        if len(mailboxes) != 1:
            sys.exit("--only-message-id requires exactly one --mailbox")
        mb = mailboxes[0]
        full_msg = feishu.fetch_message_full(mb, only_message_id)
        folder = str(full_msg.get("folder_id") or "INBOX")
        _process_candidate(
            feishu=feishu,
            token=token,
            label_cache=label_cache,
            state=state,
            stats=stats,
            mailbox=mb,
            folder=folder,
            mid=only_message_id,
            info=full_msg,
            triage_fallback=None,
            report_domains=report_domains,
            report_addresses=report_addresses,
            now_ms=now_ms,
            grace_seconds=grace_seconds,
            internal_date_source=internal_date_source,
            dry_run=dry_run,
            seed=seed,
            backfill=backfill,
            force_single=True,
            max_attempts=max_attempts,
            full_msg_preloaded=full_msg,
        )
        if not dry_run:
            save_state(state)
        if stats.alerts and not dry_run and not no_notify:
            post_telegram_chunks(i18n.t("recon.header"), stats.alerts)
        return 0 if stats.failed == 0 else 1

    eff_window = window_hours if backfill else effective_window_hours(window_hours, health, now_ts)
    cutoff_ms = now_ms - eff_window * 3600 * 1000
    since_dt = datetime.fromtimestamp(cutoff_ms / 1000.0, tz=timezone.utc).astimezone(settings.tz())
    folders = ["INBOX", "SPAM"] if include_spam else ["INBOX"]

    print(
        f"reconcile start: mailboxes={len(mailboxes)} folders={folders} "
        f"window={eff_window}h grace={grace_seconds}s mode={'backfill' if backfill else 'live'}"
        f"{' (dry-run)' if dry_run else ''}"
    )

    for mb in mailboxes:
        for folder in folders:
            try:
                listed = feishu.list_folder_messages(mb, folder=folder, since=since_dt)
            except Exception as e:
                err = f"{mb}/{folder} list failed: {e}"
                stats.run_errors.append(err)
                print(f"  ERROR: {err}", file=sys.stderr)
                continue

            triage_cutoff_naive = since_dt.replace(tzinfo=None) - timedelta(hours=24)
            pending_triage = []
            for m in listed:
                mid = m.get("message_id")
                if not mid or is_terminal_state(state.get(mid)):
                    continue
                if isinstance(state.get(mid), dict) and state[mid].get("status") == "import_failed":
                    pending_triage.append(m)
                    continue
                dt = parse_triage_date(str(m.get("date") or ""))
                if dt is not None:
                    dt_naive = (
                        dt.astimezone(settings.tz()).replace(tzinfo=None) if dt.tzinfo else dt
                    )
                    if dt_naive < triage_cutoff_naive:
                        continue
                pending_triage.append(m)
            if not pending_triage:
                continue

            try:
                by_id = feishu.fetch_messages_metadata(
                    mb, [m["message_id"] for m in pending_triage]
                )
            except Exception as e:
                err = f"{mb}/{folder} metadata fetch failed: {e}"
                stats.run_errors.append(err)
                print(f"  ERROR: {err}", file=sys.stderr)
                continue

            for tri in pending_triage:
                mid = tri["message_id"]
                info = by_id.get(mid) or {}
                epoch_ms = int(info.get("internal_date") or 0)
                if epoch_ms > 0 and epoch_ms < cutoff_ms:
                    continue
                try:
                    _process_candidate(
                        feishu=feishu,
                        token=token,
                        label_cache=label_cache,
                        state=state,
                        stats=stats,
                        mailbox=mb,
                        folder=folder,
                        mid=mid,
                        info=info,
                        triage_fallback=tri,
                        report_domains=report_domains,
                        report_addresses=report_addresses,
                        now_ms=now_ms,
                        grace_seconds=grace_seconds,
                        internal_date_source=internal_date_source,
                        dry_run=dry_run,
                        seed=seed,
                        backfill=backfill,
                        force_single=False,
                        max_attempts=max_attempts,
                    )
                except Exception as e:
                    err = f"{mb}/{folder}/{mid} check failed: {e}"
                    stats.run_errors.append(err)
                    print(f"  ERROR: {err}", file=sys.stderr)
            # Persist incrementally after each mailbox/folder so crashes never lose imported IDs.
            if not dry_run:
                save_state(state)

    if seed:
        if not dry_run:
            save_state(state)
        print(f"seed done: {len(state)} messages in state")
        return 0

    print(
        f"reconcile done: checked={stats.checked} imported={stats.imported} "
        f"spam_archived={stats.spam_archived} gmail_spam_trash={stats.gmail_spam_or_trash} "
        f"skipped_grace={stats.skipped_grace} skipped_reports={stats.skipped_reports} "
        f"failed={stats.failed} run_errors={len(stats.run_errors)} (window={eff_window}h)"
    )

    if stats.alerts and not dry_run and not no_notify:
        try:
            post_telegram_chunks(i18n.t("recon.header"), stats.alerts)
        except Exception as e:
            stats.run_errors.append(f"telegram post failed: {e}")
            print(f"  ERROR: telegram post failed: {e}", file=sys.stderr)

    if not dry_run:
        save_state(state)

    if not backfill and not cli_mailboxes:
        _update_health_and_notify(
            health,
            run_errors=stats.run_errors,
            now_ts=now_ts,
            dry_run=dry_run,
            no_notify=no_notify,
        )

    return 0 if not stats.run_errors and stats.failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Feishu -> Gmail Plan B reconciliation (messages.import)")
    ap.add_argument("--window", type=int, default=0, help="lookback window in hours (default: env or 168)")
    ap.add_argument("--grace", type=int, default=-1, help="arrival grace period in seconds (default: env or 180)")
    ap.add_argument("--mailbox", action="append", default=[], help="restrict to specific mailbox(es)")
    ap.add_argument("--only-message-id", default="", help="reconcile one specific Feishu message ID")
    ap.add_argument("--backfill", action="store_true", help="historical backfill mode (dateHeader, no grace)")
    ap.add_argument("--dry-run", action="store_true", help="inspect only; no import, alert or state write")
    ap.add_argument("--no-notify", action="store_true", help="suppress Telegram notifications")
    ap.add_argument("--no-spam", action="store_true", help="skip Feishu SPAM folder scanning")
    ap.add_argument("--seed", action="store_true", help="mark window messages as handled without importing")
    args = ap.parse_args()

    settings.load_env()
    window = args.window or int(_env("WHALEMAIL_RECON_WINDOW_HOURS", str(DEFAULT_WINDOW_HOURS)))
    grace = (
        args.grace
        if args.grace >= 0
        else int(_env("WHALEMAIL_RECON_GRACE_SECONDS", str(DEFAULT_GRACE_SECONDS)))
    )
    return reconcile(
        window_hours=window,
        grace_seconds=grace,
        dry_run=args.dry_run,
        seed=args.seed,
        backfill=args.backfill,
        no_notify=args.no_notify,
        include_spam=not args.no_spam,
        cli_mailboxes=args.mailbox or None,
        only_message_id=args.only_message_id.strip(),
    )


if __name__ == "__main__":
    sys.exit(main())
