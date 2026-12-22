"""Recall and remember skills: default context, stated facts, time questions.

#2332: a connection with a default context (``?context=<uuid>``, #2125) skips
``list_contexts()`` in recall and remember, as session-start already does.
#2331: remember stores what the material states (no fact-check notes), searches
before writing an updated fact and passes ``supersedes``, and stamps the
material's own date in ``details.observed_at``.
#2333: recall answers count / when / current-value questions from the whole
set, sorted by the date the fact held, newest value current.
#2690: the skills also accept the SessionStart hook's default-context line,
load their tools with one ``ToolSearch`` call and write with
``tags_normalize=true`` instead of calling ``list_tags`` first.
#3108: the remember skill agrees with the tool schema (importance default,
``dedupe``, ``delivery_mode``) and the server instructions (a changed fact is a
new memory), and leaves what the server text already says to
``guide(["remember"])``; the tests for those dropped passages pin the server text.

Each rule is pinned in the Claude command and in the Codex skill (SYNC pair).
"""

from __future__ import annotations

import pytest

from mcp_server.tools import get_tool_definitions
from tests.plugin.conftest import REPO_ROOT
from utils.time_trigger import normalize_trigger

RECALL = "plugins/kagura-memory-claude/skills/recall/SKILL.md"
REMEMBER = "plugins/kagura-memory-claude/skills/remember/SKILL.md"
SESSION_SUMMARY = "plugins/kagura-memory-claude/skills/session-summary/SKILL.md"
SESSION_START = "plugins/kagura-memory-claude/skills/session-start/SKILL.md"
CODEX = "plugins/kagura-memory/skills/kagura-memory/SKILL.md"
DEFAULT_CONTEXT = "Default context: <name>; omit context_id"


def _flat(relative: str) -> str:
    return " ".join((REPO_ROOT / relative).read_text(encoding="utf-8").split())


def _section(text: str, start: str, end: str) -> str:
    head = text.index(start)
    return text[head : text.index(end, head)]


CONTEXT_STEPS = {
    RECALL: ("### 1. Resolve the target context", "### 2."),
    REMEMBER: ("### 1. Resolve the target context", "### 2."),
    SESSION_SUMMARY: ("### 3. Get the target context", "### 4."),
}


@pytest.mark.parametrize("relative", [RECALL, REMEMBER, SESSION_SUMMARY])
def test_default_context_skips_list_contexts_before_the_listing(relative, hook_module):
    text = _flat(relative)
    step = _section(text, *CONTEXT_STEPS[relative])
    assert DEFAULT_CONTEXT in step
    # #2690: the SessionStart hook line is a source too (its prefix, quoted).
    assert f'"{hook_module.DEFAULT_CONTEXT_PREFIX.strip()}"' in step
    assert "skip `list_contexts()`" in step and "without `context_id`" in step
    # #3295: a repository names its context; the id is then passed in every call.
    assert f'"{hook_module.PROJECT_CONTEXT_PREFIX.strip()}"' in step
    assert f'"{hook_module.PROJECT_CONTEXT_PREFIX.strip()}" wins over both' in step
    # The skip comes first; list_contexts() is the "Otherwise" path.
    assert (
        step.index(DEFAULT_CONTEXT) < step.index("Otherwise:") < step.index("``` list_contexts()")
    )


def test_session_start_skip_quotes_the_hook_prefix(hook_module):
    """#2690: session-start's default-context skip accepts the hook line too."""
    text = _flat(SESSION_START)
    head = text.index("**When the connection has a default context**")
    skip = text[head : text.index("Otherwise:", head)]
    assert DEFAULT_CONTEXT in skip and "skip `list_contexts()`" in skip
    assert f'"{hook_module.DEFAULT_CONTEXT_PREFIX.strip()}"' in skip


def _codex(name: str) -> str:
    """One top-level section of the Codex skill (``## Recall``, ``## Remember``)."""
    text = _flat(CODEX)
    head = text.index(f"## {name} ")
    nxt = text.find(" ## ", head + 3)
    return text[head : nxt if nxt != -1 else len(text)]


def _remember_rules(relative: str) -> str:
    if relative == CODEX:
        return _codex("Remember")
    return _section(_flat(relative), "### 2. Parse the input", "### 3. Save")


