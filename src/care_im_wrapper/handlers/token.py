"""Estimated-waiting-time notification, sent when a queue token is issued and when its estimate changes."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from care.emr.models.scheduling.booking import TokenSlot  # pyright: ignore[reportMissingImports]
from care.emr.models.scheduling.token import Token, TokenQueue  # pyright: ignore[reportMissingImports]
from care.emr.resources.scheduling.token.spec import TokenStatusOptions  # pyright: ignore[reportMissingImports]
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max, Min, Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from care_im_wrapper.handlers.dispatch import NotificationRecipientSpec, fire_notification_event
from care_im_wrapper.models.notification import _FACILITY_RESOLVERS, NotificationEvent, NotificationTrigger
from care_im_wrapper.reports.context_builders import NOTIFICATION_CONTEXT_REGISTRY, TokenContext
from care_im_wrapper.settings import plugin_settings

try:
    from care.emr.utils.queue_wait_time import estimate_queue_wait  # pyright: ignore[reportMissingImports]
except ImportError:
    # CARE versions without a live estimate keep the estimate made at issue, and send no updates.
    estimate_queue_wait = None

logger = logging.getLogger(__name__)

# Set on the wait_time_update trigger's context_slug.
TOKEN_CONTEXT_SLUG = "token"

_PENDING_TOKEN_STATUSES = (
    TokenStatusOptions.CREATED.value,
    TokenStatusOptions.IN_PROGRESS.value,
    TokenStatusOptions.UNFULFILLED.value,
)

# A queue still runs this long after its last slot, or after a patient was called or served.
_QUEUE_IDLE_LIMIT = timedelta(hours=1)

# Outlasts any normal wait for a worker; a lost task then blocks its queue only this long.
_UPDATE_KEY_TIMEOUT_SECONDS = 5 * 60


def _resolve_token_facility(token: Token) -> Any | None:
    return token.facility


_FACILITY_RESOLVERS[Token] = _resolve_token_facility
NOTIFICATION_CONTEXT_REGISTRY.register(TOKEN_CONTEXT_SLUG, TokenContext)


def count_tokens_ahead(token: Token) -> int:
    """Tokens in the same queue, still pending, with a lower number than this one."""
    return Token.objects.filter(
        queue_id=token.queue_id,
        status__in=_PENDING_TOKEN_STATUSES,
        number__lt=token.number,
    ).count()


def _plural(value: int, unit: str) -> str:
    return f"{value} {unit}{'s' if value != 1 else ''}"


def humanize_wait(minutes: int) -> str:
    """Largest two units only -- "3 days 4 hours", never "3 days 4 hours 18 minutes"."""
    if minutes <= 0:
        return "under a minute"
    if minutes < 60:
        return _plural(minutes, "minute")

    hours, remaining_minutes = divmod(minutes, 60)
    if hours < 24:
        if remaining_minutes == 0:
            return _plural(hours, "hour")
        return f"{_plural(hours, 'hour')} {_plural(remaining_minutes, 'minute')}"

    days, remaining_hours = divmod(hours, 24)
    if remaining_hours == 0:
        return _plural(days, "day")
    return f"{_plural(days, 'day')} {_plural(remaining_hours, 'hour')}"


def scheduled_start(token: Token) -> datetime | None:
    """When the token's booking is due to start, or None for a walk-in token."""
    booking = token.booking
    slot = getattr(booking, "token_slot", None) if booking else None
    return getattr(slot, "start_datetime", None)


