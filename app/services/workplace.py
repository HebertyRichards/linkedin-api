import unicodedata
from dataclasses import dataclass

from app.schemas.job import Workplace

ANYWHERE = "BR"
STATES: dict[str, tuple[str, ...]] = {
    "AC": ("acre",),
    "AL": ("alagoas",),
    "AP": ("amapa",),
    "AM": ("amazonas",),
    "BA": ("bahia",),
    "CE": ("ceara",),
    "DF": ("distrito federal", "federal district"),
    "ES": ("espirito santo",),
    "GO": ("goias",),
    "MA": ("maranhao",),
    "MT": ("mato grosso",),
    "MS": ("mato grosso do sul",),
    "MG": ("minas gerais",),
    "PA": ("para",),
    "PB": ("paraiba",),
    "PR": ("parana",),
    "PE": ("pernambuco",),
    "PI": ("piaui",),
    "RJ": ("rio de janeiro",),
    "RN": ("rio grande do norte",),
    "RS": ("rio grande do sul",),
    "RO": ("rondonia",),
    "RR": ("roraima",),
    "SC": ("santa catarina",),
    "SP": ("sao paulo",),
    "SE": ("sergipe",),
    "TO": ("tocantins",),
}
# Longest first: "Greater Mato Grosso do Sul Area" is MS, not MT.
_NAMES = sorted(((name, code) for code, names in STATES.items() for name in names), key=lambda pair: -len(pair[0]))


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join("".join(char if char.isalpha() else " " for char in text).split())


def job_state(location: str) -> str | None:
    # Sources write "Campinas, SP", "São Paulo, São Paulo, Brazil" or "Greater São Paulo Area": the state comes last.
    parts = [part.strip() for part in location.split("(")[0].split(",")]
    for part in reversed(parts):
        if part.upper() in STATES:
            return part.upper()
        plain = _plain(part)
        for name, code in _NAMES:
            if plain == name:
                return code
    for part in reversed(parts):
        padded = f" {_plain(part)} "
        for name, code in _NAMES:
            if f" {name} " in padded:
                return code
    return None


def read_place(text: str) -> str | None:
    """A code ("SP", "BR") or a city with its state ("Santo André/SP"), tidied up. None: neither."""
    city, slash, state = text.rpartition("/")
    state = state.strip().upper()
    if not slash:
        return state if state in STATES or state == ANYWHERE else None
    return f"{' '.join(city.split())}/{state}" if _plain(city) and state in STATES else None


def place_key(place: str) -> str:
    """What two spellings of the same place share: "Embu Guaçu/SP" and "Embu-Guaçu/SP"."""
    city, slash, state = place.rpartition("/")
    return _plain(city).replace(" ", "") + slash + state


def _city_key(location: str) -> str | None:
    # The city comes first and only counts with its state after it: "São Paulo, Brazil" may be the whole state.
    city, _, rest = location.split("(")[0].partition(",")
    state = job_state(rest)
    return place_key(f"{city}/{state}") if state else None


@dataclass(frozen=True)
class WorkplaceFilter:
    """Places as `read_place` gives them: codes of whole states, BR, or cities ("Santo André/SP")."""

    remote: bool = True
    hybrid_in: frozenset[str] = frozenset({ANYWHERE})
    onsite_in: frozenset[str] = frozenset()

    def __str__(self) -> str:
        hybrid, onsite = ("+".join(sorted(places)) or "never" for places in (self.hybrid_in, self.onsite_in))
        return f"remote: {'yes' if self.remote else 'never'}, hybrid: {hybrid}, on-site: {onsite}"

    def accepts(self, workplace: Workplace, location: str) -> bool:
        # BR-001: "unknown" goes out; a hybrid or on-site job whose place cannot be read does not (fail closed).
        if workplace == "unknown":
            return True
        if workplace == "remote":
            return self.remote
        places = self.hybrid_in if workplace == "hybrid" else self.onsite_in
        if ANYWHERE in places or job_state(location) in places:
            return True
        return _city_key(location) in {place_key(place) for place in places}
