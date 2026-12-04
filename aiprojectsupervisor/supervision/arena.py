"""Local safety window shared by the supervised execution entry points."""
from datetime import datetime
from zoneinfo import ZoneInfo

from ..settings import ResourceBlocked

TAIPEI = ZoneInfo("Asia/Taipei")
U11_PREFLIGHT = datetime(2026, 12, 7, 8, 25, tzinfo=TAIPEI)
U11_END = datetime(2026, 12, 8, 5, 0, tzinfo=TAIPEI)


def check_provider_window(now: datetime | None = None) -> None:
    if (now or datetime.now(TAIPEI)) >= U11_PREFLIGHT:
        raise ResourceBlocked("Arena U11 preflight/cleanup hold requires operator resource clearance")
