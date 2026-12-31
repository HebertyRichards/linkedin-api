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


@dataclass(frozen=True)
class WorkplaceFilter:
    remote: bool = True
    hybrid_in: frozenset[str] = frozenset({ANYWHERE})
    onsite_in: frozenset[str] = frozenset()

    def __str__(self) -> str:
        hybrid, onsite = ("+".join(sorted(states)) or "never" for states in (self.hybrid_in, self.onsite_in))
        return f"remote: {'yes' if self.remote else 'never'}, hybrid: {hybrid}, on-site: {onsite}"

    def accepts(self, workplace: Workplace, location: str) -> bool:
        # BR-001: "unknown" goes out; a hybrid or on-site job whose state cannot be read does not (fail closed).
        if workplace == "unknown":
            return True
        if workplace == "remote":
            return self.remote
        states = self.hybrid_in if workplace == "hybrid" else self.onsite_in
        if ANYWHERE in states:
            return True
        state = job_state(location)
        return state is not None and state in states
