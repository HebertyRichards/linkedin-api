import unicodedata

BRAZIL = {"brazil", "brasil"}


def plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().strip().lower()


def in_place(location: str, *, city: str, state: str) -> bool:
    """BR-012: JOB_LOCATION ("Brazil", "São Paulo", "Curitiba, Brazil": its first part) names the job's city, its state
    or its country, compared without accents or case. A filled `state` means Brazil. A job without a city or state
    (most remote ones) gives no place: it is kept, and the score reads its text."""
    if not (city or state):
        return True
    return plain(location.split(",")[0]) in {plain(city), plain(state), *(BRAZIL if state else ())}
