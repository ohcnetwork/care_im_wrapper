from datetime import timedelta
from unittest import skipIf
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time

from care_im_wrapper.handlers import token as token_handler
from care_im_wrapper.models.notification import (
    NotificationCategory,
    NotificationEvent,
    NotificationTemplate,
    NotificationTrigger,
    TemplateApprovalStatus,
)
from care_im_wrapper.tasks import send_queue_wait_time_updates, send_wait_time_updates
from tests.test_handlers_token import TokenQueueTestBase

# 10:00 in Asia/Kolkata
MORNING = "2026-03-02T04:30:00Z"


class WaitTimeUpdateTestBase(TokenQueueTestBase):
    def setUp(self):
        freezer = freeze_time(MORNING)
        self.clock = freezer.start()
        self.addCleanup(freezer.stop)
        send = patch("care_im_wrapper.tasks.dispatch_notification_recipient.delay")
        self.mock_send = send.start()
        self.addCleanup(send.stop)
        super().setUp()
        NotificationTemplate.objects.create(
            name="Waiting time",
            slug="wait_time_update",
            provider="whatsapp",
            category=NotificationCategory.UTILITY,
            approval_status=TemplateApprovalStatus.ACTIVE,
        )

    def issue_tokens(self, count, **kwargs):
        tokens = []
        for number in range(1, count + 1):
            self.clock.tick(timedelta(milliseconds=1))
            tokens.append(self._create_token(number, **kwargs))
        return tokens

    def move(self, token, status):
        token.status = status
        token.save()

    def pass_minutes(self, minutes):
        self.clock.tick(timedelta(minutes=minutes))

    def get_events(self, token):
        return NotificationEvent.objects.filter(
            trigger__slug="wait_time_update",
            related_object_content_type=ContentType.objects.get_for_model(type(token)),
            related_object_id=token.pk,
        ).order_by("created_date")

    def get_messages(self, token):
        return [event.variable_values["waiting_time"] for event in self.get_events(token)]

    def scan(self):
        with self.captureOnCommitCallbacks(execute=True):
            send_wait_time_updates()


