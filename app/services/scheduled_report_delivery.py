"""Resolve the existing Telegram authority for a natural scheduled report."""

from app.services.production_delivery import destination_fingerprint
from app.services.production_runtime_preflight import verify_production_delivery_authority


LIVE_REPORT_SEND = 'LIVE_REPORT_SEND'


def _chat_identity(value):
    value = str(value or '').strip()
    try:
        return int(value)
    except ValueError:
        return value.casefold()


def scheduled_report_destination(config):
    from app.config import Settings

    if config.mode != LIVE_REPORT_SEND:
        raise ValueError('scheduled_report_live_mode_not_selected')
    settings = Settings(_env_file=config.settings_env_file)
    verify_production_delivery_authority(settings)
    production = _chat_identity(settings.telegram_chat_id)
    test = _chat_identity(settings.telegram_test_chat_id)
    if (settings.notification_channel != 'telegram' or not test or not production or production == test
            or settings.telegram_chat_id != settings.telegram_chat_id.strip()
            or not settings.telegram_bot_token.strip()):
        raise ValueError('scheduled_report_production_destination_not_distinct')
    return settings, destination_fingerprint(recipient=settings.telegram_chat_id, token=settings.telegram_bot_token)


def scheduled_report_notifier(config, *, expected_fingerprint):
    from app.services.notification_service import TelegramNotifier

    settings, fingerprint = scheduled_report_destination(config)
    if fingerprint != expected_fingerprint:
        raise ValueError('scheduled_report_production_destination_changed')
    notifier = TelegramNotifier()
    notifier.settings = settings
    return notifier
