"""Per-request context overrides (``merge_context``): a request may narrow ``shareable`` but never widen it, may only
name the fields its host allows, and can never grant trust (``trusted_tools``) or replace host configuration."""

from __future__ import annotations

from typing import Any

import pytest

from jevtools.adapters._router import CONTEXT_FIELDS, ContextOverrideError, merge_context
from jevtools.context import Context, build_state
from tests.scenario.fixtures import SCENARIO_NOW

PROFILE = {"name": "Sam Muster", "home_city": "Zurich", "salary": 123456}


def operator(**fields: Any) -> Context:
    return Context(messages="hi", now=SCENARIO_NOW, user=dict(PROFILE), shareable=("name",), **fields)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (None, ("name",)),  # None means "no change", not "everything but secrets"
        (["name", "home_city", "salary"], ("name",)),  # fields the operator withheld stay withheld
        (["salary"], ()),
        ([], ()),  # a request may share nothing
        (["name"], ("name",)),
    ],
)
def test_a_request_may_only_narrow_shareable(requested: list[str] | None, expected: tuple[str, ...]) -> None:
    merged = merge_context(operator(), {"shareable": requested})
    assert merged is not None and merged.shareable == expected
    user = build_state(merged).get("user", {})
    assert "salary" not in user and "home_city" not in user


def test_salary_and_home_stay_private_after_a_shareable_null_override() -> None:
    """The reported repro: ``{"shareable": None}`` restored the salary and home fields to the Jev state."""
    merged = merge_context(operator(), {"shareable": None})
    assert merged is not None
    assert build_state(merged)["user"] == {"name": "Sam Muster"}


def test_narrowing_an_unrestricted_operator_takes_the_request_list() -> None:
    base = Context(messages="hi", now=SCENARIO_NOW, user=dict(PROFILE))  # shareable None: all but secrets
    merged = merge_context(base, {"shareable": ["name", "name", "home_city"]})
    assert merged is not None and merged.shareable == ("name", "home_city")
    assert merge_context(base, {"shareable": None}).shareable is None  # type: ignore[union-attr]


def test_secrets_stay_secret_whatever_a_request_shares() -> None:
    base = Context(messages="hi", now=SCENARIO_NOW, user={"name": "Sam", "password": "hunter2"})
    merged = merge_context(base, {"shareable": ["name", "password"]})
    assert merged is not None
    from jevtools.plan import secret_user_fields

    assert build_state(merged, secret_fields=secret_user_fields(None, merged))["user"] == {"name": "Sam"}


def test_a_request_cannot_grant_trust() -> None:
    base = operator(trusted_tools=("get_order",))
    with pytest.raises(ValueError, match="trusted_tools") as info:
        merge_context(base, {"trusted_tools": ["get_order", "read_inbox"]})
    assert "host" in str(info.value)
    for field in ("sources", "messages", "entities", "clock"):
        with pytest.raises(ValueError, match=field):
            merge_context(base, {field: None})
    kept = merge_context(base, {"locale": "de-CH"})
    assert kept is not None and kept.trusted_tools == ("get_order",) and kept.locale == "de-CH"


def test_the_allow_list_refuses_fields_by_name() -> None:
    allowed = ("now", "tz", "locale", "user", "shareable")
    merged = merge_context(operator(), {"tz": "UTC", "user": {"name": "Bo"}}, allowed=allowed)
    assert merged is not None and merged.tz == "UTC" and merged.user == {"name": "Bo"}
    with pytest.raises(ContextOverrideError, match=r"\['include_system', 'observations'\]") as info:
        merge_context(operator(), {"include_system": True, "observations": [], "tz": "UTC"}, allowed=allowed)
    assert info.value.fields == ("include_system", "observations")
    assert "now, tz, locale, user, shareable" in str(info.value)
    with pytest.raises(ContextOverrideError, match="locale"):
        merge_context(operator(), {"locale": "en"}, allowed=())
    # without an allow-list (host code), every override field may be named
    assert merge_context(operator(), dict.fromkeys(("include_system",), True)).include_system  # type: ignore[union-attr]
    assert set(CONTEXT_FIELDS) == {"now", "tz", "locale", "user", "shareable", "secret_fields", "include_system",
                                   "observations"}  # fmt: skip


