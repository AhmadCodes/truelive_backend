"""Tests for the passthrough alert parser.

The passthrough doesn't depend on email body format — `event_type`,
`event_subtype`, and `parser_confidence` are constants. The only things we
extract are: `subject` (header), `detected_at` (Date header), `body_text`
(stored opaquely for downstream display only).

We run differently shaped sample emails through the function to confirm:
  (a) no exception ever escapes,
  (b) constants are stable across all samples,
  (c) headers extract sensibly.
"""

import email

import pytest

from app.services.alert_parsers import passthrough, EVENT_TYPE, EVENT_SUBTYPE, PARSER_ID


HEADERS = (
    "From: alerts@example.com\n"
    "Subject: Alarm on Channel 3 at Example Site\n"
    "Date: Mon, 05 Jan 2026 10:15:00 +0000\n"
    "MIME-Version: 1.0\n"
)
PLAIN = HEADERS + "Content-Type: text/plain; charset=utf-8\n\nPerson detected\nChannel 3\n"
HTML_ONLY = HEADERS + "Content-Type: text/html; charset=utf-8\n\n<p>Person <b>detected</b></p>\n"
WITH_IMAGE = HEADERS + (
    'Content-Type: multipart/mixed; boundary="b"\n\n'
    "--b\nContent-Type: text/plain\n\nVehicle detected\n"
    "--b\nContent-Type: image/jpeg\nContent-Transfer-Encoding: base64\n"
    'Content-Disposition: attachment; filename="alarm.jpg"\n\n/9j/2Q==\n--b--\n'
)
SAMPLES = {"plain": PLAIN, "html_only": HTML_ONLY, "with_image": WITH_IMAGE}


def test_passthrough_returns_constant_classification():
    msg = email.message_from_string(PLAIN)
    r = passthrough(msg)
    assert r.parser_id == PARSER_ID
    assert r.parser_confidence == "exact"
    assert r.event_type == EVENT_TYPE == "alert"
    assert r.event_subtype == EVENT_SUBTYPE == "ai_alert"


def test_passthrough_extracts_headers_not_body_fields():
    msg = email.message_from_string(PLAIN)
    r = passthrough(msg)
    # Subject comes from header
    assert r.subject and "Channel" in r.subject  # the sample's Subject mentions a channel
    # detected_at comes from the Date header (RFC 5322 parse) — should be tz-aware
    assert r.detected_at is not None
    assert r.detected_at.tzinfo is not None
    # extra is empty — we don't pull anything from the body
    assert r.extra == {}


def test_passthrough_body_stored_opaquely():
    """body_text is preserved as a blob for downstream display, but the parser
    must not derive any field from it."""
    msg = email.message_from_string(PLAIN)
    r = passthrough(msg)
    assert r.body_text.split() == ["Person", "detected", "Channel", "3"]


@pytest.mark.parametrize("name", SAMPLES)
def test_every_sample_roundtrips_with_stable_constants(name):
    """Radically different bodies still yield the same classification: the
    system does not depend on the sender's email template."""
    r = passthrough(email.message_from_string(SAMPLES[name]))
    assert r.parser_id == PARSER_ID
    assert r.event_type == EVENT_TYPE
    assert r.event_subtype == EVENT_SUBTYPE
    assert r.parser_confidence == "exact"
    assert "detected" in r.body_text and "<" not in r.body_text


def test_passthrough_handles_minimal_email():
    """A bare email with no body or attachments should still produce a valid
    result. (We never crash on weird inputs — the email arriving IS the alert.)"""
    msg = email.message_from_string("From: x@y.com\nSubject: ping\n\n")
    r = passthrough(msg)
    assert r.event_type == "alert"
    assert r.parser_confidence == "exact"
    assert r.subject == "ping"


def test_passthrough_handles_email_without_date_header():
    """No Date header → detected_at is None. Still valid."""
    msg = email.message_from_string("From: x@y.com\nSubject: no-date\n\nbody")
    r = passthrough(msg)
    assert r.detected_at is None
    assert r.event_type == "alert"
