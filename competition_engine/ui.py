"""Шаблони та локальні статичні файли трьох HTML-поверхонь. JSON-маршрути не змінюються."""
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

PACKAGE = Path(__file__).resolve().parent


def _local(moment: datetime | None, zone: str = 'UTC') -> str:
    if moment is None:
        return ''
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    return moment.astimezone(tz).strftime('%d.%m.%Y %H:%M %Z')


def _utc(moment: datetime | None) -> str:
    return '' if moment is None else moment.astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')


def ui_templates(area: str) -> Jinja2Templates:
    local = PACKAGE.parent / 'templates' / 'intake' if area == 'intake' else PACKAGE / 'templates' / area
    templates = Jinja2Templates(directory=[local, PACKAGE / 'templates' / 'shared'])
    templates.env.filters.update(local=_local, utc=_utc)
    templates.env.globals['catalog_ui'] = area == 'catalog'
    return templates


def mount_ui_assets(app: FastAPI) -> None:
    app.mount('/assets/ui', StaticFiles(directory=PACKAGE / 'static' / 'ui'), name='ui-assets')
