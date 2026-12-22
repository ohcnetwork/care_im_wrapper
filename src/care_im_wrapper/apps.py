from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _

PLUGIN_NAME = "care_im_wrapper"


class CareImWrapperConfig(AppConfig):
    name = PLUGIN_NAME
    verbose_name = _("Care IM Wrapper")

    def ready(self) -> None:
        # ready() must import handlers or @receiver decorators never register
        from config.celery_app import app  # pyright: ignore[reportMissingImports]

        import care_im_wrapper.handlers.billing  # noqa: F401
        import care_im_wrapper.handlers.booking  # noqa: F401
        import care_im_wrapper.handlers.diagnostic_report  # noqa: F401
        import care_im_wrapper.handlers.meta  # noqa: F401
        import care_im_wrapper.handlers.patient  # noqa: F401
        import care_im_wrapper.handlers.token  # noqa: F401
        from care_im_wrapper.security.authorization import register_notification_authorization
        from care_im_wrapper.security.permission_registration import register_notification_permissions
        from care_im_wrapper.settings import plugin_settings
        from care_im_wrapper.tasks import (
            dispatch_pending_notification_recipients,
            send_appointment_reminders,
            send_wait_time_updates,
            sync_notification_templates,
        )

        register_notification_permissions()
        register_notification_authorization()

        @app.on_after_finalize.connect(weak=False)
        def _register_periodic_tasks(sender, **kwargs):  # noqa: ANN001, ANN003, ANN202
            sender.add_periodic_task(
                plugin_settings.NOTIFICATION_DISPATCH_INTERVAL_SECONDS,
                dispatch_pending_notification_recipients.s(),  # pyright: ignore[reportFunctionMemberAccess]
                name="care_im_wrapper: dispatch pending notification recipients",
            )
            sender.add_periodic_task(
                plugin_settings.TEMPLATE_SYNC_INTERVAL_SECONDS,
                sync_notification_templates.s(),  # pyright: ignore[reportCallIssue]
                name="care_im_wrapper: sync notification templates",
            )
            sender.add_periodic_task(
                plugin_settings.APPOINTMENT_REMINDER_SCAN_INTERVAL_SECONDS,
                send_appointment_reminders.s(),  # pyright: ignore[reportFunctionMemberAccess]
                name="care_im_wrapper: send appointment reminders",
            )
            sender.add_periodic_task(
                plugin_settings.WAIT_TIME_UPDATE_SCAN_INTERVAL_SECONDS,
                send_wait_time_updates.s(),  # pyright: ignore[reportFunctionMemberAccess]
                name="care_im_wrapper: send wait time updates",
            )
