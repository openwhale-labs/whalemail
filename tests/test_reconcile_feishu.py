"""Offline tests for scripts/reconcile_feishu.py Plan B logic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_recon():
    spec = importlib.util.spec_from_file_location(
        "reconcile_feishu_v2", ROOT / "scripts" / "reconcile_feishu.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


recon = _load_recon()


class _FakeFeishu:
    def __init__(self, mailboxes=None, full_msg=None, fail_import=False):
        self._mailboxes = mailboxes or []
        self._full_msg = full_msg
        self._fail_import = fail_import

    def accessible_mailboxes(self):
        return list(self._mailboxes)

    def fetch_message_full(self, mailbox, message_id):
        if self._fail_import:
            raise RuntimeError("rate limit 429")
        return dict(self._full_msg)

    def get_attachment_download_urls(self, mailbox, message_id, attachment_ids):
        return {}, {}


def test_resolve_mailboxes_auto_with_excludes():
    feishu = _FakeFeishu(
        mailboxes=[
            "ningjing@arrway.com",
            "hi@noetherly.com",
            "apple.us@arrway.com",
            "piao@arrway.com",
            "hello@codefaster.co",
        ]
    )
    res = recon.resolve_mailboxes(
        feishu,
        "auto",
        ["APPLE.US@arrway.com", "piao@arrway.com", "hello@codefaster.co"],
    )
    assert res == ["ningjing@arrway.com", "hi@noetherly.com"]


def test_resolve_mailboxes_auto_includes_new_mailboxes_by_default():
    feishu = _FakeFeishu(
        mailboxes=[
            "ningjing@arrway.com",
            "apple.us@arrway.com",
            "piao@arrway.com",
            "hello@codefaster.co",
            "brand-new@noetherly.com",
        ]
    )
    res = recon.resolve_mailboxes(feishu, "auto", [])
    assert res == [
        "ningjing@arrway.com",
        "apple.us@arrway.com",
        "piao@arrway.com",
        "hello@codefaster.co",
        "brand-new@noetherly.com",
    ]


def test_alias_addressed_message_is_reconciled_and_preserves_alias_to(monkeypatch):
    monkeypatch.setattr(recon, "gmail_status", lambda *a, **kw: "missing")
    monkeypatch.setattr(recon.importer, "ensure_label", lambda tok, name, cache=None: f"LBL_{name}")
    imported_calls: list[dict] = []

    def fake_import(token, raw_mime, *, label_ids, **kw):
        imported_calls.append({"label_ids": label_ids, "raw_mime": raw_mime})
        return {"id": "gm_alias_1", "labelIds": label_ids}

    monkeypatch.setattr(recon.importer, "import_message", fake_import)

    full_msg = {
        "message_id": "alias-1",
        "smtp_message_id": "alias1@email.apple.com",
        "internal_date": "1793778812974",
        "head_from": {"mail_address": "appleid@id.apple.com", "name": "Apple"},
        "to": [{"mail_address": "apple.hk@arrway.com", "name": ""}],
        "cc": [{"mail_address": "apple.sg@arrway.com", "name": ""}],
        "subject": "Verify your Apple Account email address",
        "body_plain_text": "Verification code: 123456",
        "attachments": [],
        "message_state": 1,
    }
    state: dict = {}
    stats = recon.ReconcileStats()
    recon._process_candidate(
        feishu=_FakeFeishu(full_msg=full_msg),
        token="tok",
        label_cache={},
        state=state,
        stats=stats,
        mailbox="apple.us@arrway.com",
        folder="INBOX",
        mid="alias-1",
        info=full_msg,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=1_800_000_000_000,
        grace_seconds=180,
        internal_date_source="dateHeader",
        dry_run=False,
        seed=False,
        backfill=True,
        force_single=False,
        max_attempts=6,
    )
    assert stats.imported == 1
    assert state["alias-1"]["status"] == "imported"
    assert len(imported_calls) == 1
    raw_text = imported_calls[0]["raw_mime"].decode("utf-8", errors="replace")
    assert "To: apple.hk@arrway.com" in raw_text
    assert "Cc: apple.sg@arrway.com" in raw_text
    assert "X-Whalemail-Source-Mailbox: apple.us@arrway.com" in raw_text
    assert "INBOX" in imported_calls[0]["label_ids"]
    assert "SENT" not in imported_calls[0]["label_ids"]


def test_effective_window_extends_after_outage():
    now = 1_800_000_000.0
    assert recon.effective_window_hours(168, {"last_ok_ts": now - 3600}, now) == 168
    # Outage of 200h -> 200 + 24 = 224h
    assert recon.effective_window_hours(168, {"last_ok_ts": now - 200 * 3600}, now) == 224
    # Very long outage -> capped at 720h
    assert recon.effective_window_hours(168, {"last_ok_ts": now - 2000 * 3600}, now) == 720


def test_grace_period_skips_without_writing_state(monkeypatch):
    monkeypatch.setattr(recon, "gmail_status", lambda *a, **kw: "missing")
    state: dict = {}
    stats = recon.ReconcileStats()
    now_ms = 1_800_000_000_000
    info = {
        "message_id": "fresh-1",
        "smtp_message_id": "fresh@example.com",
        "internal_date": str(now_ms - 60_000),  # 60s old < 180s grace
        "head_from": {"mail_address": "a@example.com", "name": "A"},
        "subject": "Just arrived",
        "message_state": 1,
    }
    recon._process_candidate(
        feishu=_FakeFeishu(),
        token="tok",
        label_cache={},
        state=state,
        stats=stats,
        mailbox="hi@noetherly.com",
        folder="INBOX",
        mid="fresh-1",
        info=info,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=now_ms,
        grace_seconds=180,
        internal_date_source="receivedTime",
        dry_run=False,
        seed=False,
        backfill=False,
        force_single=False,
        max_attempts=6,
    )
    assert stats.skipped_grace == 1
    assert "fresh-1" not in state


def test_failed_import_retries_and_alerts_on_consecutive_failures(monkeypatch):
    monkeypatch.setattr(recon, "gmail_status", lambda *a, **kw: "missing")
    state: dict = {}
    now_ms = 1_800_000_000_000
    info = {
        "message_id": "m-fail",
        "smtp_message_id": "fail@example.com",
        "internal_date": str(now_ms - 600_000),
        "head_from": {"mail_address": "no-reply@duolingo.com", "name": "Duolingo"},
        "to": [{"mail_address": "hi@noetherly.com", "name": ""}],
        "subject": "Thank you for applying to Duolingo!",
        "message_state": 1,
    }
    feishu = _FakeFeishu(fail_import=True)

    # Attempt 1: recorded as import_failed (NOT terminal), no consecutive alert yet
    s1 = recon.ReconcileStats()
    recon._process_candidate(
        feishu=feishu,
        token="tok",
        label_cache={},
        state=state,
        stats=s1,
        mailbox="hi@noetherly.com",
        folder="INBOX",
        mid="m-fail",
        info=info,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=now_ms,
        grace_seconds=180,
        internal_date_source="receivedTime",
        dry_run=False,
        seed=False,
        backfill=False,
        force_single=False,
        max_attempts=3,
    )
    assert state["m-fail"]["status"] == "import_failed"
    assert state["m-fail"]["attempts"] == 1
    assert not recon.is_terminal_state(state["m-fail"])
    assert s1.alerts == []

    # Attempt 2: consecutive failure alert includes mailbox, sender, full subject
    s2 = recon.ReconcileStats()
    recon._process_candidate(
        feishu=feishu,
        token="tok",
        label_cache={},
        state=state,
        stats=s2,
        mailbox="hi@noetherly.com",
        folder="INBOX",
        mid="m-fail",
        info=info,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=now_ms,
        grace_seconds=180,
        internal_date_source="receivedTime",
        dry_run=False,
        seed=False,
        backfill=False,
        force_single=False,
        max_attempts=3,
    )
    assert state["m-fail"]["status"] == "import_failed"
    assert state["m-fail"]["attempts"] == 2
    assert len(s2.alerts) == 1
    assert "hi@noetherly.com" in s2.alerts[0]
    assert "no-reply@duolingo.com" in s2.alerts[0]
    assert "Thank you for applying to Duolingo!" in s2.alerts[0]

    # Attempt 3: reaches max_attempts -> import_exhausted (terminal) with alert
    s3 = recon.ReconcileStats()
    recon._process_candidate(
        feishu=feishu,
        token="tok",
        label_cache={},
        state=state,
        stats=s3,
        mailbox="hi@noetherly.com",
        folder="INBOX",
        mid="m-fail",
        info=info,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=now_ms,
        grace_seconds=180,
        internal_date_source="receivedTime",
        dry_run=False,
        seed=False,
        backfill=False,
        force_single=False,
        max_attempts=3,
    )
    assert state["m-fail"]["status"] == "import_exhausted"
    assert recon.is_terminal_state(state["m-fail"])
    assert len(s3.alerts) == 1


def test_feishu_spam_imports_without_inbox_and_alerts_if_sensitive(monkeypatch):
    monkeypatch.setattr(recon, "gmail_status", lambda *a, **kw: "missing")
    monkeypatch.setattr(recon.importer, "ensure_label", lambda tok, name, cache=None: f"LBL_{name}")
    imported_calls: list[dict] = []

    def fake_import(token, raw_mime, *, label_ids, **kw):
        imported_calls.append({"label_ids": label_ids, "raw_mime": raw_mime})
        return {"id": "gm_spam_1", "labelIds": label_ids}

    monkeypatch.setattr(recon.importer, "import_message", fake_import)

    full_msg = {
        "message_id": "spam-1",
        "smtp_message_id": "spam1@openai.com",
        "internal_date": "1797000000000",
        "head_from": {"mail_address": "noreply@tm.openai.com", "name": "OpenAI"},
        "to": [{"mail_address": "support@acousmos.com", "name": ""}],
        "subject": "Action Required: Subscription Payment Failed",
        "body_plain_text": "Please update your billing card.",
        "attachments": [],
        "message_state": 1,
    }
    state: dict = {}
    stats = recon.ReconcileStats()
    recon._process_candidate(
        feishu=_FakeFeishu(full_msg=full_msg),
        token="tok",
        label_cache={},
        state=state,
        stats=stats,
        mailbox="support@acousmos.com",
        folder="SPAM",
        mid="spam-1",
        info=full_msg,
        triage_fallback=None,
        report_domains=[],
        report_addresses=[],
        now_ms=1_800_000_000_000,
        grace_seconds=180,
        internal_date_source="receivedTime",
        dry_run=False,
        seed=False,
        backfill=False,
        force_single=False,
        max_attempts=6,
    )
    assert len(imported_calls) == 1
    assert imported_calls[0]["label_ids"] == ["LBL_Whalemail/Feishu-Spam"]
    assert "INBOX" not in imported_calls[0]["label_ids"]
    assert "SENT" not in imported_calls[0]["label_ids"]
    assert state["spam-1"]["status"] == "spam_archived"
    assert len(stats.alerts) == 1
    assert "Subscription Payment Failed" in stats.alerts[0]


def test_health_consecutive_failures_and_recovery_alerts(monkeypatch, tmp_path):
    posted: list[str] = []
    monkeypatch.setattr(recon.notify, "post", lambda text, **kw: posted.append(text) or 1)
    monkeypatch.setattr(recon, "HEALTH_PATH", tmp_path / "health.json")

    health: dict = {"last_ok_ts": 1_799_990_000.0}
    for i in range(1, 4):
        recon._update_health_and_notify(
            health, run_errors=["keychain error"], now_ts=1_800_000_000.0 + i * 300, dry_run=False, no_notify=False
        )
    assert health["consecutive_failures"] == 3
    assert health["alerted_down"] is True
    assert len(posted) == 1
    assert "keychain error" in posted[0]

    recon._update_health_and_notify(
        health, run_errors=[], now_ts=1_800_002_000.0, dry_run=False, no_notify=False
    )
    assert health["consecutive_failures"] == 0
    assert health["alerted_down"] is False
    assert len(posted) == 2