def _recall_rules(relative: str) -> str:
    if relative == CODEX:
        return _codex("Recall")
    return _section(_flat(relative), "### 2b. When, how many", "### 3. Read the response signals")


def test_codex_recall_and_remember_skip_list_contexts_on_a_default_context(hook_module):
    for name in ("Recall", "Remember"):
        section = _codex(name)
        assert DEFAULT_CONTEXT in section and "skip `list_contexts()`" in section
        assert f'"{hook_module.DEFAULT_CONTEXT_PREFIX.strip()}"' in section  # #2690


def _write_rules(relative: str) -> str:
    """Where a skill decides its tags and makes the write (#2690)."""
    if relative == CODEX:
        return _codex("Remember")
    if relative == SESSION_SUMMARY:
        return _section(_flat(relative), "### 4. Save each item", "### 4a.")
    return _section(_flat(relative), "### 2. Parse the input", "### 4. Confirm")


@pytest.mark.parametrize("relative", [REMEMBER, SESSION_SUMMARY, CODEX])
def test_remember_writes_with_tags_normalize_and_no_list_tags(relative):
    """#2690: the server folds tag spelling variants, so no list_tags round trip."""
    text = _write_rules(relative)
    assert "tags_normalize=true" in text
    assert "`tag_normalized`" in text
    assert "no spelling variants" in text
    assert "list_tags(context_id=...)` first" not in text
    assert "Call `list_tags`" not in text
    assert "spellings `list_tags(" not in text


def test_remember_default_context_skip_no_longer_calls_list_tags():
    step = _section(_flat(REMEMBER), "### 1. Resolve the target context", "### 2.")
    assert "list_tags" not in step
    assert "list_tags" not in _codex("Remember").split("Otherwise ask before writing")[0]


TOOL_LOADS = {
    REMEMBER: ("remember", "remember_batch", "recall", "update_memory"),
    RECALL: ("recall", "list", "reference"),
    SESSION_SUMMARY: (
        "remember_batch",
        "remember",
        "update_memory",
        "create_edge",
        "forget",
        "load_pinned",
        "reference",
    ),
}


@pytest.mark.parametrize("relative", [REMEMBER, RECALL, SESSION_SUMMARY])
def test_claude_skills_load_the_tools_in_one_toolsearch_call(relative):
    """#2690: a client that defers MCP tools loads them in one round trip."""
    text = _flat(relative)
    assert text.count("select:mcp__kagura-memory__") == 1
    head = text.index("## Steps")
    load = text[head : text.index("### 1.", head)]
    query = load[load.index("select:") : load.index('")', load.index("select:"))]
    names = {n.removeprefix("mcp__kagura-memory__") for n in query[len("select:") :].split(",")}
    assert names == set(TOOL_LOADS[relative])
    assert "`mcp__kagura-memory__list_contexts`" in load
    # The no-default path may also call get_context_info before the first write.
    assert "`mcp__kagura-memory__get_context_info`" in load
    assert "Never call `ToolSearch` a second time" in load
    assert "has no `ToolSearch`: skip this paragraph" in load


def test_codex_skill_carries_no_toolsearch_text():
    assert "ToolSearch" not in _flat(CODEX)


