"""Pieces a large real-world catalog (prompt2analytics, 270 tools) needed: a tool shortlist, plural and underscore
name matching, comma number lists, hyphenated number words, option lists after a colon, declared sources."""

from __future__ import annotations

import pytest

from jevtools.context import Context
from jevtools.extract import run_extractors
from jevtools.plan import _shortlist_order, _stem, shortlist_tools
from jevtools.sources.retrieval import match_term, singular
from jevtools.spec.catalog import Catalog
from jevtools.spec.infer import described_values, infer_slot


def _tool(name: str, description: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": {"dataset": {"type": "string"}}}}}  # fmt: skip


def test_the_shortlist_finds_tools_by_stem_and_common_phrasing() -> None:
    catalog = Catalog.from_openai([_tool(f"other_tool_{i}", f"Unrelated thing number {i}.") for i in range(30)] + [
        _tool("regression_ols", "Run Ordinary Least Squares (OLS) regression."),
        _tool("describe_dataset", "Describe a dataset: column types and summary statistics."),
        _tool("munge_value_counts", "Compute value counts for a column."),
    ])  # fmt: skip
    tools = list(catalog)
    assert _shortlist_order(tools, Context(messages="Regress wage on education"))[0] == "regression_ols"
    assert _shortlist_order(tools, Context(messages="Give me an overview of the wages data"))[0] == "describe_dataset"
    assert _shortlist_order(tools, Context(messages="How many respondents per country?"))[0] == "munge_value_counts"
    picked = shortlist_tools(tools, Context(messages="Regress wage on education"), 5)
    assert len(picked) == 5 and "regression_ols" in [t.name for t in picked]
    assert [t.name for t in picked] == [t.name for t in tools if t in picked]  # catalog order kept
    assert (_stem("regression"), _stem("regress"), _stem("countries"), _stem("class")) == (
        "regress", "regress", "country", "class")  # fmt: skip


@pytest.mark.parametrize(("mention", "term", "how"), [
    ("regions", "region", "exact"), ("countries", "country", "exact"), ("matches", "match", "exact"),
    ("months to churn", "months_to_churn", "exact"), ("class", "clas", "trigram")])  # fmt: skip
def test_plural_and_spaced_mentions_match_field_names(mention: str, term: str, how: str) -> None:
    found = match_term(mention, term, alias=False)
    assert found is not None and found[1] == how
    assert singular("countries") == "country" and singular("boxes") == "box" and singular("class") == "class"


@pytest.mark.parametrize(("mention", "name"), [("bills", "Bill Turner"), ("roberts", "Robert Klein"),
                                               ("roses", "Rose Meier")])  # fmt: skip
def test_a_plural_noun_is_not_an_exact_match_for_a_word_of_a_longer_name(mention: str, name: str) -> None:
    assert match_term(mention, name, alias=False, fuzzy=False) is None  # "the unpaid bills" is not Bill Turner
    fuzzy = match_term(mention, name, alias=False)
    assert fuzzy is None or fuzzy[1] != "exact"


@pytest.mark.parametrize(("text", "numbers"), [("Fit an ARIMA(1,1,1) to sales", ["1", "1", "1"]),
                                              ("sales of 1,234,567 units", ["1234567"]), ("order 12,500", ["12500"]),
                                              ("a one-period lag", ["1"]), ("forty-five minutes", ["45"]),
                                              ("a well-known fact", [])])  # fmt: skip
def test_number_lists_and_hyphenated_number_words(text: str, numbers: list[str]) -> None:
    assert [str(m.value) for m in run_extractors(Context(messages=text), None).of("number")] == numbers


@pytest.mark.parametrize(("description", "values"), [
    ("Comparison operator: 'eq', 'ne', 'gt', 'lt'.", ["eq", "ne", "gt", "lt"]),
    ("Kernel function: 'triangular' (default), 'epanechnikov', or 'uniform'.",
     ["triangular", "epanechnikov", "uniform"]),
    ("Method: 'standardize' (z-score) or 'normalize' (0-1 range).", ["standardize", "normalize"]),
    ("Examples: 'a', 'b'", None), ("Optional title: 'My chart'", None),
    ("Date format string. Examples: '%Y-%m-%d', '%d/%m/%Y', '%m-%d-%y'", None),
    ("Columns to keep, e.g.: 'age', 'income', 'region'", None),
    ("Name of the new column. Typical names: 'log_wage', 'wage_sq', 'exp2'", None),
    ("Aggregation, for example: 'mean', 'median' or 'sum'", None)])  # fmt: skip
def test_option_lists_after_a_colon(description: str, values: list[str] | None) -> None:
    assert described_values(description) == values


def test_a_declared_source_wins_over_a_temporal_name() -> None:
    column = {"type": "string", "description": "Name of the time column.", "x-jev": {"source": "variables"}}
    tool = {"type": "function", "function": {"name": "kaplan_meier", "description": "Survival curve.",
            "parameters": {"type": "object", "properties": {"time": column}}}}  # fmt: skip
    assert Catalog.from_openai([tool])["kaplan_meier"].slot("time").kind == "ref"
    assert infer_slot("time", {"type": "string"}).kind == "temporal"


def test_a_declared_source_makes_an_untyped_parameter_a_ref() -> None:
    from jevtools.spec.xjev import ParamXJev

    xjevs = {"recipient": ParamXJev(source="contacts")}
    assert infer_slot("recipient", {"description": "Who gets it"}, xjevs=xjevs).kind == "ref"
    assert infer_slot("recipient", {"type": "string", "description": "Who gets it"}, xjevs=xjevs).kind == "ref"
    assert infer_slot("limit", {"type": "integer"}, xjevs={"limit": ParamXJev(source="contacts")}).kind != "ref"


@pytest.mark.parametrize(("noun", "expected"), [
    ("the customer's first name", "the customer's first name"),
    ("the assignee's full name", "the assignee's full name"),
    ("the display name", "the display name"), ("the new name", "the new name"),
    ("the column name", "the column"), ("the customer's name", "the customer"),
    ("the name of the column containing the values", "the column containing the values")])  # fmt: skip
def test_a_ref_noun_keeps_a_name_that_an_adjective_qualifies(noun: str, expected: str) -> None:
    from jevtools.spec.infer import ref_noun

    assert ref_noun(noun) == expected


def test_a_late_default_that_decides_the_value_is_flagged_and_not_verified() -> None:
    from jevtools.decode import _verifies
    from jevtools.kinds.base import LATE_DEFAULT, SlotResult

    pending = SlotResult(path=("dataset",), kind="ref", stakes="identity", dist={LATE_DEFAULT: 0.8, '"wages"': 0.15},
                         values={'"wages"': "wages"}, value="wages", shape="ok", factor=0.8)  # fmt: skip
    bound = pending.bind_late_default("survey", out_of_pool=0.3)
    assert bound.value == "survey" and "defaulted" in bound.flags
    mentioned = pending.bind_late_default("wages", out_of_pool=0.3)  # 0.8 default mass > 0.15 real: still defaulted
    assert "defaulted" in mentioned.flags
    real = SlotResult(path=("dataset",), kind="ref", stakes="identity", dist={LATE_DEFAULT: 0.1, '"wages"': 0.85},
                      values={'"wages"': "wages"}, value="wages", shape="ok", factor=0.85)  # fmt: skip
    assert "defaulted" not in real.bind_late_default("wages", out_of_pool=0.3).flags

    class Q:
        meta = {"candidate": {"value": "survey"}}

    assert not _verifies(Q(), bound)  # type: ignore[arg-type]


def test_a_mention_equal_to_the_late_default_is_implied_and_not_verified() -> None:
    from jevtools.decode import _verifies
    from jevtools.kinds.base import LATE_DEFAULT, SlotResult

    real = SlotResult(path=("dataset",), kind="ref", stakes="identity", dist={LATE_DEFAULT: 0.3, '"wages"': 0.65},
                      values={'"wages"': "wages"}, value="wages", shape="ok", factor=0.65)  # fmt: skip
    implied = real.bind_late_default("wages", out_of_pool=0.3)  # "Granger test of price on sales": the columns' dataset
    assert implied.value == "wages" and "implied" in implied.flags and "defaulted" not in implied.flags
    other = real.bind_late_default("survey", out_of_pool=0.3)  # the columns say survey, the mention wages
    assert other.value == "wages" and "implied" not in other.flags

    class Q:
        meta = {"candidate": {"value": "wages"}}

    assert not _verifies(Q(), implied)  # type: ignore[arg-type]
    assert _verifies(Q(), other)  # type: ignore[arg-type]


def test_a_late_default_reads_the_attribute_a_lists_elements_share() -> None:
    from jevtools.kinds.base import SlotResult
    from jevtools.kinds.late import make_lookup

    def column(name: str, dataset: str) -> SlotResult:
        return SlotResult(path=("columns",), kind="ref", stakes="identity", dist={f'"{name}"': 0.9},
                          values={f'"{name}"': name}, value=name, shape="ok", factor=0.9,
                          attrs={"dataset": dataset})  # fmt: skip

    def columns(*parts: SlotResult) -> dict[str, SlotResult]:
        value = [p.value for p in parts]
        return {"columns": SlotResult(path=("columns",), kind="list", stakes="identity", dist={"k": 0.9},
                                      values={"k": value}, value=value, shape="ok", factor=0.9,
                                      parts={f"m{i}": p for i, p in enumerate(parts)})}  # fmt: skip

    same = make_lookup(columns(column("capital", "firm_panel"), column("investment", "firm_panel")), Context())
    assert same("columns.dataset") == "firm_panel"
    mixed = make_lookup(columns(column("capital", "firm_panel"), column("income", "survey")), Context())
    with pytest.raises(KeyError):
        mixed("columns.dataset")


def test_an_anchor_naming_a_siblings_value_leaves_the_list() -> None:
    from jevtools.kinds.base import SlotResult
    from jevtools.kinds.listing import _names_sibling

    def anchor(dist: dict[str, float], value: object) -> SlotResult:
        return SlotResult(path=("x",), kind="ref", stakes="identity", dist=dist,
                          values={k: k.strip('"') for k in dist if k.startswith('"')}, value=value, shape="ok",
                          factor=max(dist.values()))  # fmt: skip

    taken = {'"firm_id"', '"investment"'}
    firm = anchor({'"firm_id"': 0.47, "⊥excluded": 0.52}, "⊥excluded")  # "Firm fixed effects": elected EXCLUDE
    assert _names_sibling(firm, taken)
    assert _names_sibling(anchor({'"investment"': 0.9}, "investment"), taken)
    assert not _names_sibling(anchor({'"capital"': 0.98}, "capital"), taken)
    assert not _names_sibling(firm, set())


@pytest.mark.parametrize(("name", "description", "required", "output"), [
    ("result_name", "Optional name for the result.", False, True),
    ("output_name", None, False, True),
    ("table", "Optional name for the pivoted result.", False, True),
    ("result_name", "Name for the result.", True, False),  # required: the call is about naming it
    ("new_name", "The new file name, with its extension", False, False),  # a rename's target is not quoted
    ("note", "A note.", False, False)])  # fmt: skip
def test_an_optional_output_name_takes_only_quotes_and_naming_cues(
    name: str, description: str | None, required: bool, output: bool
) -> None:
    schema = {"type": "string", **({"description": description} if description else {})}
    slot = infer_slot(name, schema, required=required)
    assert (slot.role == "output_name") is output
    assert (slot.extract == ("quote",)) is output


def test_an_output_name_is_offered_only_when_the_user_names_the_result() -> None:
    from jevtools.extract import run_extractors
    from jevtools.kinds.span import extractors_of

    slot = infer_slot("result_name", {"type": "string", "description": "Optional name for the result."})
    assert extractors_of(slot) == ("quote",)
    spans = lambda text: [m.text for m in run_extractors(Context(messages=text), None).of("quote")]  # noqa: E731
    assert spans("Sort the store sales by date") == []
    assert spans("Sort the store sales by date into a table called sales_by_date") == ["sales_by_date"]
    assert spans('Standardize income and save it as "survey_z"') == ["survey_z"]


def _defaulted_with_a_weaker_mention():  # type: ignore[no-untyped-def]
    from jevtools.kinds.base import LATE_DEFAULT, SlotResult

    pending = SlotResult(path=("dataset",), kind="ref", stakes="identity", dist={LATE_DEFAULT: 0.6, '"survey"': 0.3},
                         values={'"survey"': "survey"}, value="survey", shape="ok", factor=0.3)  # fmt: skip
    bound = pending.bind_late_default("wages", out_of_pool=0.3)
    assert bound.value == "wages" and "defaulted" in bound.flags
    return bound


def test_reelecting_a_mention_drops_the_default_flag_so_it_is_verified() -> None:
    from jevtools.decode import _verifies, reelect, value_key

    bound = _defaulted_with_a_weaker_mention()
    mention = reelect(bound, value_key("survey"), out_of_pool=0.3)
    assert mention.value == "survey" and "defaulted" not in mention.flags and "implied" not in mention.flags

    class Q:
        meta = {"candidate": {"value": "survey"}}

    assert _verifies(Q(), mention)  # type: ignore[arg-type]


def test_discarding_the_default_drops_its_flag_from_the_next_value() -> None:
    from jevtools.decode import discard_keys, value_key

    bound = _defaulted_with_a_weaker_mention()
    mention = discard_keys(bound, [value_key("wages")], out_of_pool=0.3, note="late bind failed")
    assert mention.value == "survey" and "defaulted" not in mention.flags
    kept = discard_keys(bound, [value_key("survey")], out_of_pool=0.3, note="schema")
    assert kept.value == "wages" and "defaulted" in kept.flags  # the default still carries the value


def _big_catalog(n: int, *extra: dict) -> Catalog:
    return Catalog.from_openai([_tool(f"other_tool_{i}", f"Unrelated thing number {i}.") for i in range(n)] + [*extra])


def test_a_resume_round_on_a_catalog_too_large_for_one_choice_is_shortlisted_and_keeps_its_tool() -> None:
    from types import SimpleNamespace

    from jevtools.plan import compile_round

    catalog = _big_catalog(270, _tool("zz_histogram", "Draw a histogram of a column."))
    pending = SimpleNamespace(state={"tool": "zz_histogram"})  # the clarify card's tool; the reply names no tool
    plan = compile_round(catalog, Context(messages="the wages one"), mode="resume", pending=pending)
    tool = next(q for q in plan.ballot.questions if q.qid == "tool")
    offered = [str(o.value) for o in tool.options]
    assert "zz_histogram" in offered and len(offered) <= 41


def test_the_shortlist_matches_a_tool_alias() -> None:
    histogram = _tool("zz_histogram", "Draw a histogram of a column.")
    histogram["function"]["x-jev"] = {"aliases": ["Histogramm", "Häufigkeitsverteilung"]}
    tools = list(_big_catalog(60, histogram))
    assert _shortlist_order(tools, Context(messages="Erstelle ein Histogramm der Löhne"))[0] == "zz_histogram"


def test_a_request_that_matches_no_tool_is_not_cut_to_the_first_tools_in_the_catalog() -> None:
    tools = list(_big_catalog(60, _tool("zz_histogram", "Draw a histogram of a column.")))
    picked = shortlist_tools(tools, Context(messages="Bitte Verteilung zeigen"), 40)
    assert "zz_histogram" in [t.name for t in picked] and len(picked) == 61  # nothing to rank by: offer every tool
    assert len(shortlist_tools(tools, Context(messages="Draw a histogram"), 40)) == 40
    huge = list(_big_catalog(300))
    assert len(shortlist_tools(huge, Context(messages="Bitte Verteilung zeigen"), 40)) == 40  # over one Choice


def test_only_a_sibling_over_the_same_source_takes_a_value_from_a_list() -> None:
    from jevtools.kinds.base import ResolveContext, SlotResult
    from jevtools.kinds.listing import _sibling_values

    def ref(source: str) -> dict:
        return {"type": "string", "x-jev": {"source": source}}

    params = {"dataset": ref("datasets"), "cluster": ref("variables"),
              "columns": {"type": "array", "items": ref("variables")}}  # fmt: skip
    tool = {"type": "function", "function": {"name": "summarize", "description": "Summarize columns.",
            "parameters": {"type": "object", "properties": params}}}  # fmt: skip
    catalog = Catalog.from_openai([tool])
    spec = catalog["summarize"]
    rc = ResolveContext(ctx=Context(messages="summarize sales and profit in the sales dataset"), catalog=catalog)

    def elected(name: str, value: str) -> SlotResult:
        return SlotResult(path=(name,), kind="ref", stakes="identity", dist={f'"{value}"': 0.9},
                          values={f'"{value}"': value}, value=value, shape="ok", factor=0.9)  # fmt: skip

    rc.cache["slot_results"] = {("summarize", "dataset"): elected("dataset", "sales"),
                                ("summarize", "cluster"): elected("cluster", "region")}  # fmt: skip
    taken = _sibling_values(spec, spec.slot("columns"), rc)
    assert '"sales"' not in taken  # the dataset "sales" is not the column "sales"
    assert taken['"region"'] == 1  # the cluster variable is a column


def test_a_sibling_takes_one_mention_of_its_value_and_a_second_mention_stays_in_the_list() -> None:
    from collections import Counter

    from jevtools.kinds.base import SlotResult
    from jevtools.kinds.listing import _takes_anchor

    def anchor(value: str) -> SlotResult:
        return SlotResult(path=("x",), kind="ref", stakes="identity", dist={f'"{value}"': 0.9},
                          values={f'"{value}"': value}, value=value, shape="ok", factor=0.9)  # fmt: skip

    taken = Counter({'"tenure"': 1})  # "regress wage on education and tenure, clustered by tenure"
    assert not _takes_anchor(anchor("education"), taken)
    assert _takes_anchor(anchor("tenure"), taken)  # one "tenure" is the cluster variable
    assert not _takes_anchor(anchor("tenure"), taken)  # the other is a regressor
