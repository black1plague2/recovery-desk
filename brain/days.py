"""Day after surgery. Pure: today is a parameter. Surgery day is day 0."""
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def post_op_day(surgery_date, today) -> int | None:
    """None when the date is missing, unreadable or in the future (callers then fail safe)."""
    try:
        if isinstance(today, datetime):
            today = today.astimezone(IST).date() if today.tzinfo else today.date()
        if isinstance(surgery_date, datetime):
            surgery_date = surgery_date.date()
        elif not isinstance(surgery_date, date):
            surgery_date = date.fromisoformat(str(surgery_date).strip())
        days = (today - surgery_date).days
    except (TypeError, ValueError, AttributeError):
        return None
    return days if days >= 0 else None
