"""Offline tests for Gmail users.messages.import and label helpers."""

from __future__ import annotations

import json
import urllib.parse

from adapters.gmail.gmail_reader import importer


def test_build_multipart_related_contains_metadata_and_rfc822():
    raw_mime = b"From: a@example.com\r\nSubject: Hi\r\n\r\nHello"
    body, content_type = importer.build_multipart_related(
        {"labelIds": ["INBOX", "Label_1"]}, raw_mime, boundary="testb"
    )
    assert content_type == "multipart/related; boundary=testb"
    assert b"--testb\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" in body
    assert b'{"labelIds": ["INBOX", "Label_1"]}' in body
    assert b"--testb\r\nContent-Type: message/rfc822\r\n\r\n" + raw_mime in body
    assert body.endswith(b"\r\n--testb--\r\n")


def test_ensure_label_caches_and_creates(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_get(token, path, params=None):
        calls.append(("GET", path))
        return {"labels": [{"id": "Label_existing", "name": "Existing"}]}

    def fake_post(token, path, body):
        calls.append(("POST", path))
        return {"id": "Label_new", "name": body["name"]}

    monkeypatch.setattr(importer.client, "_get", fake_get)
    monkeypatch.setattr(importer.client, "_post", fake_post)

    cache: dict[str, str] = {}
    assert importer.ensure_label("tok", "Existing", cache=cache) == "Label_existing"
    assert importer.ensure_label("tok", "Existing", cache=cache) == "Label_existing"
    assert importer.ensure_label("tok", "Whalemail/Reconciled", cache=cache) == "Label_new"
    assert calls == [("GET", "/labels"), ("GET", "/labels"), ("POST", "/labels")]


def test_import_message_passes_expected_query_params(monkeypatch):
    captured: dict = {}

    def fake_urlopen_json(req, *, timeout=30, retries=3, **kw):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["auth"] = req.get_header("Authorization")
        captured["ctype"] = req.get_header("Content-type")
        captured["data"] = req.data
        return {"id": "gmail123", "labelIds": ["INBOX", "UNREAD", "Label_1"]}

    monkeypatch.setattr(importer.net, "urlopen_json", fake_urlopen_json)

    res = importer.import_message(
        "secret-token",
        b"From: no-reply@duolingo.com\r\nSubject: Test\r\n\r\nBody",
        label_ids=["INBOX", "UNREAD", "Label_1"],
        internal_date_source="dateHeader",
    )
    assert res["id"] == "gmail123"
    parsed = urllib.parse.urlparse(captured["url"])
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs["uploadType"] == ["multipart"]
    assert qs["neverMarkSpam"] == ["true"]
    assert qs["processForCalendar"] == ["true"]
    assert qs["internalDateSource"] == ["dateHeader"]
    assert captured["method"] == "POST"
    assert captured["auth"] == "Bearer secret-token"
    assert captured["ctype"].startswith("multipart/related; boundary=")
    assert b'"INBOX"' in captured["data"]
    assert b"no-reply@duolingo.com" in captured["data"]
    assert json.loads(json.dumps(res))["labelIds"] == ["INBOX", "UNREAD", "Label_1"]