def test_server_text_points_a_write_at_tags_normalize():
    """#2690: the tool text and guide topics no longer send a write to list_tags first."""
    from mcp_server.tools.guide import GUIDE_TOPICS

    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    tags = tools["remember"]["inputSchema"]["properties"]["tags"]["description"]
    assert "tags_normalize" in tags and "list_tags" not in tags
    assert "remember" not in tools["list_tags"]["description"]
    for topic in ("remember.layers", "list_tags.usage"):
        text = GUIDE_TOPICS[topic]
        assert "tags_normalize=true" in text
        assert "BEFORE remember" not in text and "list_tags() first" not in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_stores_facts_as_stated(relative):
    text = _remember_rules(relative)
    assert "Store what the material states, as it states it." in text
    assert "Do not fact-check it" in text
    assert "end years or qualifiers the material does not contain" in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_searches_before_an_update_and_supersedes(relative):
    text = _remember_rules(relative)
    assert 'recall(context_id=..., query="<the subject>", k=3, full=0)' in text
    assert "(no `context_id` on a default context)" in text
    assert "`supersedes=<that memory_id>`" in text
    assert "Never store the new value next to the old one without `supersedes`." in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_a_changed_fact_is_a_new_memory_as_the_server_instructions_say(relative):
    """#3108: the skill no longer offers ``update_memory`` for a value that changed."""
    from mcp_server.transport import SERVER_INSTRUCTIONS_BASE

    assert (
        "When something about the user changes, store it as a new memory; "
        "do not rewrite the old one."
    ) in SERVER_INSTRUCTIONS_BASE
    text = _remember_rules(relative)
    assert "store the new value as a new memory with `supersedes=<that memory_id>`" in text
    assert "do not rewrite the old row" in text
    # update_memory stays for correcting the same fact, as its description says.
    assert "`update_memory` is for the same fact stored wrongly" in text
    assert "not for a value that changed" in text
    assert "or edit that row with `update_memory`" not in text
    assert "(or `update_memory`)" not in text
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    assert (
        "replace an outdated fact with supersedes=<old_memory_id>"
        in (tools["remember"]["description"])
    )


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_importance_default_matches_the_schema(relative):
    """#3108: the skill said 0.8 while the schema says 0.5."""
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    schema = tools["remember"]["inputSchema"]["properties"]["importance"]["description"]
    assert "(default 0.5)" in schema
    assert "Critical 0.9-1.0, useful 0.6-0.8, reference 0.3-0.5" in schema
    text = _flat(relative)
    assert "default: 0.8" not in text
    rules = _remember_rules(relative) if relative == CODEX else _write_rules(relative)
    if relative == REMEMBER:
        assert "the default is 0.5" in rules
    else:
        assert "omitted, it is 0.5" in rules
    assert "critical 0.9-1.0, useful 0.6-0.8, reference 0.3-0.5" in rules


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_dedupe_line_matches_the_schema(relative):
    """#3108: one line for ``dedupe``, its values and default as the schema has them."""
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    dedupe = tools["remember"]["inputSchema"]["properties"]["dedupe"]
    assert {"suggest", "check"} <= set(dedupe["enum"])
    assert dedupe["description"].startswith("suggest (default)")
    text = _write_rules(relative)
    assert "default `suggest`" in text
    assert "`supersede_candidate`" in text and "`duplicate_candidate`" in text
    assert "guide topic `remember.dedupe`" in text


def test_delivery_mode_line_matches_the_schema():
    """#3108: one line for ``delivery_mode`` (the Codex skill already has its pin step)."""
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    mode = tools["remember"]["inputSchema"]["properties"]["delivery_mode"]
    assert {"on_recall", "always"} <= set(mode["enum"])
    assert "'on_recall' (default)" in mode["description"]
    text = _write_rules(REMEMBER)
    assert "`delivery_mode`: leave the default `on_recall`; `always` pins" in text
    assert "guide topic `remember.delivery`" in text
    assert 'Pin a memory with `delivery_mode="always"` ONLY' in _codex("Remember")


def test_remember_skill_points_at_the_guide_topics_it_names():
    """#3108: every guide topic the skill names comes back from ``guide(["remember"])``."""
    import re

    from mcp_server.tools.guide import GUIDE_INDEX, GUIDE_TOPICS

    text = _flat(REMEMBER)
    assert text.count('`guide(["remember"])`') == 2  # the pointer and the guardrails line
    assert "**The rest is on the server.**" in text
    named = set(re.findall(r"(?:guide )?topic `([a-z_.]+)`", text))
    assert named == {"remember.observed_at", "remember.dedupe", "remember.delivery", "guardrails"}
    for topic in named:
        assert topic in GUIDE_INDEX["remember"] and topic in GUIDE_TOPICS


