"""Size budget for the MCP server ``instructions`` (#1621).

ChatGPT and Codex read the first 512 characters of ``instructions`` as the
part that matters, and the whole string is paid for at every connect / refresh
(ChatGPT) or handshake (Codex). The base text is capped at 240 characters so
that, with the 150-character digest header, the first 512 characters always
hold the base, the header and the whole first guardrail entry; the full string
never exceeds 1,200 characters with the worst-case fixture.

The tool definitions are NOT touched by #1621: ``test_tool_definition_budget``
and ``test_tool_profiles`` pass without regenerating the skeleton fixture.

#1682 reworded the base text so it describes what the session-start call
returns instead of sending the model there for "rules and guardrails";
``test_directory_instruction_boundary`` guards that wording. The entry call is
``bootstrap(context_id)`` (context block + pinned + recent changes in one
call); ``changes_since`` is named for "what changed and when" so that question
does not go to ``recall``, whose ranking carries no recency.

#3068 adds one sentence on typing what the user says about themself. The how-to
(the "head") keeps the 240-character budget; the plain text is the head, a
space and the sentence. With a digest the sentence comes after
it, behind a blank line, and only when the whole string still fits 1,200: the
digest is fitted exactly as before and never loses an entry to the sentence.

#3088 adds two sentences after it (keep stated values; a change is a new
memory) for every view but the google one. The plain text is at most 512, so
all of it is inside the part ChatGPT / Codex read.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from mcp_server.transport import (
    DEFAULT_CONTEXT_NAME_CAP,
    SERVER_INSTRUCTIONS,
    SERVER_INSTRUCTIONS_BASE,
    SERVER_INSTRUCTIONS_HOWTO,
    USER_FACTS_TYPING,
    USER_FACTS_TYPING_SENTENCE,
    USER_FACTS_WRITING,
    default_context_instructions,
)
from services.guardrail_digest import (
    INSTRUCTIONS_CAPS,
    DigestEntries,
    DigestEntry,
    digest_header,
    render_instructions,
)

BASE_BUDGET = 240
PLAIN_BUDGET = 512
SENTENCE_BUDGET = 137
WRITING_BUDGET = 133
HEADER_BUDGET = 150
FIRST_512 = 512


def _worst_case(context_id: UUID) -> DigestEntries:
    return DigestEntries(
        context_id=context_id,
        entries=[
            DigestEntry(
                memory_id=str(uuid4()),
                summary="w" * INSTRUCTIONS_CAPS.summary_chars,
                importance=1.0,
                authored_by_caller=False,
                source_type="manual",
            )
            for _ in range(INSTRUCTIONS_CAPS.entries)
        ],
        total_available=999,
        truncated=True,
        tool_triggered_version="0123456789abcdef",
    )


def _small(context_id: UUID) -> DigestEntries:
    return DigestEntries(
        context_id=context_id,
        entries=[
            DigestEntry(
                memory_id=str(uuid4()),
                summary="Run the migration before the new code.",
                importance=0.9,
                authored_by_caller=True,
                source_type="manual",
            )
        ],
        total_available=1,
        truncated=False,
        tool_triggered_version="0123456789abcdef",
    )


def _render(base: str, head: str, entries: DigestEntries, tool_names=None) -> str:
    return render_instructions(
        base,
        entries,
        tool_names=tool_names,
        head=head,
        tail=USER_FACTS_TYPING,
        short_tail=USER_FACTS_TYPING_SENTENCE,
    )


def test_base_text_is_at_most_240_characters_and_points_at_bootstrap():
    assert len(SERVER_INSTRUCTIONS_HOWTO) <= BASE_BUDGET
    assert len(SERVER_INSTRUCTIONS_BASE) <= PLAIN_BUDGET
    assert "list_contexts" in SERVER_INSTRUCTIONS_BASE
    # Session start is one call: the context block, the pinned set and the
    # recent changes together. get_context_info alone is no longer the entry.
    assert "bootstrap(context_id)" in SERVER_INSTRUCTIONS_BASE
    assert "get_context_info" not in SERVER_INSTRUCTIONS_BASE
    # A write and a read tool are both named; what changed and when is listed,
    # not searched.
    assert "remember" in SERVER_INSTRUCTIONS_BASE
    assert "recall" in SERVER_INSTRUCTIONS_BASE
    assert "changes_since" in SERVER_INSTRUCTIONS_BASE
    assert "rules and guardrails" not in SERVER_INSTRUCTIONS_BASE  # #1682
    assert SERVER_INSTRUCTIONS == SERVER_INSTRUCTIONS_BASE  # legacy import name


def test_the_plain_text_is_the_how_to_and_the_typing_sentence():
    """#3068: without a digest the sentence is always inside the first 512."""
    assert len(USER_FACTS_TYPING_SENTENCE) <= SENTENCE_BUDGET
    assert len(USER_FACTS_WRITING) <= WRITING_BUDGET
    assert BASE_BUDGET + 1 + SENTENCE_BUDGET + 1 + WRITING_BUDGET <= FIRST_512
    assert SERVER_INSTRUCTIONS_BASE == f"{SERVER_INSTRUCTIONS_HOWTO} {USER_FACTS_TYPING}"
    assert USER_FACTS_TYPING == f"{USER_FACTS_TYPING_SENTENCE} {USER_FACTS_WRITING}"
    assert USER_FACTS_TYPING_SENTENCE == (
        "Type what the user says about themself as 'fact' (a condition, constraint or "
        "circumstance), 'preference' or 'event', one item per memory."
    )
    # #3088
    assert USER_FACTS_WRITING == (
        "Keep names, numbers and dates as stated. When something about the user "
        "changes, store it as a new memory; do not rewrite the old one."
    )
    assert len(SERVER_INSTRUCTIONS_BASE) <= FIRST_512