def estimate_wait(token: Token) -> str:
    start = scheduled_start(token)
    if start is not None:
        remaining = (start - timezone.now()).total_seconds()
        if remaining > 0:
            return humanize_wait(int((remaining + 30) // 60))

    minutes_per_token = int(plugin_settings.WAIT_TIME_MINUTES_PER_TOKEN)
    return humanize_wait(count_tokens_ahead(token) * minutes_per_token)


def is_near_front(queue_wait: Any, token_wait: Any) -> bool:
    """Whether the patient is among the next few, and not held back by a later booked slot."""
    position = int(plugin_settings.WAIT_TIME_NEAR_FRONT_POSITION)
    return token_wait.position <= position and token_wait.estimated_wait_minutes <= round(
        position * queue_wait.service_minutes
    )


def describe_live_wait(queue_wait: Any, token_wait: Any) -> dict[str, Any]:
    """The waiting time for the message, and what later updates are compared with."""
    return {
        "waiting_time": humanize_wait(token_wait.estimated_wait_minutes),
        "expected_at": token_wait.expected_at.isoformat(),
        "near_front": is_near_front(queue_wait, token_wait),
    }


def describe_service(token: Token) -> str:
    """What the token is for, read off the queue's schedulable resource."""
    resource = getattr(token.queue, "resource", None)
    if resource is None:
        return token.queue.name

    resource_type = getattr(resource, "resource_type", None)
    if resource_type == "location":
        location = getattr(resource, "location", None)
        name = getattr(location, "name", None) if location else None
        return name or token.queue.name
    if resource_type == "healthcare_service":
        healthcare_service = getattr(resource, "healthcare_service", None)
        name = getattr(healthcare_service, "name", None) if healthcare_service else None
        return name or token.queue.name

    user = getattr(resource, "user", None)
    full_name = getattr(user, "full_name", None) if user else None
    return full_name or token.queue.name


def fire_wait_time_message(token: Token, title: str, wait_values: dict[str, Any]) -> None:
    event = f"token #{token.number}"
    fire_notification_event(
        trigger_slug=plugin_settings.WAIT_TIME_TRIGGER_SLUG,
        title=f"{title} — {event}",
        related_object=token,
        recipient=NotificationRecipientSpec(content_object=token.patient, phone_number=token.patient.phone_number),
        variable_values={"event": event, "service_name": describe_service(token), **wait_values},
    )


def are_wait_time_updates_enabled() -> bool:
    # Not get_active_trigger(): it warns, and this runs on every scan.
    return (
        estimate_queue_wait is not None
        and NotificationTrigger.objects.filter(slug=plugin_settings.WAIT_TIME_TRIGGER_SLUG, is_active=True).exists()
    )


def get_wait_time_update_key(queue_id: int) -> str:
    return f"wait_time_update_queued:{queue_id}"


def queue_wait_time_update(queue_id: int) -> None:
    """Queues one recalculation of the queue, unless one is already queued."""
    from care_im_wrapper.tasks import send_queue_wait_time_updates

    delay = int(plugin_settings.WAIT_TIME_UPDATE_DELAY_SECONDS)
    if cache.add(get_wait_time_update_key(queue_id), True, timeout=delay + _UPDATE_KEY_TIMEOUT_SECONDS):
        send_queue_wait_time_updates.apply_async(  # pyright: ignore[reportFunctionMemberAccess]
            args=[queue_id], countdown=delay
        )


def is_queue_running(queue: TokenQueue) -> bool:
    """Whether it is in the slot hours of today, or a token was called or served recently.
    Otherwise the estimate is only a guess, and could reach patients at midnight or after closing."""
    now = timezone.localtime()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hours = TokenSlot.objects.filter(
        resource_id=queue.resource_id,
        start_datetime__gte=day_start,
        start_datetime__lt=day_start + timedelta(days=1),
    ).aggregate(start=Min("start_datetime"), end=Max("end_datetime"))
    if hours["start"] and hours["start"] <= now <= hours["end"] + _QUEUE_IDLE_LIMIT:
        return True
    return (
        Token.objects.filter(queue=queue, modified_date__gte=now - _QUEUE_IDLE_LIMIT)
        .filter(
            Q(sub_queue__isnull=False)
            | Q(
                status__in=[
                    TokenStatusOptions.IN_PROGRESS.value,
                    TokenStatusOptions.UNFULFILLED.value,
                    TokenStatusOptions.FULFILLED.value,
                ]
            )
        )
        .exclude(status__in=[TokenStatusOptions.CANCELLED.value, TokenStatusOptions.ENTERED_IN_ERROR.value])
        .exists()
    )


def is_wait_time_update_due(
    token: Token, queue_wait: Any, token_wait: Any, sent_events: list[NotificationEvent]
) -> bool:
    """Compares the estimate with the messages already sent for the token, oldest first."""
    last_event = sent_events[-1]
    if timezone.now() - last_event.created_date < timedelta(
        minutes=int(plugin_settings.WAIT_TIME_UPDATE_MIN_GAP_MINUTES)
    ):
        return False

    updates_left = int(plugin_settings.WAIT_TIME_MAX_UPDATES) - (len(sent_events) - 1)
    if int(plugin_settings.WAIT_TIME_NEAR_FRONT_POSITION) > 0 and not any(
        (event.variable_values or {}).get("near_front") for event in sent_events
    ):
        if is_near_front(queue_wait, token_wait):
            return updates_left > 0
        # The last update is kept for when the patient is near the front.
        updates_left -= 1
    if updates_left <= 0:
        return False

    last_expected_at = (last_event.variable_values or {}).get("expected_at")
    # A message sent before the day of the queue counted down to the booked slot.
    last_expected_at = parse_datetime(last_expected_at) if last_expected_at else scheduled_start(token)
    if last_expected_at is None:
        return False

    moved_by = token_wait.expected_at - last_expected_at
    if moved_by > timedelta(0) and token_wait.estimated_wait_minutes == 0:
        # Overdue but next in turn: another "under a minute" would tell the patient nothing.
        return False
    return abs(moved_by) >= timedelta(minutes=int(plugin_settings.WAIT_TIME_UPDATE_THRESHOLD_MINUTES))


def send_due_wait_time_updates(queue: TokenQueue) -> None:
    """Messages the waiting patients whose estimate moved. The caller must hold a lock on the queue."""
    queue_wait = estimate_queue_wait(queue) if estimate_queue_wait and is_queue_running(queue) else None
    if queue_wait is None or not queue_wait.tokens:
        return

    events_by_token = defaultdict(list)
    for event in NotificationEvent.objects.filter(
        trigger__slug=plugin_settings.WAIT_TIME_TRIGGER_SLUG,
        related_object_content_type=ContentType.objects.get_for_model(Token),
        related_object_id__in=queue_wait.tokens,
    ).order_by("created_date"):
        events_by_token[event.related_object_id].append(event)

    tokens = Token.objects.filter(pk__in=events_by_token, patient__isnull=False).select_related(
        "patient",
        "booking__token_slot",
        "queue__resource__user",
        "queue__resource__location",
        "queue__resource__healthcare_service",
    )
    for token in tokens:
        token_wait = queue_wait.tokens[token.pk]
        if is_wait_time_update_due(token, queue_wait, token_wait, events_by_token[token.pk]):
            fire_wait_time_message(token, "Waiting time update", describe_live_wait(queue_wait, token_wait))


@receiver(post_save, sender=Token)
def on_token_post_save(sender: type[Token], instance: Token, created: bool, **kwargs: Any) -> None:
    """Sends the estimate when the token is issued, and rechecks its queue when it changes later."""
    if not created:
        if estimate_queue_wait is not None:
            transaction.on_commit(lambda: queue_wait_time_update(instance.queue_id))
        return

    if instance.patient is None:
        # Tokens can be issued without a patient (walk-in placeholders); nobody to notify.
        return

    queue_wait = estimate_queue_wait(instance.queue) if estimate_queue_wait else None
    token_wait = queue_wait.tokens.get(instance.pk) if queue_wait else None
    fire_wait_time_message(
        instance,
        "Waiting time",
        describe_live_wait(queue_wait, token_wait) if token_wait else {"waiting_time": estimate_wait(instance)},
    )
