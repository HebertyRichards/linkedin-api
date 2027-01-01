import logging
from difflib import get_close_matches

import httpx
from pydantic import BaseModel, Field, TypeAdapter

from app.errors import AppError, ErrorKind, from_status
from app.services.workplace import WorkplaceFilter, place_key
from app.sources.base import JSON_HEADERS, TIMEOUT_SECONDS
from app.utils.retry import retrying

logger = logging.getLogger(__name__)

# "nivelado" is the flat answer, and the state is filled in for every city. In the nested one it hangs from the
# "microrregiao", which is null in a new city (Boa Esperança do Norte, MT).
_URL = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/{states}/municipios?view=nivelado"
_ATTEMPTS = 3


class UnknownCityError(Exception):
    """A configured city does not exist in its state: the boot stops. Not in the error catalogue (`errors.py`): the
    setting is wrong, no service failed."""


class _City(BaseModel):
    name: str = Field(alias="municipio-nome")
    state: str = Field(alias="UF-sigla")


_CITIES = TypeAdapter(list[_City])


async def check_cities(
    client: httpx.AsyncClient, workplaces: WorkplaceFilter, *, retry_base_delay: float = 1.0
) -> None:
    """BR-001: a misspelled city would drop every job of it in silence. Raises UnknownCityError. Without the IBGE
    list the worker starts anyway, with a warning: the check is a help, not a condition."""
    wanted = sorted(place for place in workplaces.hybrid_in | workplaces.onsite_in if "/" in place)
    if not wanted:
        return
    states = sorted({place.rpartition("/")[2] for place in wanted})
    try:
        cities = await retrying(lambda: _fetch(client, states), attempts=_ATTEMPTS, base_delay=retry_base_delay)
    except AppError as e:
        logger.warning("Cities not checked, IBGE failed: %s", e)
        return
    missing = set(states) - {city.state for city in cities}
    if missing:
        logger.warning("Cities not checked, IBGE sent no city of %s", ", ".join(sorted(missing)))
        return

    known = {place_key(place): place for place in (f"{city.name}/{city.state}" for city in cities)}
    unknown = [_with_closest(place, known) for place in wanted if place_key(place) not in known]
    if unknown:
        raise UnknownCityError(
            f"WORKPLACE_HYBRID_IN or WORKPLACE_ONSITE_IN has a city that is not in that state: {', '.join(unknown)}"
        )


async def _fetch(client: httpx.AsyncClient, states: list[str]) -> list[_City]:
    try:
        response = await client.get(
            _URL.format(states="%7C".join(states)), headers=JSON_HEADERS, timeout=TIMEOUT_SECONDS
        )
    except httpx.HTTPError as e:
        raise AppError("ibge", ErrorKind.network, type(e).__name__) from e
    if not response.is_success:
        raise from_status("ibge", response.status_code)
    try:
        return _CITIES.validate_json(response.content)
    except ValueError as e:
        raise AppError("ibge", ErrorKind.layout_changed, type(e).__name__, status=response.status_code) from e


def _with_closest(place: str, known: dict[str, str]) -> str:
    state = place.rpartition("/")[2]
    close = get_close_matches(place_key(place), [key for key in known if key.endswith(f"/{state}")], n=1)
    return f"{place} (closest name: {known[close[0]]})" if close else place
