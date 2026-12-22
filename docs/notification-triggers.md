# Notification triggers

Fifteen triggers. Each fires from a `post_save` signal, so doing the action through the UI,
the API or the Django shell all work the same way. `appointment_reminder` and the updates of
`wait_time_update` also need celery beat.

| Trigger | Template | Fires when |
|---|---|---|
| `patient_registered` | `patient_updates` | a Patient is created |
| `patient_discharged` | `patient_updates` | an Encounter moves to `discharged` |
| `appointment_confirmed` | `appointment_update` | a TokenBooking is created as `booked` |
| `appointment_cancelled` | `appointment_update` | a booking moves to `cancelled` |
| `appointment_rescheduled` | `appointment_update` | a booking moves to `rescheduled` |
| `appointment_no_show` | `appointment_update` | a booking moves to `noshow` |
| `appointment_checked_in` | `appointment_update` | a booking moves to `checked_in` |
| `appointment_in_consultation` | `appointment_update` | a booking moves to `in_consultation` |
| `appointment_fulfilled` | `appointment_update` | a booking moves to `fulfilled` |
| `appointment_reminder` | `event_reminder` | the sweep finds a `booked` slot starting within 24h |
| `wait_time_update` | `wait_time_update` | a queue Token is issued to a patient, its estimate moves, or its turn is near |
| `invoice_issued` | `invoice_status` | an Invoice moves to `issued` |
| `invoice_cancelled` | `invoice_status` | an `issued` or `balanced` Invoice moves to `cancelled` or `entered_in_error` |
| `payment_recorded` | `payment_status` | a PaymentReconciliation reaches `complete` |
| `document_ready_update` | `document_ready_update` | a ServiceRequest completes with a final DiagnosticReport |

## Before you start

Credentials, template seeding and the celery/beat requirement are covered in
[](installation.md) — a trigger that fires with any of them missing produces an event that
never leaves the queue.

The one precondition specific to triggers: **the patient needs a phone number**, and while
the Meta number is unverified that phone number must be on the app's allowed recipient list.
A patient with no phone number is skipped without creating a failed recipient.

## Notes per trigger

**Transitions, not saves.** Discharge, cancel, reschedule, no-show, check-in,
in-consultation, fulfil, invoice and payment all fire on the move into that state. Creating a
record already in it does not fire (except an invoice created as `issued`, which does, and a
booking created as `booked`, which fires `appointment_confirmed`), and re-saving one that is
already there does not re-fire.

**The seven appointment triggers share one template.** `appointment_update`'s body reads
"... has been {{status}}.", and each trigger supplies only that word through its
`default_variable_values` — so adding a status needs no new template approval from Meta. CARE
also has an `arrived` status, distinct from `checked_in`; nothing is wired to it.

**`appointment_reminder`** is time-driven. It sweeps every 15 minutes; to run
it now:

```bash
docker compose exec -T backend python manage.py shell -c "
from care_im_wrapper.tasks import send_appointment_reminders
send_appointment_reminders()"
```

A booking is reminded once — the sweep skips anything that already has a reminder event, so
it is safe to re-run.

**`wait_time_update`** sends CARE's live estimate for a queue of today, the same one that
waiting room displays show. For a queue of another day, and on CARE versions without live
estimates (`care.emr.utils.queue_wait_time`), it counts down to the booking's slot when the
token has one, and falls back to queue position for a walk-in. A token with no patient is
skipped.

After the message at issue, a token that is still waiting gets further ones, with the same
template and variables:

- a corrected estimate, when the expected clock time moved by at least 15 minutes since the
  last message. Remaining minutes that go down as time passes are not a change.
- one message when the patient is near the front: among the next 2 tokens, and not held back
  by a later booked slot. A token that is near the front at issue gets no second message.

A queue is rechecked shortly after one of its tokens is changed, and every 5 minutes, because
a slow consultation changes waits without any save. Messages are only sent from the first slot
of the day until an hour after the last one, or within an hour of a patient being called or
served, so not at midnight or in the evening after closing. A token that got no message at
issue gets no updates. A patient who is due but not called yet is not told so again. The last
of the updates is kept for the near-front message. Deactivating the trigger stops all of these
messages.

| Setting | Default | |
|---|---|---|
| `WAIT_TIME_UPDATE_THRESHOLD_MINUTES` | 15 | move of the expected time that sends a corrected estimate |
| `WAIT_TIME_NEAR_FRONT_POSITION` | 2 | place in the waiting list that counts as near the front; 0 turns this message off |
| `WAIT_TIME_UPDATE_MIN_GAP_MINUTES` | 10 | shortest time between two messages for a token |
| `WAIT_TIME_MAX_UPDATES` | 3 | messages for a token after the one at issue; 0 turns updates off |
| `WAIT_TIME_UPDATE_DELAY_SECONDS` | 10 | delay after a token change, so a burst of changes is one recalculation |
| `WAIT_TIME_UPDATE_SCAN_INTERVAL_SECONDS` | 300 | interval of the periodic recheck |

Each event keeps `expected_at` and `near_front` in its `variable_values` next to the template
variables. Later updates are compared with them.

**`invoice_cancelled`** fires from `issued` or `balanced` only. Cancelling a draft stays
silent, even though CARE's cancel endpoint and the billing UI both accept one — the patient
never saw it. Both `cancelled` and `entered_in_error` send the same message, reading
"cancelled"; the distinction between them does not reach the patient.

**`payment_recorded`** needs a `target_invoice`. A payment against the account only is
skipped, since the template quotes an invoice number.

**`patient_registered`** fires on every Patient row, with no bulk guard — reloading fixtures
will send one per patient. Disable it first if you do:

```bash
docker compose exec -T backend python manage.py shell -c "
from care_im_wrapper.models.notification import NotificationTrigger
NotificationTrigger.objects.filter(slug='patient_registered').update(is_active=False)"
```

## Checking what happened

```bash
docker compose exec -T backend python manage.py shell -c "
from care_im_wrapper.models.notification import NotificationEvent, NotificationRecipient, NotificationStatus
for e in NotificationEvent.objects.select_related('trigger').order_by('-created_date')[:10]:
    r = NotificationRecipient.objects.filter(event=e).first()
    print(e.created_date, e.trigger.slug, getattr(r, 'latest_status', None))
    s = NotificationStatus.objects.filter(recipient=r, state='failed').first() if r else None
    if s:
        print('   ', str((s.payload or {}).get('error'))[:160])"
```

`latest_status` runs `sent` → `delivered` → `read`, or `failed`. If nothing appears at all,
the trigger or its template is inactive and the event was never created.