def test_a_request_adds_secret_fields_and_never_takes_the_hosts_back() -> None:
    base = Context(user={"name": "Ann", "office": {"door": "4417"}}, secret_fields=("office.door",))
    merged = merge_context(base, {"secret_fields": ["alarm"]}, allowed=("secret_fields",))
    assert merged is not None and merged.secret_fields == ("office.door", "alarm")
    kept = merge_context(base, {"secret_fields": []}, allowed=("secret_fields",))
    assert kept is not None and kept.secret_fields == ("office.door",)


def test_a_context_object_from_host_code_still_replaces() -> None:
    replacement = Context(messages="hi", shareable=None, trusted_tools=("get_order",))
    assert merge_context(operator(), replacement) is replacement


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"tz": "Not/AZone"}, "tz"),
        ({"tz": "../../../etc/passwd"}, "tz"),
        ({"tz": ""}, "tz"),
        ({"now": "9999-12-31T23:59:59-23:59"}, "now"),
    ],
)
def test_a_bad_tz_or_now_override_raises_a_value_error(override: dict[str, Any], field: str) -> None:
    """They used to pass ``merge_context`` and fail inside the decision (a 500 on the proxy)."""
    with pytest.raises(ValueError, match=field):
        merge_context(operator(tz="Europe/Zurich"), override)


def test_context_checks_tz_and_names_a_bare_offset() -> None:
    with pytest.raises(ValueError, match="IANA"):
        Context(tz="Not/AZone")
    assert Context(tz="UTC+02:00").current_time().utcoffset() is not None
    offset_only = Context(now="2026-09-24T14:05:00+02:00")  # pydantic's TzInfo names itself "+02:00"
    assert offset_only.timezone_name == "UTC+02:00"
    assert offset_only.current_time().isoformat() == "2026-09-24T14:05:00+02:00"


WHERE = {"type": "function", "function": {"name": "note", "description": "Write a note", "parameters": {
    "type": "object", "properties": {"where": {"type": "string", "x-jev": {"default_from": "user.home"}}},
    "required": ["where"]}}}  # fmt: skip


@pytest.mark.parametrize(
    ("user", "shareable", "shown"),
    [
        ({"home": "Bahnhofstr 1"}, None, "Bahnhofstr 1, the user's home"),
        ({"home": "Bahnhofstr 1"}, ("name",), "the user's home"),
        ({"home": "Bahnhofstr 1"}, ("home",), "Bahnhofstr 1, the user's home"),
    ],
)
def test_a_context_default_shows_only_a_field_jev_may_see(
    user: dict[str, Any], shareable: tuple[str, ...] | None, shown: str
) -> None:
    """A ``default_from: user.<field>`` default is bound as before, but its ``{default}`` text (sent to Jev) carries
    the value only when ``state.user`` would carry the field."""
    from jevtools.kinds.base import resolve_default
    from jevtools.spec.catalog import Catalog

    catalog = Catalog.from_openai([WHERE])
    tool = next(iter(catalog))
    ctx = Context(messages="hi", now=SCENARIO_NOW, user=user, shareable=shareable)
    default = resolve_default(tool, tool.slot("where"), ctx, catalog)
    assert default is not None and default.value == "Bahnhofstr 1" and default.display == shown


def test_a_secret_profile_field_is_never_shown_as_a_default() -> None:
    from jevtools.kinds.base import resolve_default
    from jevtools.spec.catalog import Catalog

    pin = {"type": "string", "x-jev": {"kind": "secret", "default_from": "user.home"}}
    secret_reader = {"type": "function", "function": {"name": "login", "description": "Log in", "parameters": {
        "type": "object", "properties": {"pin": pin}, "required": ["pin"]}}}  # fmt: skip
    catalog = Catalog.from_openai([WHERE, secret_reader])
    tool = catalog.tools[0]
    for user in ({"home": "Bahnhofstr 1"}, {"password": "hunter2"}):
        ctx = Context(messages="hi", now=SCENARIO_NOW, user=user)  # shareable None: all but secrets
        path = "user.home" if "home" in user else "user.password"
        slot = tool.slot("where").model_copy(update={"default_from": path})
        default = resolve_default(tool, slot, ctx, catalog)
        assert default is not None and default.value in user.values()
        assert next(iter(user.values())) not in default.display
