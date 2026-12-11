# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""``stack_email_notification``: which logs become emails.

* each per-issue email gets only that issue's log ids (concurrent send tasks
  used to update the same rows and deadlock);
* logs of deleted issues (soft or hard) are marked processed and never sent;
* ``EMAIL_NOTIFICATION_DELAY_MINUTES`` holds back logs younger than N minutes.
"""

from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from plane.bgtasks.email_notification_task import stack_email_notification
from plane.db.models import EmailNotificationLog, Issue, Project, State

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
def make_log(create_user):
    def make(issue_id, minutes_ago=0):
        log = EmailNotificationLog.objects.create(
            receiver=create_user,
            triggered_by=create_user,
            entity_identifier=issue_id,
            entity_name="issue",
            entity="issue",
            data={},
        )
        if minutes_ago:
            EmailNotificationLog.objects.filter(pk=log.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
        return log.id

    return make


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