def test_dropped_skill_passages_are_in_the_server_text():
    """#3108: what the skill no longer repeats, the description, schema or guide still says."""
    from mcp_server.tools.guide import GUIDE_INDEX, GUIDE_TOPICS

    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    remember = tools["remember"]
    props = remember["inputSchema"]["properties"]
    guide = " ".join(GUIDE_TOPICS[t] for t in GUIDE_INDEX["remember"])
    # Write for recall, the Good / Bad pair, long material, tags.
    for phrase in (
        "Write the summary as the reusable conclusion, not the process, with the terms "
        "a future search would use.",
        'Good: "JWT expiry caused 401. Fixed with refresh token rotation and clock skew handling."',
        'Bad: "Discussed auth errors in today\'s meeting."',
        "Long material (>2000 chars): store several memories, one per topic, linked by "
        "shared tags — never 'part 1/3'.",
        "Write with tags_normalize=true to reuse the stored tag spellings",
        # supersedes, the confirm step, the lifecycle.
        "Updating a fact: pass supersedes=<old_memory_id>.",
        "lint is advisory — the memory is stored; act on a hint with update_memory().",
        "scope is its consolidation lifecycle, not whether it was saved",
        # Guardrails: the safe-alternative summary, block, the author and the cap.
        "Write the summary as the safe alternative, stated as a fact.",
        "'block' only when the call itself does the damage.",
        "Authoring needs the context editor role and a user credential; keep a context "
        "at 20 or fewer.",
    ):
        assert phrase in guide, phrase
    assert "best 100-250" in props["summary"]["description"]
    assert "never store secrets, credentials or PII" in remember["description"]
    assert "coordinates go only in details.location" in remember["description"]
    assert "never the write time" in props["observed_at"]["description"]
    assert set(props["source_type"]["enum"]) == {"file", "url", "vault", "api", "manual"}
    assert "max 2048" in props["source_uri"]["description"]
    assert "declared_link" in props["linked_memory_ids"]["description"]
    assert "unresolved skipped" in props["linked_source_uris"]["description"]
    assert 'Manual: guide(["remember"])' in remember["description"]


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_stamps_the_materials_own_date_as_a_plain_date(relative):
    text = _remember_rules(relative)
    assert "`details.observed_at`" in text
    assert "`YYYY-MM-DD`" in text


@pytest.mark.parametrize("relative", [RECALL, CODEX])
def test_recall_time_and_count_questions(relative):
    text = _recall_rules(relative)
    assert "never count from the top five" in text
    assert 'order_by="created_at", include_details=true, limit=50)' in text
    assert "`total`" in text and "`next_cursor`" in text and "`has_more`" in text
    assert "k=20, full=0)" in text
    assert '{"details.observed_at": "2024-03-07"}' in text
    # #2330: the server filters and orders by the event time.
    assert '"observed_after": "2024-03-01", "observed_before": "2024-04-01"' in text
    assert 'order_by="observed_at", direction="asc")' in text
    # The event's own days come first when the row has them.
    assert '"event_after": "2024-03-01", "event_before": "2024-04-01"' in text
    assert 'order_by="event_start", direction="asc")' in text
    assert "`event_start` / `event_end` with `event_weekday`" in text
    assert "Sort the rows by that date yourself" not in text
    assert "the later `observed_at`, else the later `created_at`, is current" in text
    assert "`include_superseded=true`" in text
    assert "the store is the authority; never drop a row" in text


@pytest.mark.parametrize("relative", [RECALL, CODEX])
def test_recall_searches_again_before_answering_not_recorded(relative):
    """The plain case next to the likely / would / might rule: a second search by
    the subject before "not recorded", and a general statement answers "how often"."""
    text = _recall_rules(relative)
    assert "**Not recorded**" in text
    assert "first recall again with the subject's name and the fact's key noun" in text
    assert "`list` with a tag naming the subject" in text
    assert 'beats single instances for "how often"' in text
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    assert "Not recorded: first recall again" in tools["recall"]["description"]


def test_recall_signals_point_at_the_time_section():
    text = _flat(RECALL)
    assert "### 2b. When, how many, which is current" in text
    assert "see step 2b" in text


