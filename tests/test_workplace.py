import pytest

from app.schemas.job import Workplace
from app.services.workplace import WorkplaceFilter, job_state


@pytest.mark.parametrize(
    ("location", "state"),
    [
        ("Campinas, SP", "SP"),
        ("São Paulo, São Paulo, Brazil", "SP"),
        ("Barueri, São Paulo", "SP"),
        ("Greater São Paulo Area", "SP"),
        ("Curitiba, PR (Híbrido)", "PR"),
        ("Belo Horizonte, Minas Gerais, Brazil", "MG"),
        ("Campo Grande, Mato Grosso do Sul, Brazil", "MS"),
        ("Cuiabá, Mato Grosso, Brazil", "MT"),
        ("Brasília, Federal District, Brazil", "DF"),
        ("Pará de Minas, MG", "MG"),
        ("Brazil", None),
        ("Remoto", None),
        ("", None),
    ],
)
def test_the_state_comes_from_the_location_text(location: str, state: str | None) -> None:
    assert job_state(location) == state


SP_HYBRID = WorkplaceFilter(remote=True, hybrid_in=frozenset({"SP"}))


@pytest.mark.parametrize(
    ("workplace", "location", "wanted"),
    [
        ("remote", "Recife, PE", True),
        ("hybrid", "Campinas, SP", True),
        ("hybrid", "Recife, PE", False),
        ("hybrid", "Brazil", False),
        ("onsite", "São Paulo, SP", False),
        ("unknown", "Recife, PE", True),
    ],
)
def test_hybrid_only_in_sao_paulo_and_remote_anywhere(workplace: Workplace, location: str, wanted: bool) -> None:
    assert SP_HYBRID.accepts(workplace, location) is wanted


def test_any_combination_of_workplaces() -> None:
    onsite_only = WorkplaceFilter(remote=False, hybrid_in=frozenset(), onsite_in=frozenset({"RJ"}))
    assert onsite_only.accepts("onsite", "Rio de Janeiro, RJ")
    assert not onsite_only.accepts("onsite", "São Paulo, SP")
    assert not onsite_only.accepts("remote", "Brazil")
    assert not onsite_only.accepts("hybrid", "Rio de Janeiro, RJ")

    everything = WorkplaceFilter(remote=True, hybrid_in=frozenset({"BR"}), onsite_in=frozenset({"BR"}))
    assert all(everything.accepts(workplace, "Brazil") for workplace in ("remote", "hybrid", "onsite", "unknown"))


def test_the_default_keeps_on_site_jobs_out() -> None:
    default = WorkplaceFilter()
    assert default.accepts("remote", "Brazil") and default.accepts("hybrid", "Brazil")
    assert not default.accepts("onsite", "São Paulo, SP")


def test_the_filter_says_what_it_accepts() -> None:
    assert str(WorkplaceFilter()) == "remote: yes, hybrid: BR, on-site: never"
    states = WorkplaceFilter(remote=False, hybrid_in=frozenset(), onsite_in=frozenset({"SP", "RJ"}))
    assert str(states) == "remote: never, hybrid: never, on-site: RJ+SP"