@skipIf(token_handler.estimate_queue_wait is None, "This CARE version has no live estimate")
@override_settings(QUEUE_DEFAULT_SERVICE_MINUTES=10)
class WaitTimeUpdateTests(WaitTimeUpdateTestBase):
    def test_token_is_issued_with_the_live_estimate(self):
        tokens = self.issue_tokens(4)

        self.assertEqual(self.get_messages(tokens[3]), ["30 minutes"])
        values = self.get_events(tokens[3]).get().variable_values
        self.assertEqual(parse_datetime(values["expected_at"]), timezone.now() + timedelta(minutes=30))
        self.assertFalse(values["near_front"])
        self.assertEqual(
            [self.get_events(token).get().variable_values["near_front"] for token in tokens],
            [True, True, False, False],
        )

    def test_token_of_another_day_keeps_the_estimate_made_at_issue(self):
        self.queue.date = timezone.localdate() + timedelta(days=1)
        self.queue.save()
        booking = self._create_booking(starts_in=timedelta(days=1, hours=1))
        token = self._create_token(1, booking=booking)

        self.assertEqual(self.get_messages(token), ["1 day 1 hour"])
        self.assertNotIn("expected_at", self.get_events(token).get().variable_values)

    def test_passing_time_alone_sends_nothing(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(10)
        self.move(tokens[0], "FULFILLED")
        self.move(tokens[1], "IN_PROGRESS")

        self.scan()

        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes"])

    def test_slow_consultation_sends_a_later_time(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(24)
        self.scan()
        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes"])

        self.pass_minutes(1)
        self.scan()

        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes", "40 minutes"])
        self.assertEqual(self.get_events(tokens[5]).last().title, "Waiting time update — token #6")

    def test_cancelled_tokens_send_an_earlier_time(self):
        tokens = self.issue_tokens(8)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(10)
        for token in tokens[1:4]:
            self.move(token, "CANCELLED")

        self.scan()

        self.assertEqual(self.get_messages(tokens[7]), ["1 hour 10 minutes", "30 minutes"])

    def test_nothing_is_sent_after_closing(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(10)
        self.move(tokens[0], "FULFILLED")
        self.pass_minutes(61)
        for token in tokens[1:4]:
            self.move(token, "CANCELLED")

        self.scan()

        self.assertEqual(self.get_messages(tokens[4]), ["40 minutes"])
        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes"])

    @override_settings(
        PLUGIN_CONFIGS={"care_im_wrapper": {"WAIT_TIME_NEAR_FRONT_POSITION": 0, "WAIT_TIME_MAX_UPDATES": 1}}
    )
    def test_no_update_is_kept_when_near_front_messages_are_off(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(25)

        self.scan()

        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes", "40 minutes"])

    def test_near_front_is_sent_once(self):
        tokens = self.issue_tokens(4)
        self.pass_minutes(10)
        self.move(tokens[0], "FULFILLED")
        self.move(tokens[1], "IN_PROGRESS")

        self.scan()
        self.pass_minutes(12)
        self.scan()

        self.assertEqual(self.get_messages(tokens[2]), ["20 minutes", "10 minutes"])
        self.assertEqual(self.get_messages(tokens[3]), ["30 minutes", "20 minutes"])

    def test_booked_patient_is_not_near_the_front_long_before_the_slot(self):
        self._create_booking(starts_in=-timedelta(minutes=1))
        booking = self._create_booking(starts_in=timedelta(hours=3))
        token = self._create_token(1, booking=booking)
        self.pass_minutes(30)
        self.scan()
        self.assertEqual(self.get_messages(token), ["3 hours"])

        self.pass_minutes(135)
        self.scan()

        self.assertEqual(self.get_messages(token), ["3 hours", "15 minutes"])

    def test_overdue_patient_is_not_told_the_same_again(self):
        tokens = self.issue_tokens(2)
        self.move(tokens[0], "IN_PROGRESS")
        for _ in range(4):
            self.pass_minutes(30)
            self.scan()

        self.assertEqual(self.get_messages(tokens[1]), ["10 minutes"])

    def test_minimum_gap_between_messages(self):
        tokens = self.issue_tokens(8)
        self.move(tokens[0], "IN_PROGRESS")
        for token in tokens[1:4]:
            self.move(token, "CANCELLED")
        self.pass_minutes(9)
        self.scan()
        self.assertEqual(len(self.get_messages(tokens[7])), 1)

        self.pass_minutes(1)
        self.scan()

        self.assertEqual(len(self.get_messages(tokens[7])), 2)

    def test_last_update_is_kept_for_the_front(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        for _ in range(5):
            self.pass_minutes(30)
            self.scan()
        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes", "40 minutes", "40 minutes"])

        for token in tokens[:4]:
            self.move(token, "FULFILLED")
        self.scan()
        self.pass_minutes(60)
        self.scan()

        self.assertEqual(self.get_messages(tokens[5]), ["50 minutes", "40 minutes", "40 minutes", "10 minutes"])

    @override_settings(PLUGIN_CONFIGS={"care_im_wrapper": {"WAIT_TIME_MAX_UPDATES": 0}})
    def test_updates_can_be_turned_off(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(60)

        self.scan()

        self.assertEqual(NotificationEvent.objects.count(), 6)

    def test_nothing_is_sent_before_the_queue_opens(self):
        self._create_booking(starts_in=timedelta(hours=4))
        tokens = self.issue_tokens(3)
        NotificationEvent.objects.all().update(
            variable_values={"waiting_time": "10 minutes", "expected_at": timezone.now().isoformat()}
        )
        self.pass_minutes(30)
        self.scan()
        self.assertEqual(NotificationEvent.objects.count(), 3)

        self.pass_minutes(4 * 60)
        self.scan()

        self.assertEqual(self.get_messages(tokens[2]), ["10 minutes", "20 minutes"])

    def test_only_waiting_tokens_that_got_a_message_are_updated(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.move(tokens[4], "UNFULFILLED")
        self.get_events(tokens[5]).delete()
        self.pass_minutes(40)

        self.scan()

        self.assertEqual([len(self.get_messages(token)) for token in tokens], [1, 1, 2, 2, 1, 0])

    def test_inactive_trigger_sends_and_logs_nothing(self):
        tokens = self.issue_tokens(6)
        NotificationTrigger.objects.filter(slug="wait_time_update").update(is_active=False)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(60)

        with self.assertNoLogs("care_im_wrapper", "INFO"):
            self.scan()
            send_queue_wait_time_updates(self.queue.pk)

        self.assertEqual(NotificationEvent.objects.count(), 6)

    def test_token_change_rechecks_the_queue(self):
        tokens = self.issue_tokens(8)
        self.pass_minutes(30)

        with self.captureOnCommitCallbacks(execute=True):
            self.move(tokens[0], "IN_PROGRESS")

        self.assertEqual(self.get_messages(tokens[7]), ["1 hour 10 minutes", "1 hour 10 minutes"])

    def test_burst_of_changes_is_one_recalculation(self):
        tokens = self.issue_tokens(4)

        with patch("care_im_wrapper.tasks.send_queue_wait_time_updates.apply_async") as mock_queue:
            with self.captureOnCommitCallbacks(execute=True):
                for token in tokens:
                    self.move(token, "CANCELLED")
            mock_queue.assert_called_once_with(args=[self.queue.pk], countdown=10)

            send_queue_wait_time_updates(self.queue.pk)
            with self.captureOnCommitCallbacks(execute=True):
                self.move(tokens[0], "CREATED")

        self.assertEqual(mock_queue.call_count, 2)

    def test_second_run_does_not_repeat_the_update(self):
        tokens = self.issue_tokens(6)
        self.move(tokens[0], "IN_PROGRESS")
        self.pass_minutes(40)

        with self.captureOnCommitCallbacks(execute=True):
            send_queue_wait_time_updates(self.queue.pk)
            send_queue_wait_time_updates(self.queue.pk)

        self.assertEqual(len(self.get_messages(tokens[5])), 2)


class WithoutLiveEstimateTests(WaitTimeUpdateTestBase):
    @override_settings(PLUGIN_CONFIGS={"care_im_wrapper": {"WAIT_TIME_MINUTES_PER_TOKEN": 7}})
    def test_only_the_estimate_made_at_issue_is_sent(self):
        with (
            patch.object(token_handler, "estimate_queue_wait", None),
            patch("care_im_wrapper.tasks.send_queue_wait_time_updates.apply_async") as mock_queue,
        ):
            tokens = self.issue_tokens(4)
            with self.captureOnCommitCallbacks(execute=True):
                self.move(tokens[0], "IN_PROGRESS")
            self.pass_minutes(60)
            self.scan()

            mock_queue.assert_not_called()
            self.assertEqual(self.get_messages(tokens[3]), ["21 minutes"])
            self.assertEqual(NotificationEvent.objects.count(), 4)
