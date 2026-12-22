"""Shared templates, with durations shown as hours and minutes."""

from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR
from app.services.time_calc import format_duration

TEMPLATES_DIR = BASE_DIR / "app" / "templates"


def get_templates(directory: str | None = None) -> Jinja2Templates:
    templates = Jinja2Templates(directory=directory or str(TEMPLATES_DIR))
    templates.env.filters["hm"] = format_duration
    return templates
