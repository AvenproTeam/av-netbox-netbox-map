"""Static URLs with a cache-busting version for the plugin's own assets.

NetBox serves static files with a long ``max-age`` and the plugin's JS/CSS file
names do not change between releases, so after an upgrade browsers keep running
the previous scripts against the new page. ``{% map_static %}`` appends the
file's modification time, which changes whenever the plugin is reinstalled.
"""
from pathlib import Path

from django import template
from django.templatetags.static import static

register = template.Library()

_STATIC_ROOT = Path(__file__).resolve().parent.parent / 'static'


@register.simple_tag
def map_static(path):
    """Like ``{% static %}``, plus ``?v=<mtime>`` when the file ships with the plugin."""
    url = static(path)
    try:
        version = int((_STATIC_ROOT / path).stat().st_mtime)
    except OSError:
        return url
    return f"{url}{'&' if '?' in url else '?'}v={version}"
