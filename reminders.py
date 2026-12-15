from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def eligible_time(timestamp, start, end):
    local = datetime.fromtimestamp(timestamp, IST)
    minute = local.hour * 60 + local.minute
    if start <= minute < end:
        return timestamp
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day = timedelta(days=int(minute >= end))
    return int((midnight + day + timedelta(minutes=start)).timestamp())


def utc_now():
    return int(datetime.now(timezone.utc).timestamp())