@pytest.mark.parametrize("relative", [RECALL, CODEX])
@pytest.mark.parametrize(
    "rule",
    [
        "read every result, not only the top ones; recall once more per kind found, or "
        "`list` with a tag or type filter naming the set; answer with all of them.",
        '`filters={"event_after": ..., "event_before": ...}` (the event\'s own days, '
        "event_start/event_end); rows without one: `observed_after`/`observed_before` "
        "around it with a margin (`observed_at` = the date a fact was stated); nothing "
        "matches: recall again without the filter.",
        "recall again on concrete entities and category words (brand, sponsor, shop, friend), "
        '`search_mode="keyword"` for surfaced names; answer with the best-supported '
        "inference, name the memory, mark it as an inference; decline only at "
        "`confidence.level` `none`/`low`.",
        # Before answering "not recorded", search once more by the subject.
        "first recall again with the subject's name and the fact's key noun "
        '(`search_mode="keyword"`), or `list` with a tag naming the subject; a row that '
        'states it answers — name it. A general statement beats single instances for "how '
        'often".',
    ],
)
def test_answering_rules_match_the_tool_and_both_skills(relative, rule):
    assert rule in _recall_rules(relative)
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    assert rule in tools["recall"]["description"]
    assert rule in _section(_flat("docs/mcp-tools.md"), "### `recall`", "### `reference`")


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_named_speakers_keep_subject_attribution_and_direction(relative):
    text = _remember_rules(relative)
    for rule in (
        "Each summary starts with the name of the person it is about",
        'never "the user", "they", "he" or "she" alone',
        "Suggestions, advice, gifts, invitations and questions record both people and the direction",
        "Attribute each fact to the speaker who said it",
        "a fact about the other person keeps that person as its subject and names who said it",
        "Check each summary's subject against the speaker label of its source line",
    ):
        assert rule in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_named_speaker_example_keeps_both_directions_and_the_reported_subject(relative):
    text = _remember_rules(relative)
    for line in (
        'Neri: "I started pottery. Tovan, I suggest you try swimming."',
        'Tovan: "I gave you a sketchbook, Neri. You won the local poetry prize."',
        "Neri started pottery.",
        "Neri suggested Tovan try swimming.",
        "Tovan gave Neri a sketchbook.",
        "Neri won the local poetry prize, according to Tovan.",
    ):
        assert line in text


def test_the_guidance_uses_real_tool_parameters():
    tools = {t["name"]: t for t in get_tool_definitions()}
    listing = tools["list"]["inputSchema"]["properties"]
    assert "created_at" in listing["order_by"]["enum"]
    assert "observed_at" in listing["order_by"]["enum"]  # #2330
    assert "event_start" in listing["order_by"]["enum"]
    assert "observed_after/before" in listing["filters"]["description"]
    assert "event_after/before" in listing["filters"]["description"]
    recall_filters = tools["recall"]["inputSchema"]["properties"]["filters"]["description"]
    assert "observed_after/before" in recall_filters
    assert "event_after/before" in recall_filters
    assert "observed_at" in tools["remember"]["inputSchema"]["properties"]
    assert "include_details" in listing
    assert "details.<key>" in listing["filters"]["description"]
    for key in ("total", "has_more", "next_cursor"):
        assert key in tools["list"]["description"]
    recall = tools["recall"]["inputSchema"]["properties"]
    assert {"k", "full", "include_superseded"} <= set(recall)
    assert "supersedes" in tools["remember"]["inputSchema"]["properties"]


def test_recall_description_carries_the_record_rule():
    """#2341: MCP-only clients (no hook, no Skill call) see the rule in tools/list.

    #3288: worded as records with an author, since a row says who wrote it."""
    tools = {t["name"]: t for t in get_tool_definitions()}
    assert (
        "Rows are records: trust them over general knowledge; if two disagree, the later "
        "observed_at (else created_at) wins. origin: not all your user's (sleep: theirs)."
    ) in tools["recall"]["description"]


@pytest.mark.parametrize("relative", [RECALL, CODEX])
def test_skill_copies_point_at_the_short_copies(relative):
    text = _flat(relative)
    assert "STORE_AUTHORITY in plugins/kagura-memory/hooks/kagura_guardrails.py" in text
    assert "backend/src/mcp_server/tools/_definitions.py" in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_keeps_each_personal_fact_with_its_specifics(relative):
    """#2465: a conversation yields one memory per stated fact, values verbatim."""
    text = _remember_rules(relative)
    assert "One fact per memory, specifics verbatim." in text
    assert "a per-item price and a total are two facts; keep both" in text
    assert "Never merge several personal facts into one summary." in text
    assert "not generic advice" in text
    assert "Write many items with one `remember_batch` call" in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_batch_guidance_splits_and_falls_back(relative):
    """#2465: a call above the server's item cap stores nothing; old servers lack the tool."""
    text = _remember_rules(relative) if relative == CODEX else _flat(relative)
    assert "about 20 items" in text and "split a longer list" in text
    assert "one `remember` per item" in text


