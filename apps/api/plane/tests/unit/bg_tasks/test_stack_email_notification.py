# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""``stack_email_notification``: which logs become emails.

* each per-issue email gets only that issue's log ids (concurrent send tasks
  used to update the same rows and deadlock);
* logs of deleted issues (soft or hard) are marked processed and never sent;
* ``EMAIL_NOTIFICATION_DELAY_MINUTES`` holds back logs younger than N minutes;
* ``send_email_notification`` still sends once the request origin cached in
  redis (10 minutes) has expired, using the configured app URL instead.
"""

import logging
from datetime import timedelta
from unittest import mock
from uuid import uuid4

import pytest
from django.core import mail
from django.utils import timezone
from freezegun import freeze_time

from plane.bgtasks.email_notification_task import (
    EMAIL_NOTIFICATION_MAX_DELAY_MINUTES,
    get_email_notification_delay,
    send_email_notification,
    stack_email_notification,
)
from plane.db.models import EmailNotificationLog, Issue, Project, State, User

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

DELAY = "plane.bgtasks.email_notification_task.send_email_notification.delay"


@pytest.fixture
def make_issue(workspace, create_user):
    project = Project.objects.create(name="Mail", identifier="MAIL", workspace=workspace, created_by=create_user)
    state = State.objects.create(name="Todo", project=project, workspace=workspace, group="backlog", default=True)

    def make():
        return Issue.objects.create(name="I", project=project, workspace=workspace, state=state)

    return make


@pytest.fixture
def actor(db):
    return User.objects.create(email="actor@plane.so", username="actor", first_name="Ann", last_name="Actor")


@pytest.fixture
def make_log(create_user, actor):
    def make(issue_id, minutes_ago=0, receiver=None, data=None):
        log = EmailNotificationLog.objects.create(
            receiver=receiver or create_user,
            triggered_by=actor,
            entity_identifier=issue_id,
            entity_name="issue",
            entity="issue",
            data=data if data is not None else {},
        )
        if minutes_ago:
            EmailNotificationLog.objects.filter(pk=log.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
        return log.id

    return make


def _state_change():
    return {
        "issue_activity": {
            "field": "state",
            "old_value": "Todo",
            "new_value": "Done",
            "activity_time": "2026-12-11T12:00:00Z",
        }
    }


@pytest.fixture
def expired_origin():
    """Redis as it is 10+ minutes after the change: the cached request origin is gone."""
    client = mock.MagicMock()
    client.get.return_value = None
    client.set.return_value = True
    with mock.patch("plane.bgtasks.email_notification_task.redis_instance", return_value=client):
        yield client


def _run():
    with mock.patch(DELAY) as delay:
        stack_email_notification()
    return {str(c.kwargs["issue_id"]): sorted(c.kwargs["email_notification_ids"]) for c in delay.call_args_list}


def _processed(log_id):
    return EmailNotificationLog.objects.get(pk=log_id).processed_at is not None


def test_each_email_gets_only_its_issue_log_ids(make_issue, make_log):
    issue_a, issue_b = make_issue(), make_issue()
    logs = {str(issue.id): sorted(make_log(issue.id) for _ in range(2)) for issue in (issue_a, issue_b)}

    assert _run() == logs
    assert not EmailNotificationLog.objects.filter(processed_at__isnull=True).exists()


def test_logs_of_soft_deleted_issue_are_processed_not_sent(make_issue, make_log):
    live, deleted = make_issue(), make_issue()
    live_log, deleted_log = make_log(live.id), make_log(deleted.id)
    Issue.objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())

    assert _run() == {str(live.id): [live_log]}
    assert _processed(deleted_log)
    assert EmailNotificationLog.objects.get(pk=deleted_log).sent_at is None


def test_logs_of_hard_deleted_issue_are_processed_not_sent(make_issue, make_log):
    gone = make_issue()
    log = make_log(gone.id)
    Issue.all_objects.filter(pk=gone.pk).delete()

    assert _run() == {}
    assert _processed(log)


def test_default_delay_sends_new_logs_right_away(make_issue, make_log, monkeypatch):
    monkeypatch.delenv("EMAIL_NOTIFICATION_DELAY_MINUTES", raising=False)
    issue = make_issue()
    log = make_log(issue.id)

    assert _run() == {str(issue.id): [log]}


def test_delay_holds_back_logs_younger_than_delay(make_issue, make_log, monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", "10")
    issue = make_issue()
    old_log = make_log(issue.id, minutes_ago=11)
    new_log = make_log(issue.id, minutes_ago=9)

    assert _run() == {str(issue.id): [old_log]}
    assert not _processed(new_log)

    # The held-back log goes out on a later run once it is old enough.
    EmailNotificationLog.objects.filter(pk=new_log).update(created_at=timezone.now() - timedelta(minutes=10))
    assert _run() == {str(issue.id): [new_log]}


def test_delay_skips_issue_deleted_while_waiting(make_issue, make_log, monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", "10")
    issue = make_issue()
    log = make_log(issue.id, minutes_ago=2)
    assert _run() == {}

    Issue.objects.filter(pk=issue.pk).update(deleted_at=timezone.now())
    EmailNotificationLog.objects.filter(pk=log).update(created_at=timezone.now() - timedelta(minutes=12))
    assert _run() == {}
    assert _processed(log)


@pytest.mark.parametrize("value", ["abc", "-5", ""])
def test_invalid_delay_means_no_delay(make_issue, make_log, monkeypatch, value):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", value)
    issue = make_issue()
    log = make_log(issue.id)

    assert _run() == {str(issue.id): [log]}


def test_delay_boundary_exactly_n_minutes_is_sent(make_issue, make_log, monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", "10")
    issue = make_issue()
    with freeze_time("2026-12-11 12:00:00"):
        at_boundary = make_log(issue.id)
    with freeze_time("2026-12-11 12:00:01"):
        one_second_short = make_log(issue.id)
    with freeze_time("2026-12-11 12:10:00"):
        assert _run() == {str(issue.id): [at_boundary]}
    assert not _processed(one_second_short)


def test_every_receiver_gets_their_own_email(make_issue, make_log, actor, create_user):
    other = User.objects.create(email="other@plane.so", username="other", first_name="Olga", last_name="Other")
    issue = make_issue()
    mine, theirs = make_log(issue.id), make_log(issue.id, receiver=other)

    with mock.patch(DELAY) as delay:
        stack_email_notification()
    sent = sorted((str(c.kwargs["receiver_id"]), c.kwargs["email_notification_ids"]) for c in delay.call_args_list)
    assert sent == sorted([(str(create_user.id), [mine]), (str(other.id), [theirs])])


@pytest.mark.parametrize(
    "value, expected",
    [("", 0), ("0", 0), ("10", 10), (" 15 ", 15), ("99999999999999", EMAIL_NOTIFICATION_MAX_DELAY_MINUTES)],
)
def test_delay_values(monkeypatch, value, expected):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", value)
    assert get_email_notification_delay() == expected


@pytest.mark.parametrize("value", ["abc", "10m", "10.5", "-5"])
def test_bad_delay_is_logged_not_silent(monkeypatch, caplog, value):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", value)
    with caplog.at_level(logging.ERROR, logger="plane.worker"):
        assert get_email_notification_delay() == 0
    assert "EMAIL_NOTIFICATION_DELAY_MINUTES" in caplog.text


def test_huge_delay_does_not_break_the_task(make_issue, make_log, monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", "99999999999999")
    issue = make_issue()
    log = make_log(issue.id)
    assert _run() == {}
    assert not _processed(log)


def _send(issue, log_id, receiver, actor):
    send_email_notification(
        issue_id=str(issue.id),
        notification_data={str(actor.id): [_state_change()]},
        receiver_id=str(receiver.id),
        email_notification_ids=[log_id],
    )


@pytest.mark.parametrize(
    "app_base_url, web_url, expected",
    [
        (None, "https://tracker.example", "https://tracker.example/"),
        ("https://app.example", "https://tracker.example", "https://app.example/"),
    ],
)
def test_email_is_sent_after_origin_key_expired(
    make_issue, make_log, create_user, actor, expired_origin, settings, app_base_url, web_url, expected
):
    settings.APP_BASE_URL, settings.WEB_URL = app_base_url, web_url
    issue = make_issue()
    log = make_log(issue.id, data=_state_change())

    _send(issue, log, create_user, actor)

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [create_user.email]
    issue_url = f"{expected}{issue.workspace.slug}/projects/{issue.project_id}/issues/{issue.id}"
    assert issue_url in mail.outbox[0].alternatives[0][0]
    assert EmailNotificationLog.objects.get(pk=log).sent_at is not None


def test_cached_origin_still_wins(make_issue, make_log, create_user, actor, expired_origin, settings):
    settings.APP_BASE_URL, settings.WEB_URL = None, "https://tracker.example"
    expired_origin.get.return_value = b"https://from-request.example"
    issue = make_issue()
    log = make_log(issue.id, data=_state_change())

    _send(issue, log, create_user, actor)

    assert "https://from-request.example/" in mail.outbox[0].alternatives[0][0]


def test_no_origin_and_no_app_url_is_logged(make_issue, make_log, create_user, actor, expired_origin, settings, caplog):
    settings.APP_BASE_URL, settings.WEB_URL = None, None
    issue = make_issue()
    log = make_log(issue.id, data=_state_change())

    with caplog.at_level(logging.ERROR, logger="plane.worker"):
        _send(issue, log, create_user, actor)

    assert mail.outbox == []
    assert "WEB_URL" in caplog.text


def test_delayed_email_is_delivered_end_to_end(
    make_issue, make_log, create_user, expired_origin, settings, monkeypatch
):
    """The whole path with our 20-minute setting: stack picks the old log, send delivers it."""
    monkeypatch.setenv("EMAIL_NOTIFICATION_DELAY_MINUTES", "20")
    settings.APP_BASE_URL, settings.WEB_URL = None, "https://tracker.example"
    issue = make_issue()
    log = make_log(issue.id, minutes_ago=24, data=_state_change())

    with mock.patch(DELAY, side_effect=lambda **kwargs: send_email_notification(**kwargs)):
        stack_email_notification()

    assert len(mail.outbox) == 1
    assert EmailNotificationLog.objects.get(pk=log).sent_at is not None


def test_only_issue_logs_are_checked_for_deletion(create_user, actor):
    """Logs about other entities are dispatched as before, the deleted-issue check is for issues only."""
    other_entity = EmailNotificationLog.objects.create(
        receiver=create_user, triggered_by=actor, entity_identifier=uuid4(), entity_name="page", entity="page", data={}
    ).id
    assert list(_run().values()) == [[other_entity]]
