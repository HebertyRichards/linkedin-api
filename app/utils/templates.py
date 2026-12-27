from html import escape
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup


def _telegram(text: str) -> Markup:
    # Telegram knows only &lt; &gt; &amp; &quot;: the &#39; that autoescape writes for ' is a 400.
    return Markup(escape(text, quote=False))  # noqa: S704  escaped right here


# Everything is escaped unless the template says otherwise, and a wrong variable name is an error, not a blank.
_ENV = Environment(
    loader=FileSystemLoader(Path(__file__).parent.parent / "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
_ENV.filters["tg"] = _telegram


def render(template: str, **data: object) -> str:
    """A file of app/templates filled with `data`."""
    return _ENV.get_template(template).render(data).strip()
