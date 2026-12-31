from typing import get_args

import pytest
from pydantic import ValidationError

from app.config.settings import Settings, get_settings
from app.schemas.job import Source
from tests.helpers import FALLBACK, TELEGRAM, TELEGRAM_TOKEN, WHATSAPP, make_settings


def test_email_alone_is_enough() -> None:
    settings = make_settings()
    assert settings.channels == ["email"]
    assert settings.email_from == "onboarding@resend.dev"


def test_primary_channel_comes_first() -> None:
    assert make_settings(**WHATSAPP).channels == ["whatsapp", "email"]
    assert make_settings(**WHATSAPP, notify_primary="email").channels == ["email", "whatsapp"]


def test_primary_without_its_channel_uses_the_configured_one() -> None:
    assert make_settings(notify_primary="whatsapp").channels == ["email"]


def test_incomplete_channel_names_what_is_missing() -> None:
    partial = {key: value for key, value in WHATSAPP.items() if key != "evolution_instance"}
    with pytest.raises(ValidationError, match="whatsapp channel is incomplete, missing: EVOLUTION_INSTANCE"):
        make_settings(**partial)


def test_telegram_alone_is_enough() -> None:
    assert make_settings(**TELEGRAM, resend_api_key="", email_to="").channels == ["telegram"]


def test_all_three_channels_keep_their_order_after_the_primary() -> None:
    assert make_settings(**WHATSAPP, **TELEGRAM).channels == ["whatsapp", "email", "telegram"]
    assert make_settings(**WHATSAPP, **TELEGRAM, notify_primary="telegram").channels == [
        "telegram",
        "email",
        "whatsapp",
    ]


def test_incomplete_telegram_names_what_is_missing() -> None:
    with pytest.raises(ValidationError, match="telegram channel is incomplete, missing: TELEGRAM_CHAT_ID"):
        make_settings(telegram_bot_token=TELEGRAM_TOKEN)


@pytest.mark.parametrize("chat_id", ["@meu_canal", "https://t.me/x", "12 34"])
def test_telegram_chat_id_must_be_numeric(chat_id: str) -> None:
    with pytest.raises(ValidationError, match="numeric chat id"):
        make_settings(**{**TELEGRAM, "telegram_chat_id": chat_id})
    assert make_settings(**{**TELEGRAM, "telegram_chat_id": " -1001234567890 "}).telegram_chat_id == "-1001234567890"


def test_malformed_telegram_token_is_refused_without_echoing_it() -> None:
    with pytest.raises(ValidationError, match="@BotFather") as error:
        make_settings(**{**TELEGRAM, "telegram_bot_token": "not-a-token-value"})
    assert "not-a-token-value" not in str(error.value)


def test_no_channel_is_an_error() -> None:
    with pytest.raises(ValidationError, match="configure at least one channel"):
        make_settings(resend_api_key="", email_to="")


@pytest.mark.parametrize(
    "url",
    ["https://evolution.example.com/", "http://evolution.railway.internal:8080", "http://localhost:8080"],
)
def test_evolution_url_accepted(url: str) -> None:
    assert make_settings(**{**WHATSAPP, "evolution_api_url": url}).evolution_api_url == url.rstrip("/")


def test_evolution_url_without_tls_is_rejected() -> None:
    with pytest.raises(ValidationError, match="https://"):
        make_settings(**{**WHATSAPP, "evolution_api_url": "http://evolution.example.com"})


def test_whatsapp_number_pasted_with_formatting() -> None:
    settings = make_settings(**{**WHATSAPP, "whatsapp_to": "+55 (11) 99999-9999"})
    assert settings.whatsapp_to == "5511999999999"
    assert make_settings(**{**WHATSAPP, "whatsapp_to": "120363000000000000@g.us"}).whatsapp_to.endswith("@g.us")


def test_searches_are_trimmed_and_capped() -> None:
    assert make_settings(job_keywords=" python , ,typescript ").searches == ["python", "typescript"]
    with pytest.raises(ValidationError, match="1 to 3 searches"):
        make_settings(job_keywords="a,b,c,d")


def test_workplace_states_are_codes_and_something_is_wanted() -> None:
    workplaces = make_settings(workplace_hybrid_in=" sp, rj ,").workplaces
    assert workplaces.remote and workplaces.hybrid_in == {"RJ", "SP"} and workplaces.onsite_in == frozenset()
    assert make_settings().workplaces.hybrid_in == {"BR"}
    with pytest.raises(ValidationError, match="unknown: Sao Paulo"):
        make_settings(workplace_hybrid_in="Sao Paulo")
    with pytest.raises(ValidationError, match="no workplace is wanted"):
        make_settings(workplace_remote=False, workplace_hybrid_in="", workplace_onsite_in="")


def test_workplaces_take_cities_with_their_state() -> None:
    typed = " Santo André / sp ,SANTO  ANDRE/SP, São  Paulo/SP, rj, Niterói/RJ "
    workplaces = make_settings(workplace_hybrid_in=typed, workplace_onsite_in=typed).workplaces
    assert workplaces.onsite_in == workplaces.hybrid_in == {"Santo André/SP", "São Paulo/SP", "RJ", "Niterói/RJ"}
    assert "on-site: Niterói/RJ+RJ+Santo André/SP+São Paulo/SP" in str(workplaces)


