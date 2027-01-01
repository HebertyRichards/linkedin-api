"""The resume checked at boot: a broken one stops the worker, and the error never shows its content."""

from pathlib import Path

import pytest
import yaml

from app.services.profile import load_profile
from tests.helpers import RESUME_YAML, make_settings


def _with(**changes: str) -> str:
    return yaml.safe_dump({**yaml.safe_load(RESUME_YAML), **changes}, allow_unicode=True)


def test_reads_the_file_or_the_variable(tmp_path: Path) -> None:
    path = tmp_path / "curriculo.yaml"
    path.write_text(_with(titulo="From the file"), encoding="utf-8")

    from_file = load_profile(make_settings(resume_file=str(path)))
    from_variable = load_profile(make_settings(resume_file="", resume_yaml=_with(titulo="From the variable")))

    assert (from_file.resume.titulo, from_variable.resume.titulo) == ("From the file", "From the variable")
    assert from_file.contact.nome


def test_a_language_without_labels_asks_for_them() -> None:
    with pytest.raises(RuntimeError, match="language pl has no built-in PDF labels: add rotulos with"):
        load_profile(make_settings(resume_file="", resume_yaml=_with(idioma="pl")))


def test_a_resume_without_any_skill_stops_the_worker() -> None:
    bare = yaml.safe_load(RESUME_YAML)
    for item in (*bare["experiencias"], *bare["projetos"]):
        item["tecnologias"] = []
    bare |= {"habilidades": {"dados": []}, "habilidades_sob_demanda": []}
    with pytest.raises(RuntimeError, match="no skill: fill habilidades") as error:
        load_profile(make_settings(resume_file="", resume_yaml=yaml.safe_dump(bare, allow_unicode=True)))
    assert "Dados" not in str(error.value)


@pytest.mark.parametrize("section", ["projetos", "formacao", "idiomas"])
def test_an_optional_section_may_be_absent_blank_or_empty(section: str) -> None:
    full = yaml.safe_load(RESUME_YAML)
    absent = {key: value for key, value in full.items() if key != section}
    for data in (absent, full | {section: None}, full | {section: []}):
        profile = load_profile(make_settings(resume_file="", resume_yaml=yaml.safe_dump(data, allow_unicode=True)))
        assert profile.resume.empty_sections == [section]


def _seeking(**profile: object) -> str:
    data = yaml.safe_load(RESUME_YAML) | {"perfil_busca": {"modelos_trabalho": ["Remoto"], **profile}}
    return yaml.safe_dump(data, allow_unicode=True)


@pytest.mark.parametrize("text", [_seeking(), _seeking(niveis=None), _seeking(niveis=[])])
def test_the_sought_levels_may_be_absent_blank_or_empty(text: str) -> None:
    assert load_profile(make_settings(resume_file="", resume_yaml=text)).resume.perfil_busca.niveis == []


@pytest.mark.parametrize("written", ["níveis", "Niveis", "nivel", "nível"])
def test_misspelt_sought_levels_stop_the_worker(written: str) -> None:
    """Dropped in silence, every level would go out to someone who asked for one."""
    with pytest.raises(RuntimeError, match=r"misspelt section: rename it to perfil_busca\.niveis$"):
        load_profile(make_settings(resume_file="", resume_yaml=_seeking(**{written: ["Júnior"]})))


@pytest.mark.parametrize(
    ("section", "written"),
    [
        ("formacao", "formação"),
        ("formacao", "FORMACAO"),
        ("formacao", "formcao"),
        ("projetos", "projeto"),
        ("idiomas", "Idiomas"),
    ],
)
def test_a_misspelt_optional_section_stops_the_worker(section: str, written: str) -> None:
    full = yaml.safe_load(RESUME_YAML)
    full[written] = full.pop(section)
    with pytest.raises(RuntimeError, match=f"misspelt section: rename it to {section}$"):
        load_profile(make_settings(resume_file="", resume_yaml=yaml.safe_dump(full, allow_unicode=True)))


def test_an_unknown_section_with_another_name_does_not_stop_the_worker() -> None:
    bare = {key: value for key, value in yaml.safe_load(RESUME_YAML).items() if key != "formacao"}
    text = yaml.safe_dump(bare | {"informacao": "x", "certificados": ["x"], 2026: "x"}, allow_unicode=True)
    assert load_profile(make_settings(resume_file="", resume_yaml=text)).resume.empty_sections == ["formacao"]


def test_a_character_the_font_cannot_print_is_named_by_field_only() -> None:
    with pytest.raises(RuntimeError, match="cannot print in: titulo") as error:
        load_profile(make_settings(resume_file="", resume_yaml=_with(titulo="Programista Łódź")))
    assert "Programista" not in str(error.value)