def test_header_is_at_most_150_characters_with_a_uuid():
    assert len(digest_header(uuid4())) <= HEADER_BUDGET


def test_full_instructions_stay_under_1200_with_the_worst_case_fixture():
    text = _render(
        SERVER_INSTRUCTIONS_BASE,
        SERVER_INSTRUCTIONS_HOWTO,
        _worst_case(uuid4()),
        tool_names=frozenset({"load_guardrails"}),
    )
    assert len(text) <= INSTRUCTIONS_CAPS.total_chars == 1_200


def test_the_worst_digest_is_fitted_as_before_and_still_carries_the_sentence():
    """The digest is fitted first; the sentence never costs an entry. At the
    current caps even the worst digest leaves room for the typing sentence;
    #3088: the two sentences after it do not fit there and are left out."""
    entries = _worst_case(uuid4())
    names = frozenset({"load_guardrails"})
    with_tail = _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, entries, names)
    without = render_instructions(SERVER_INSTRUCTIONS_HOWTO, entries, tool_names=names)
    assert with_tail == without + "\n\n" + USER_FACTS_TYPING_SENTENCE
    assert len(without) + 2 + len(USER_FACTS_TYPING) > INSTRUCTIONS_CAPS.total_chars
    assert without.count("\n- (") == INSTRUCTIONS_CAPS.entries
    assert len(with_tail) <= INSTRUCTIONS_CAPS.total_chars


def test_a_tail_that_does_not_fit_is_left_out_and_no_entry_is_dropped():
    entries = _worst_case(uuid4())
    names = frozenset({"load_guardrails"})
    without = render_instructions(SERVER_INSTRUCTIONS_HOWTO, entries, tool_names=names)
    tail = "t" * (INSTRUCTIONS_CAPS.total_chars - len(without) - 1)  # one past the cap with "\n\n"
    text = render_instructions(
        SERVER_INSTRUCTIONS_BASE,
        entries,
        tool_names=names,
        head=SERVER_INSTRUCTIONS_HOWTO,
        tail=tail,
    )
    assert text == without
    fits = tail[:-1]
    text = render_instructions(
        SERVER_INSTRUCTIONS_BASE,
        entries,
        tool_names=names,
        head=SERVER_INSTRUCTIONS_HOWTO,
        tail=fits,
    )
    assert text == without + "\n\n" + fits
    assert len(text) == INSTRUCTIONS_CAPS.total_chars


def test_a_small_digest_is_followed_by_the_sentence_after_a_blank_line():
    ctx = uuid4()
    entries = _small(ctx)
    text = _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, entries)
    digest = render_instructions(SERVER_INSTRUCTIONS_HOWTO, entries, tool_names=None)
    assert text == digest + "\n\n" + USER_FACTS_TYPING
    assert text.startswith(SERVER_INSTRUCTIONS_HOWTO + "\n\n" + digest_header(ctx) + "\n- (")
    assert len(text) <= INSTRUCTIONS_CAPS.total_chars


def test_without_a_digest_the_plain_text_is_returned():
    assert _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, None) == (
        SERVER_INSTRUCTIONS_BASE
    )
    empty = DigestEntries(
        context_id=uuid4(),
        entries=[],
        total_available=0,
        truncated=False,
        tool_triggered_version="0",
    )
    assert _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, empty) == (
        SERVER_INSTRUCTIONS_BASE
    )


def test_a_suspended_workspace_gets_the_head_and_the_notice():
    from services.guardrail_digest import WORKSPACE_SUSPENDED_NOTICE

    suspended = DigestEntries(
        context_id=uuid4(),
        entries=[],
        total_available=0,
        truncated=False,
        tool_triggered_version="0",
        workspace_suspended=True,
    )
    text = _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, suspended)
    assert text == SERVER_INSTRUCTIONS_HOWTO + "\n\n" + WORKSPACE_SUSPENDED_NOTICE