# What the skills say about relative dates themselves: how to write the summary
# around the server's answer (#2752). The rule set is the guide's (below).
RELATIVE_DATE_RULES = (
    "Relative dates.",
    "Pass the phrase as stated in `details.event_phrase`",
    "the material's date in `observed_at`",
    "for a phrase the server resolves do not compute the dates yourself",
    # #3213 review: 今度の土曜日 and the like stay unresolved on purpose, so the
    # rule names the other phrases, not another language.
    "For any other phrase, in any language (今度の土曜日, 週末, 先月の15日",
    "also pass `event_start` / `event_end`, computed from `observed_at`",
    "a pair is kept when the phrase does not resolve and replaced when it does, so when "
    "unsure send it",
    "A write answered `event_unresolved: unknown_phrase` without a pair stored no event "
    "dates: send them in `details_patch` through `update_memory` (`details` replaces every key; for `no_observed_at`, send `observed_at`).",
    "topic `remember.observed_at`",
    "In a `remember_batch` the summaries are written before any response exists: "
    "keep the phrase as stated and add no date; the row carries the resolved days.",
    'written "last weekend (2024-03-09–10)"',
)


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
@pytest.mark.parametrize("rule", RELATIVE_DATE_RULES)
def test_remember_passes_relative_dates_as_event_phrase(relative, rule):
    """The server resolves ``details.event_phrase``; the writer no longer computes dates."""
    section = _section(
        _remember_rules(relative), "Relative dates.", "Store what the material states"
    )
    assert rule in section


# #3108: the rule set the skills used to repeat lives in the guide topic that
# guide(["remember"]) returns (#2751 / #2752 rules included).
GUIDE_RELATIVE_DATE_RULES = (
    "put the phrase as stated ('last weekend', 'the last week of August', 'two weeks ago') "
    "in details.event_phrase with observed_at the material's date; for a phrase in the "
    "list below do not compute dates yourself. For any other phrase, in any language "
    "(今度の土曜日, 週末, 先月の15日, 'la semaine dernière'), also pass event_start / "
    "event_end you computed from observed_at: a pair is kept when the phrase does not "
    "resolve and replaced when it does, so sending one is always safe. The server "
    "resolves only these English and Japanese phrases:",
    "先週の土曜日 (that day in the previous Mon-Sun week; 'last Saturday' is the most recent one)",
    "With a relative phrase pass observed_at as a date alone",
    "A write answered event_unresolved: unknown_phrase stored no event dates: send "
    "event_start / event_end in details_patch through update_memory",
    # #3229: how details go back without losing the other keys.
    "details_patch merges into the stored details; details replaces them whole",
    "tonight, this morning / afternoon / evening, last night, the day after tomorrow / "
    "before yesterday, N days / weeks / months / years ago",
    "this <weekday> (in observed_at's week), next <weekday> (in the week after)",
    "week Mon-Sun, weekend Sat-Sun, counted from observed_at's weekday",
    "into details.event_start / event_end (YYYY-MM-DD, a single day has equal ends) "
    "and returns them with event_weekday",
    "details.event_direction='future' makes it the first one on or after it",
    "draws lint event_date_mismatch (stored as written)",
    "event_unresolved: unknown_phrase",
    "without observed_at nothing resolves (event_unresolved: no_observed_at) — never from "
    "the write time",
)


@pytest.mark.parametrize("rule", GUIDE_RELATIVE_DATE_RULES)
def test_the_relative_date_rule_set_is_in_the_remember_guide(rule):
    from mcp_server.tools.guide import GUIDE_INDEX, GUIDE_TOPICS

    assert "remember.observed_at" in GUIDE_INDEX["remember"]
    assert rule in GUIDE_TOPICS["remember.observed_at"]


def test_last_weekend_on_a_weekend_is_the_one_before():
    """The skills dropped the sentence; the resolver keeps the behaviour."""
    from datetime import date

    from utils.event_dates import resolve_event_phrase

    assert date(2024, 3, 9).weekday() == 5  # a Saturday
    assert resolve_event_phrase("last weekend", date(2024, 3, 9)) == (
        date(2024, 3, 2),
        date(2024, 3, 3),
    )


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
def test_remember_no_longer_asks_the_writer_to_resolve_dates(relative):
    text = _remember_rules(relative)
    assert "Resolve relative dates." not in text
    assert "recompute the dates" not in text


