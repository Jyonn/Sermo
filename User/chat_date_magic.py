from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone


MAGIC_TIME_ZONE = ZoneInfo('Asia/Shanghai')


def chat_date_magic_today():
    return timezone.localdate(timezone=MAGIC_TIME_ZONE)


def chat_date_magic_windows(user):
    if user.is_deleted:
        return []
    today = chat_date_magic_today()
    one_day = timedelta(days=1)
    dates = user.chat_date_magic_grants.filter(
        space_id=user.space_id, date__range=(today, today + one_day),
    ).values_list('date', flat=True).order_by('date')

    def midnight(day):
        return int(datetime.combine(day, time.min, tzinfo=MAGIC_TIME_ZONE).timestamp())

    return [
        dict(date=date.isoformat(), starts_at=midnight(date), ends_at=midnight(date + one_day))
        for date in dates
    ]
