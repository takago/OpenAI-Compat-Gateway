import calendar
from datetime import datetime
from zoneinfo import ZoneInfo

async def current_time(args, settings):
    zone = args.get('timezone', settings['timezone'])
    now = datetime.now(ZoneInfo(zone))
    return dict(datetime=now.isoformat(timespec='seconds'), date=now.date().isoformat(), time=now.strftime('%H:%M:%S'), weekday=calendar.day_name[now.weekday()], timezone=zone)

async def get_calendar(args, settings):
    year, month = args['year'], args['month']
    return dict(year=year, month=month, first_weekday='Monday', weeks=calendar.Calendar().monthdayscalendar(year, month), text=calendar.TextCalendar().formatmonth(year, month))