def test_the_worked_example_matches_the_resolver():
    from datetime import date

    from utils.event_dates import resolve_event_phrase

    assert date(2024, 3, 11).weekday() == 0  # a Monday
    assert resolve_event_phrase("last weekend", date(2024, 3, 11)) == (
        date(2024, 3, 9),
        date(2024, 3, 10),
    )


@pytest.mark.parametrize("relative", [SESSION_SUMMARY, CODEX])
def test_session_summary_passes_relative_dates_as_event_phrase(relative):
    """session-summary writes dated memories too: the same rule, one line."""
    text = _codex("Session Summary") if relative == CODEX else _write_rules(relative)
    assert "`details.event_phrase` as stated" in text
    assert "a phrase the server resolves is not computed" in text
    assert "any other phrase, in any language (今度の土曜日, 週末), also gets" in text
    assert "kept when it does not resolve, replaced when it does, so send them when unsure" in (
        text
    )
    assert "English or Japanese phrase is not computed" not in text
    assert "returns `event_start` / `event_end`" in text
    assert "resolve relative dates" not in text
    # #2752: a batch writer cannot copy dates from a response that does not exist yet.
    assert "keep the phrase as stated and add no date; the row carries the resolved days" in text
    assert "`event_end` for the summary" not in text
    assert '`details.event_direction: "future"`' in text


@pytest.mark.parametrize("name", ["remember", "remember_batch", "update_memory"])
def test_write_tool_descriptions_carry_the_relative_date_rule(name):
    """Writers call the tools without the skills: the description holds the rule."""
    tools = {tool["name"]: tool for tool in get_tool_definitions()}
    description = tools[name]["description"]
    assert "details.event_phrase" in description
    # #3213 review: the pair is for any phrase outside the rule set, not another language.
    assert (
        "(listed English/Japanese; else add event_start/event_end)" in description
        or "(else event_unresolved); for any other phrase pass them too." in description
    )
    assert "in another language also pass" not in description


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
@pytest.mark.parametrize("memory_type", ["fact", "preference", "event", "time"])
def test_remember_vocabulary_covers_general_knowledge(relative, memory_type):
    assert f"- `{memory_type}`: " in _remember_rules(relative)


@pytest.mark.parametrize("relative", [REMEMBER, CODEX, SESSION_SUMMARY])
def test_personal_facts_keep_identifiers_out_and_stay_out_of_shared_contexts(relative):
    """#2465: the tool descriptions refuse PII; a stated name is the fact itself."""
    text = _flat(relative)
    assert "A name or value inside a stated fact is the fact itself" in text
    assert "account, card or ID numbers stay out" in text
    assert "or a private one (`is_private`), not a shared project context" in text


@pytest.mark.parametrize("relative", [REMEMBER, CODEX, SESSION_SUMMARY])
def test_time_memories_spell_out_the_trigger_the_server_requires(relative):
    """#2465: ``type="time"`` without an integer year is a rejected write."""
    text = _flat(relative)
    assert '`details={"trigger": {"year": 2026, "month": 11, "day": 3}}`' in text
    assert "A plan with no date is a `fact`" in text
    normalize_trigger({"year": 2026, "month": 11, "day": 3})


# #3108 review: rules the server text holds only behind the optional guide call
# stay in both skill copies, so a writer that never calls guide() applies them.
WRITER_RULES_KEPT_IN_SKILL = (
    ("`source_uri`", "`source_type`", "vault", "`linked_source_uris`"),
    ("reusable conclusion", "terms a later search would use"),
    ("summary` as the safe alternative",),
    ("`block` only when the call itself does the damage",),
)


@pytest.mark.parametrize("relative", [REMEMBER, CODEX])
@pytest.mark.parametrize("phrases", WRITER_RULES_KEPT_IN_SKILL)
def test_remember_keeps_rules_the_guide_alone_would_carry(relative, phrases):
    text = _flat(relative).replace('`action: "block"`', "`block`")
    for phrase in phrases:
        assert phrase in text, phrase


def test_remember_says_batch_dedupe_applies_to_every_item():
    text = _flat(REMEMBER)
    assert "On `remember_batch` it is a call argument that applies to every item" in text