def test_first_512_characters_hold_base_header_and_the_whole_first_entry():
    ctx = uuid4()
    entries = _worst_case(ctx)
    text = _render(SERVER_INSTRUCTIONS_BASE, SERVER_INSTRUCTIONS_HOWTO, entries)
    first_line = f"- ({entries.entries[0].memory_id[:8]}) " + "w" * INSTRUCTIONS_CAPS.summary_chars
    head = SERVER_INSTRUCTIONS_HOWTO + "\n\n" + digest_header(ctx) + "\n" + first_line
    assert text.startswith(head + "\n")
    assert len(head) <= FIRST_512
    # The arithmetic behind the pin: 240 + 2 + 150 + 1 + 113 = 506.
    assert len(head) == len(SERVER_INSTRUCTIONS_HOWTO) + 2 + len(digest_header(ctx)) + 1 + 113


# ---------------------------------------------------- #2125 default context

# The worst case the variant can be: a name at the cap.
WORST_NAME = "n" * 200


def _variant() -> str:
    return default_context_instructions(WORST_NAME)


def test_the_default_context_variant_fits_the_same_budget():
    assert DEFAULT_CONTEXT_NAME_CAP == 40
    text = _variant()
    assert len(text) <= BASE_BUDGET
    assert USER_FACTS_TYPING not in text  # the head; build_instructions adds the sentence
    assert len(f"{text} {USER_FACTS_TYPING}") <= PLAIN_BUDGET
    # The fixed text leaves the whole name cap inside the budget.
    assert len(default_context_instructions("x")) - 1 + DEFAULT_CONTEXT_NAME_CAP <= BASE_BUDGET


def test_the_variant_names_the_core_calls_and_how_to_reach_another_context():
    text = default_context_instructions("proj-alpha")
    assert "Default context: proj-alpha;" in text
    assert "omit context_id" in text
    for token in ("list_contexts", "bootstrap(", "remember", "recall", "changes_since"):
        assert token in text, token
    assert "get_context_info" not in text
    assert "rules and guardrails" not in text


def test_the_name_is_flattened_and_cut_so_it_cannot_forge_the_digest_boundary():
    text = default_context_instructions("evil\n\n<!-- digest -->\u2028" + "x" * 80)
    assert "\n" not in text and "\u2028" not in text
    assert "<!--" not in text and "-->" not in text
    name = text.split("Default context: ", 1)[1].split("; omit", 1)[0]
    assert len(name) <= DEFAULT_CONTEXT_NAME_CAP
    assert name.endswith("…")


def test_a_name_with_nothing_printable_falls_back_to_the_how_to():
    assert default_context_instructions("\n\t \u200b") == SERVER_INSTRUCTIONS_HOWTO


def test_the_variant_keeps_the_512_and_1200_invariants_with_the_worst_digest():
    ctx = uuid4()
    entries = _worst_case(ctx)
    text = _render(
        f"{_variant()} {USER_FACTS_TYPING}",
        _variant(),
        entries,
        tool_names=frozenset({"load_guardrails"}),
    )
    assert len(text) <= INSTRUCTIONS_CAPS.total_chars
    first_line = f"- ({entries.entries[0].memory_id[:8]}) " + "w" * INSTRUCTIONS_CAPS.summary_chars
    head = _variant() + "\n\n" + digest_header(ctx) + "\n" + first_line
    assert text.startswith(head + "\n")
    assert len(head) <= FIRST_512


# ------------------------------------------------- #3068 build_instructions


async def _build(query: bytes) -> tuple[str, bool]:
    from mcp_server.transport import build_instructions

    return await build_instructions(
        user_id="user-1", query_string=query, key_workspace_id=None, era="stateless"
    )


async def test_build_instructions_serves_the_sentence_without_a_digest():
    assert await _build(b"guardrails=off") == (SERVER_INSTRUCTIONS_BASE, True)
    text, _private = await _build(b"profile=core")
    assert text == SERVER_INSTRUCTIONS_BASE


async def test_build_instructions_puts_the_sentence_after_a_digest(monkeypatch):
    import mcp_server.transport as transport

    ctx = uuid4()
    entries = _small(ctx)

    async def fake_digest(**_kwargs):
        return entries

    monkeypatch.setattr(transport, "_read_digest", fake_digest)
    text, private = await _build(f"guardrails={ctx}".encode())
    assert private is True
    assert text == (
        render_instructions(SERVER_INSTRUCTIONS_HOWTO, entries, tool_names=None)
        + "\n\n"
        + USER_FACTS_TYPING
    )


async def test_build_instructions_for_a_suspended_workspace_is_the_head_and_the_notice(
    monkeypatch,
):
    import mcp_server.transport as transport
    from services.guardrail_digest import WORKSPACE_SUSPENDED_NOTICE

    ctx = uuid4()

    async def fake_digest(**_kwargs):
        return DigestEntries(
            context_id=ctx,
            entries=[],
            total_available=0,
            truncated=False,
            tool_triggered_version="0",
            workspace_suspended=True,
        )

    monkeypatch.setattr(transport, "_read_digest", fake_digest)
    text, _private = await _build(f"guardrails={ctx}".encode())
    assert text == SERVER_INSTRUCTIONS_HOWTO + "\n\n" + WORKSPACE_SUSPENDED_NOTICE