@pytest.mark.parametrize(
    "place", ["Santo André", "Santo André/XX", "Santo André/BR", "Santo André/", "/SP", "SP/", "12/SP"]
)
@pytest.mark.parametrize("variable", ["workplace_hybrid_in", "workplace_onsite_in"])
def test_a_city_without_a_valid_state_is_refused_with_an_example(variable: str, place: str) -> None:
    with pytest.raises(ValidationError, match=f"Santo André/SP.*unknown: {place}"):
        make_settings(**{variable: f"RJ,{place}"})


def test_the_on_site_choice_is_made_by_the_person_never_assumed() -> None:
    values = make_settings().model_dump()
    assert Settings.model_validate(values).workplaces.onsite_in == frozenset()  # empty is a choice: never
    del values["workplace_onsite_in"]
    with pytest.raises(ValidationError, match="WORKPLACE_ONSITE_IN is missing"):
        Settings.model_validate(values)


def test_every_source_is_on_until_its_own_variable_says_false() -> None:
    every = list(get_args(Source))
    assert make_settings().sources == every
    for name in every:  # a new source without its variable fails here
        assert make_settings(**{f"source_{name}": "false"}).sources == [other for other in every if other != name]


def test_with_every_source_off_the_boot_stops() -> None:
    off: dict[str, object] = {f"source_{name}": False for name in get_args(Source)}
    with pytest.raises(ValidationError, match="no source is on") as error:
        make_settings(**off)
    assert all(name.upper() in str(error.value) for name in off)


@pytest.mark.parametrize("value", ["", "desligada"])
def test_a_source_that_is_neither_on_nor_off_stops_the_boot(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for name, required in {"JOB_KEYWORDS": "python", "JOB_LOCATION": "Brazil", "SOURCE_GUPY": value}.items():
        monkeypatch.setenv(name, required)
    with pytest.raises(RuntimeError, match="SOURCE_GUPY: ") as error:
        get_settings()
    assert "desligada" not in str(error.value)


def test_reveals_bug_a_sender_with_a_display_name_was_refused_at_boot() -> None:
    sender = "Linkedin Api <contato@example.com>"
    assert make_settings(email_from=sender).email_from == sender


@pytest.mark.parametrize(
    "sender",
    ["not an email", "Name contato@example.com", "Name <contato@example.com", "Name\r\nBcc: x <a@example.com>"],
)
def test_a_malformed_sender_is_still_refused(sender: str) -> None:
    with pytest.raises(ValidationError, match="email_from"):
        make_settings(email_from=sender)


@pytest.mark.parametrize("recipient", ["Ana <ana@example.com>", "not an email"])
def test_the_recipient_stays_a_bare_address(recipient: str) -> None:
    # EMAIL_TO is logged masked: a display name there would print a person's name.
    with pytest.raises(ValidationError, match="email_to"):
        make_settings(email_to=recipient)


def test_poll_interval_has_a_floor() -> None:
    with pytest.raises(ValidationError):
        make_settings(poll_interval_seconds=59)


def test_startup_error_lists_names_but_never_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOB_KEYWORDS", "python")
    monkeypatch.setenv("JOB_LOCATION", "Brazil")
    monkeypatch.setenv("RESEND_API_KEY", "re_super_secret_123")
    monkeypatch.setenv("EMAIL_TO", "not an email")
    with pytest.raises(RuntimeError) as error:
        get_settings()
    message = str(error.value)
    assert "EMAIL_TO" in message
    assert "re_super_secret_123" not in message
    assert "not an email" not in message


def test_the_score_is_required_key_and_resume_together() -> None:
    assert make_settings(resume_file="", resume_yaml="titulo: Dev").llm_api_key.get_secret_value()
    with pytest.raises(ValidationError, match="needs LLM_API_KEY and a resume"):
        make_settings(resume_file="")
    with pytest.raises(ValidationError, match="needs LLM_API_KEY and a resume"):
        make_settings(llm_api_key="")
    with pytest.raises(ValidationError, match="RESUME_FILE or RESUME_YAML, not both"):
        make_settings(resume_yaml="titulo: Dev")


def test_resume_yaml_never_shows_in_errors() -> None:
    with pytest.raises(ValidationError) as error:
        make_settings(resume_yaml="contato: {telefone: '(00) 12345-6789'}")
    assert "12345" not in str(error.value)


def test_llm_url_must_be_https_except_on_this_machine() -> None:
    assert make_settings(llm_api_url="http://localhost:11434/v1").llm_api_url == "http://localhost:11434/v1"
    with pytest.raises(ValidationError, match="must start with https"):
        make_settings(llm_api_url="http://api.example.com/v1")


def test_llm_fallback_is_all_or_nothing() -> None:
    assert make_settings(**FALLBACK).llm_fallback_enabled
    assert not make_settings().llm_fallback_enabled
    with pytest.raises(ValidationError, match="LLM fallback is incomplete, missing: LLM_FALLBACK_MODEL"):
        make_settings(**{**FALLBACK, "llm_fallback_model": ""})
    with pytest.raises(ValidationError, match="must start with https") as error:
        make_settings(**{**FALLBACK, "llm_fallback_api_url": "http://api.example.com/v1"})
    assert "sk-or-test-key" not in str(error.value)
