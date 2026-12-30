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


def test_a_character_the_font_cannot_print_is_named_by_field_only() -> None:
    with pytest.raises(RuntimeError, match="cannot print in: titulo") as error:
        load_profile(make_settings(resume_file="", resume_yaml=_with(titulo="Programista Łódź")))
    assert "Programista" not in str(error.value)
