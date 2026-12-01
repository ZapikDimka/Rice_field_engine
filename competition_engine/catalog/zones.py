"""Часові пояси: перевірка IANA-імені, локальний час → UTC з виявленням переходів сезонного часу."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import ReasonCode


def require_zone(name: str) -> ZoneInfo:
    if name != 'UTC' and name not in _known():
        raise DomainError(ReasonCode.INVALID_INPUT, f'Невідомий часовий пояс IANA: {name}')
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise DomainError(ReasonCode.INVALID_INPUT, f'Невідомий часовий пояс IANA: {name}') from exc


_ZONES: set[str] | None = None


def _known() -> set[str]:
    global _ZONES
    if _ZONES is None:
        _ZONES = available_timezones()
    return _ZONES


def local_to_utc(local: datetime, zone_name: str) -> datetime:
    """Наївний локальний час організатора → UTC.

    Неіснуючий (весняний перехід) або неоднозначний (осінній) момент відхиляється з поясненням
    і варіантами в UTC — панель просить обрати інший момент (ТЗ §4, «Перехід сезонного часу»).
    """
    if local.tzinfo is not None:
        raise ValueError('Очікується локальний час без поясу')
    zone = require_zone(zone_name)
    early, late = local.replace(tzinfo=zone, fold=0), local.replace(tzinfo=zone, fold=1)
    if early.utcoffset() != late.utcoffset():
        a, b = (x.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC') for x in (early, late))
        # fold=0/1 дають різні зсуви: або час повторюється, або його не існує.
        if early.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != local:
            raise DomainError(ReasonCode.INVALID_INPUT,
                              f'{local:%Y-%m-%d %H:%M} не існує в {zone_name} (перехід на літній час). '
                              f'Найближчі моменти: {a} або {b}. Вкажіть інший час.')
        raise DomainError(ReasonCode.INVALID_INPUT,
                          f'{local:%Y-%m-%d %H:%M} у {zone_name} трапляється двічі: {a} або {b}. '
                          'Вкажіть момент у UTC.')
    return early.astimezone(timezone.utc)


def to_local(moment: datetime, zone_name: str) -> datetime:
    try:
        return moment.astimezone(ZoneInfo(zone_name))
    except (ZoneInfoNotFoundError, ValueError):
        return moment.astimezone(timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
