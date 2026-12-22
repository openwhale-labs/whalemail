from adapters.mail_reports import is_google_dmarc_report


def message(sender="noreply-dmarc-support@google.com", recipient="dmarc@example.com"):
    return {"head_from": {"mail_address": sender}, "to": [{"mail_address": recipient}]}


def test_google_report_requires_configured_recipient():
    assert is_google_dmarc_report(message(), ["example.com"])
    assert not is_google_dmarc_report(message(), ["example.net"])
    assert not is_google_dmarc_report(message(), [])


def test_normal_google_mail_is_not_excluded():
    assert not is_google_dmarc_report(message(recipient="owner@example.com"), ["example.com"])


def test_matching_subject_cannot_exclude_another_sender():
    ordinary = message(sender="support@example.net")
    ordinary["subject"] = "Report domain: example.com Submitter: google.com Report-ID: 123"
    assert not is_google_dmarc_report(ordinary, ["example.com"])


def test_missing_fields_and_forwarded_copies_are_not_reports():
    assert not is_google_dmarc_report({}, ["example.com"])
    assert not is_google_dmarc_report(message(sender="developer@example.com"), ["example.com"])


def test_address_case_and_multiple_recipients():
    report = message(sender="NOREPLY-DMARC-SUPPORT@GOOGLE.COM", recipient="owner@example.com")
    report["to"].append({"mail_address": "DMARC@EXAMPLE.COM"})
    assert is_google_dmarc_report(report, [" example.com "])


def test_exact_report_address_in_domains_or_addresses():
    report = message(recipient="hi@noetherly.com")
    assert not is_google_dmarc_report(report, ["noetherly.com"])
    assert is_google_dmarc_report(report, ["noetherly.com", "hi@noetherly.com"])
    assert is_google_dmarc_report(report, ["noetherly.com"], ["HI@NOETHERLY.COM"])
    other = message(sender="no-reply@duolingo.com", recipient="hi@noetherly.com")
    assert not is_google_dmarc_report(other, ["hi@noetherly.com"])
