"""Feishu (Lark) Mail OpenAPI client via lark-cli and attachment downloader."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

DEFAULT_MAX_ATTACHMENT_BYTES = 35 * 1024 * 1024


class FeishuClientError(RuntimeError):
    """Raised when a Feishu CLI or attachment download operation fails."""


def parse_triage_date(raw: str) -> datetime | None:
    """Parse date strings returned by ``lark-cli mail +triage`` into naive/aware datetimes."""
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_json(stdout: str, stderr: str, args: list[str]) -> dict:
    start = stdout.find("{")
    if start < 0:
        detail = (stderr or stdout or "empty output").strip()[:400]
        raise FeishuClientError(f"lark-cli returned no JSON for {' '.join(args)}: {detail}")
    try:
        data = json.loads(stdout[start:])
    except json.JSONDecodeError as e:
        raise FeishuClientError(f"lark-cli invalid JSON for {' '.join(args)}: {e}") from e
    if isinstance(data, dict) and data.get("ok") is False:
        err = data.get("error") or {}
        msg = err.get("message") or json.dumps(err, ensure_ascii=False)[:300]
        raise FeishuClientError(f"lark-cli error for {' '.join(args)}: {msg}")
    return data


def _is_retryable_error(exc: Exception) -> bool:
    s = str(exc).lower()
    return any(
        needle in s
        for needle in (
            "429",
            "too many requests",
            "rate limit",
            "frequency limit",
            "timeout",
            "timed out",
            "temporary",
            "502",
            "503",
            "504",
            "connection reset",
            "eof",
        )
    )


class FeishuMailClient:
    """Thin wrapper over ``lark-cli --as user mail ...`` with pagination and retry."""

    def __init__(self, profile: str, cli: str = "lark-cli", *, timeout: int = 120) -> None:
        self.profile = profile
        self.cli = cli
        self.timeout = timeout

    def run_json(self, args: list[str], *, retries: int = 3, backoff: float = 2.0) -> dict:
        cmd = [self.cli, "--profile", self.profile, *args]
        last: Exception | None = None
        for attempt in range(retries):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
                if r.returncode != 0 and "{" not in r.stdout:
                    raise FeishuClientError(
                        f"lark-cli exited {r.returncode}: {(r.stderr or r.stdout).strip()[:400]}"
                    )
                return _extract_json(r.stdout, r.stderr, args)
            except (FeishuClientError, subprocess.TimeoutExpired, OSError) as e:
                last = e
                if attempt == retries - 1 or not _is_retryable_error(e):
                    raise
                time.sleep(backoff * (2**attempt))
        raise last  # type: ignore[misc]

    def accessible_mailboxes(self) -> list[str]:
        """Discover all Feishu mailboxes accessible to the configured user profile."""
        res = self.run_json(
            ["--as", "user", "mail", "user_mailboxes", "accessible_mailboxes", "--user-mailbox-id", "me"]
        )
        items = (res.get("data") or {}).get("accessible_mailboxes") or []
        out: list[str] = []
        seen: set[str] = set()
        for item in items:
            addr = str(item.get("email_address") or "").strip()
            key = addr.casefold()
            if addr and key not in seen:
                seen.add(key)
                out.append(addr)
        return out

    def list_folder_messages(
        self,
        mailbox: str,
        *,
        folder: str = "INBOX",
        since: datetime | None = None,
        page_size: int = 20,
        max_pages: int = 60,
    ) -> list[dict]:
        """List messages in ``folder`` with automatic pagination down to ``since`` (plus a 24h buffer)."""
        # Keep a 24h buffer when deciding pagination stop because +triage dates have minute precision
        # and local-timezone formatting; exact filtering uses internal_date later.
        stop_before: datetime | None = None
        if since is not None:
            base = since.replace(tzinfo=None) if since.tzinfo else since
            stop_before = base - timedelta(hours=24)

        collected: list[dict] = []
        seen_ids: set[str] = set()
        page_token = ""

        for _ in range(max_pages):
            args = [
                "--as",
                "user",
                "mail",
                "+triage",
                "--mailbox",
                mailbox,
                "--folder",
                folder,
                "--max",
                str(page_size),
                "--format",
                "json",
            ]
            if page_token:
                args.extend(["--page-token", page_token])
            res = self.run_json(args)
            msgs = res.get("messages") or (res.get("data") or {}).get("messages") or []
            if not msgs:
                break

            oldest_on_page: datetime | None = None
            for m in msgs:
                mid = m.get("message_id")
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                collected.append(m)
                dt = parse_triage_date(str(m.get("date") or ""))
                if dt is not None:
                    dt_naive = dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
                    if oldest_on_page is None or dt_naive < oldest_on_page:
                        oldest_on_page = dt_naive

            has_more = bool(res.get("has_more"))
            next_token = str(res.get("page_token") or "")
            if not has_more or not next_token:
                break
            if stop_before is not None and oldest_on_page is not None and oldest_on_page < stop_before:
                break
            page_token = next_token

        return collected

    def fetch_messages_metadata(
        self, mailbox: str, message_ids: list[str], *, batch_size: int = 40
    ) -> dict[str, dict]:
        """Batch-fetch message metadata (without HTML body) for deduplication and filtering."""
        by_id: dict[str, dict] = {}
        for i in range(0, len(message_ids), batch_size):
            chunk = message_ids[i : i + batch_size]
            res = self.run_json(
                [
                    "--as",
                    "user",
                    "mail",
                    "+messages",
                    "--mailbox",
                    mailbox,
                    "--message-ids",
                    ",".join(chunk),
                    "--html=false",
                    "--format",
                    "json",
                ]
            )
            items = res.get("messages") or (res.get("data") or {}).get("messages") or []
            for item in items:
                mid = item.get("message_id")
                if mid:
                    by_id[mid] = item
        return by_id

    def fetch_message_full(self, mailbox: str, message_id: str) -> dict:
        """Fetch full decoded message (headers, plain text, HTML, attachments metadata)."""
        res = self.run_json(
            [
                "--as",
                "user",
                "mail",
                "+message",
                "--mailbox",
                mailbox,
                "--message-id",
                message_id,
                "--html=true",
                "--format",
                "json",
            ]
        )
        msg = res.get("data")
        if not isinstance(msg, dict) or not msg.get("message_id"):
            raise FeishuClientError(f"unexpected +message response for {mailbox}/{message_id}")
        return msg

    def get_attachment_download_urls(
        self, mailbox: str, message_id: str, attachment_ids: list[str]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Fetch pre-signed download URLs for attachments with exponential backoff on rate limits."""
        if not attachment_ids:
            return {}, {}
        args = [
            "--as",
            "user",
            "mail",
            "user_mailbox.message.attachments",
            "download_url",
            "--user-mailbox-id",
            mailbox,
            "--message-id",
            message_id,
        ]
        for aid in attachment_ids:
            args.extend(["--attachment-ids", aid])
        res = self.run_json(args, retries=5, backoff=2.0)
        data = res.get("data") or {}
        urls: dict[str, str] = {}
        for entry in data.get("download_urls") or []:
            aid = str(entry.get("attachment_id") or "")
            url = str(entry.get("download_url") or "")
            if aid and url:
                urls[aid] = url
        failed: dict[str, str] = {}
        for entry in data.get("failed_reasons") or []:
            aid = str(entry.get("attachment_id") or "")
            reason = str(entry.get("reason") or "failed")
            if aid:
                failed[aid] = reason
        for aid in data.get("failed_ids") or []:
            failed.setdefault(str(aid), "failed")
        return urls, failed


def download_attachment_bytes(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    timeout: int = 60,
    retries: int = 4,
    backoff: float = 2.0,
) -> bytes:
    """Download binary attachment content from a Feishu pre-signed URL with retry and size limit."""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise FeishuClientError(
                        f"attachment exceeds max size ({int(cl)} > {max_bytes} bytes)"
                    )
                chunks: list[bytes] = []
                total = 0
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes:
                        raise FeishuClientError(f"attachment exceeds max size (> {max_bytes} bytes)")
                    chunks.append(buf)
                return b"".join(chunks)
        except urllib.error.HTTPError as e:
            last = e
            code = e.code
            e.close()
            if code in {429, 500, 502, 503, 504} and attempt < retries - 1:
                time.sleep(backoff * (2**attempt))
                continue
            raise FeishuClientError(f"attachment download HTTP {code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(backoff * (2**attempt))
                continue
            raise FeishuClientError(f"attachment download failed: {e}") from e
    raise FeishuClientError(f"attachment download failed: {last}")
