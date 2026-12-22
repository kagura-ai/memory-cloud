"""Tag folding for drift-tolerant reads (Issue #1503).

Tag filters are exact-match, so a writer-side spelling drift silently empties or
thins a reader's results with no signal that near-miss tags exist. This module
defines the two relations the read path uses:

* :func:`normalize_tag` — the MECHANICAL fold: NFKC, case, hiragana to
  katakana, separators, one word-final ``ー`` after katakana, and a simple
  plural. ``Dev_Environment``, ``dev-environment`` and ``dev environment`` are
  the same tag written three ways, as are ``ろぐ`` / ``ログ`` and ``サーバー`` /
  ``サーバ`` (#2028); folding them is safe because no author means them
  differently.
* :func:`is_near_duplicate` — the ADVISORY relation, deliberately looser and
  never used to widen a filter. It powers ``tag_suggestions``: a hint that a
  similar tag exists, which the caller decides what to do with.

The split matters. The issue's motivating example is ``dev-env`` vs
``dev-environment`` — an ABBREVIATION, which no case/separator/plural fold and
no edit-distance-2 threshold will ever unify (they differ by 7 edits). Silently
matching it would mean guessing at authorial intent. So abbreviations surface as
a suggestion, and only mechanical variants actually widen the filter.

The WRITE path (``tags_normalize`` on ``remember``, #1853) replaces a tag
instead of widening a filter, so it uses the stricter
:func:`is_mechanical_variant`: the same fold AND the same numbers (#1871).

A further predicate, :func:`is_specialisation`, is used by the WRITE lint only
(#1617). ``session-cookie`` is a near-duplicate of ``session`` by the prefix
rule, and on the read path that is useful — for a zero-result filter on
``session`` the stored sub-topic is the actionable answer. On the write path
the same relation is a false claim: the hint says the new tag is a misspelling,
and replacing ``session-cookie`` with ``session`` discards information. So the
lint subtracts specialisations from the near-duplicate matches; the read path
does not.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

from utils.resource_field_filter import RESOURCE_FIELDS_FILTER_KEY, RESOURCE_SCOPE_FILTER_KEY
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

# Separator characters an author might use interchangeably inside one tag.
_SEPARATORS = re.compile(r"[\s_\-./]+")

# Minimum length before the prefix/containment heuristic is allowed to fire, so
# short tags ("ci", "db", "go") do not suggest every tag that starts with them.
_MIN_AFFIX_LEN = 4

# Bound on edit distance for the typo heuristic, and the length below which even
# one edit is too loose to be a useful suggestion.
_MAX_EDIT_DISTANCE = 2
_MIN_EDIT_LEN = 5

# A maximal run of digits, masked to one placeholder to compare two tags as
# members of a numbered series (#1608).
_DIGIT_RUN = re.compile(r"\d+")

# Characters that end one segment of a compound tag and start the next
# (#1617). This is NOT ``_SEPARATORS``: ``:`` and ``#`` are added, because
# ``category:auth`` and ``some-repo#62`` are compounds too, and ``.`` is left
# out, because a dotted name is one identifier written with a dot — ``node`` /
# ``node.js``, ``next`` / ``next.js``, ``socket`` / ``socket.io`` are the same
# thing written two ways and must keep hinting, and ``v0.73`` / ``v0.73.0``
# stays related with no special case. Splitting on ``.`` would silence all
# four.
_SEGMENT_BOUNDARY = re.compile(r"[\s_\-/:#]+")


def normalize_tag(tag: str) -> str:
    """Fold a tag to its mechanical-variant-insensitive form.

    Applies, in order: NFKC (so full-width and half-width Latin fold together,
    matching how ``utils.text.normalize_for_search`` treats searchable text),
    case folding, hiragana to katakana (:func:`_to_katakana`, #2028),
    separator removal, the word-final long-vowel drop
    (:func:`_drop_long_vowel`, #2028), and a conservative plural strip.

    Args:
        tag: Raw tag string.

    Returns:
        The folded form. Two tags with the same folded form are the same tag
        written differently; an empty string means the tag carried no folding
        signal (e.g. it was only punctuation) and must not be matched on.

    Example:
        >>> normalize_tag("Dev-Environment") == normalize_tag("dev_environment")
        True
        >>> normalize_tag("troubleshooting") == normalize_tag("Troubleshooting")
        True
        >>> normalize_tag("dev-env") == normalize_tag("dev-environment")
        False
        >>> normalize_tag("ろぐ") == normalize_tag("ログ")
        True
        >>> normalize_tag("サーバー") == normalize_tag("サーバ")
        True
    """
    return _drop_long_vowel(_fold_before_long_vowel(tag))


# Internal recall filter key carrying tag_filter_groups' (tags_match='all') or
# tag_filter_groups_any's (#2096) result to the store builders
# (``db.qdrant.widened_tag_groups``); recall strips a caller's (#2071).
TAG_GROUPS_FILTER_KEY = "_tag_groups"
# Filter keys recall sets for itself and never takes from a caller: the tag
# groups above, the user facts arm (#3068, ``utils.user_facts_arm``), the
# public search's resource field filter (#3261) and the public reads' resource
# scope (both ``utils.resource_field_filter``).
INTERNAL_RECALL_FILTER_KEYS: frozenset[str] = frozenset(
    {
        TAG_GROUPS_FILTER_KEY,
        USER_FACTS_ARM_FILTER_KEY,
        RESOURCE_FIELDS_FILTER_KEY,
        RESOURCE_SCOPE_FILTER_KEY,
    }
)
# The stores match at most this many tags (db.qdrant._MAX_FILTER_TAGS), so later
# requested tags are not grouped: that also bounds the pairwise number check.
MAX_TAG_GROUPS = 50


def tag_filter_groups(requested: Sequence[str], expanded: Sequence[str]) -> list[list[str]]:
    """One group per requested tag of a widened filter (#2058, #2071).

    The ``tags_normalize`` read widens a filter to every stored spelling with
    the same :func:`normalize_tag` fold as a requested tag
    (``services.tag_resolution.expand_tag_filter``). Under ``tags_match='all'``
    each requested tag must be present in one of its spellings; requiring every
    spelling would make the tolerant filter narrower than the exact one.

    A group holds the requested tag and the spellings the widening added with
    its fold. Two requested tags that fold together but carry different numbers
    (``v0.11.0`` / ``v0.1.10``, :func:`is_mechanical_variant` false) are two
    identifiers and stay two required tags: neither joins the other's group,
    and an added spelling joins only the one whose numbers it shares
    (``V0.11.0`` counts for ``v0.11.0``), so no single spelling satisfies both.
    Requested tags that are one tag written twice (``Deploy`` / ``deploy``)
    form one group.

    Args:
        requested: The tags the caller filtered on, in filter order.
        expanded: ``expand_tag_filter``'s widened list (requested + added).

    Returns:
        One list per distinct requested tag (the first ``MAX_TAG_GROUPS``), in
        filter order, each starting with that tag. A tag with an empty fold
        (only punctuation) gains nothing.

    Example:
        >>> tag_filter_groups(["ログ", "デプロイ"], ["ログ", "デプロイ", "ろぐ"])
        [['ログ', 'ろぐ'], ['デプロイ']]
    """
    listed = list(dict.fromkeys(requested))[:MAX_TAG_GROUPS]
    listed_by_fold: dict[str, list[str]] = {}
    for tag in listed:
        folded = normalize_tag(tag)
        if folded:
            listed_by_fold.setdefault(folded, []).append(tag)
    added_by_fold: dict[str, list[str]] = {}
    for tag in dict.fromkeys(expanded):
        folded = normalize_tag(tag)
        if folded in listed_by_fold and tag not in listed_by_fold[folded]:
            added_by_fold.setdefault(folded, []).append(tag)

    groups: list[list[str]] = []
    emitted: set[frozenset[str]] = set()
    for tag in listed:
        folded = normalize_tag(tag)
        if not folded:
            group = [tag]
        else:
            peers = listed_by_fold[folded]
            same = [p for p in peers if p != tag and is_mechanical_variant(tag, p)]
            added = added_by_fold.get(folded, [])
            if len(same) + 1 < len(peers):  # another identifier shares the fold
                added = [s for s in added if is_mechanical_variant(tag, s)]
            group = [tag, *same, *added]
        key = frozenset(group)
        if key not in emitted:
            emitted.add(key)
            groups.append(group)
    return groups


def tag_filter_groups_any(
    requested: Sequence[str], added_by_tag: Mapping[str, Sequence[str]]
) -> list[list[str]]:
    """One group per requested tag of a widened ``tags_match='any'`` filter (#2096).

    The store builders cut a flat tag list to 50 entries, so the spellings the
    widening interleaves pushed later requested tags out and tolerance matched
    fewer tags than the exact filter. The builders OR the union of these groups
    instead, capped by group: a kept requested tag keeps every spelling the
    widening gave it.

    The groups are the widening's own (``expand_tag_filter``'s
    ``added_by_tag``), not a re-fold: a requested tag past the cap never joins
    an earlier tag's group, and a group holds at most the tag plus its
    ``MAX_EXPANSION_PER_TAG`` spellings.

    Args:
        requested: The tags the caller filtered on, in filter order.
        added_by_tag: ``expand_tag_filter``'s map of requested tag to the
            spellings it gained.

    Returns:
        One list per distinct requested tag (the first ``MAX_TAG_GROUPS``), in
        filter order, each starting with that tag.

    Example:
        >>> tag_filter_groups_any(["ログ", "デプロイ"], {"ログ": ["ろぐ"]})
        [['ログ', 'ろぐ'], ['デプロイ']]
    """
    listed = list(dict.fromkeys(requested))[:MAX_TAG_GROUPS]
    return [[tag, *added_by_tag.get(tag, ())] for tag in listed]


def _fold_before_long_vowel(tag: str) -> str:
    """Every step of :func:`normalize_tag` except the long-vowel drop.

    The drop commutes with the plural strip (a tag ending in ``ー`` has no
    plural ``s``, and dropping the mark leaves a katakana letter), so
    :func:`_segments` can fold every segment with this and drop the mark on its
    final segment only.
    """
    folded = _to_katakana(unicodedata.normalize("NFKC", tag).strip().casefold())
    folded = _SEPARATORS.sub("", folded)
    return _strip_plural(folded)


# Hiragana U+3041-U+3096 and the iteration marks ゝ ゞ (U+309D-U+309E) sit
# exactly 0x60 below their katakana counterparts.
_HIRAGANA_TO_KATAKANA = {code: code + 0x60 for code in (*range(0x3041, 0x3097), 0x309D, 0x309E)}

# The long-vowel mark, and the katakana LETTERS (ァ-ヺ) a droppable mark must
# follow. The rest of the katakana block (゠ ・ ー ヽ ヾ ヿ) is not a letter, so
# a doubled ``ーー`` or a mark after ``・`` is left alone.
_LONG_VOWEL_MARK = "\u30fc"
_KATAKANA_LETTER_FIRST, _KATAKANA_LETTER_LAST = "\u30a1", "\u30fa"

# Shortest final katakana word whose trailing mark may be dropped: below this
# (``ゲー`` / ``ゲ``) a dropped mark cannot be told from a different word. It
# counts characters, not morae, so a small kana counts as one: ``ヴァー``,
# ``ジャー``, ``ティー`` and ``チャー`` are 3 characters and fold.
_MIN_LONG_VOWEL_LEN = 3


def _to_katakana(folded: str) -> str:
    """Map hiragana (and ゝ ゞ) to katakana: ``ろぐ`` / ``ログ``, ``いすゞ`` / ``イスヾ`` (#2028)."""
    return folded.translate(_HIRAGANA_TO_KATAKANA)


def _is_katakana_letter(char: str) -> bool:
    return _KATAKANA_LETTER_FIRST <= char <= _KATAKANA_LETTER_LAST


def _drop_long_vowel(folded: str) -> str:
    """Drop ONE word-final ``ー`` after a katakana letter (#2028).

    ``サーバー`` / ``サーバ`` and ``ユーザー`` / ``ユーザ`` are the JIS Z 8301
    spelling split. Runs after separator removal, so a separator cannot hide
    the mark (``サーバー-``) or shorten the word (``-ゲー``). The length guard
    is on the FINAL katakana word — the trailing run of katakana letters and
    marks, starting at a letter — not the whole tag, so ``category:ゲー``
    keeps its mark while ``category:サーバー`` loses it, and a leading mark
    does not count (``ーサー`` keeps its mark). Small kana count as one
    character (``ティー`` / ``ティ`` fold). At most one mark is ever dropped, and only
    after a letter: ``サーバーー`` is left as written, which keeps the fold
    idempotent.

    Character-level, with no dictionary, so deliberately narrow: a
    word-internal mark (``データーベース`` / ``データベース``), okurigana
    (``引越し`` / ``引っ越し``) and kanji vs reading (``障害`` / ``しょうがい``,
    a homophone hazard) are NOT folded. The accepted price is a 3-character
    word that differs from a real 2-letter word only by its mark (``スキー`` /
    ``スキ``).
    """
    if not folded.endswith(_LONG_VOWEL_MARK) or len(folded) < 2:
        return folded
    if not _is_katakana_letter(folded[-2]):
        return folded
    start = len(folded)
    while start > 0 and (
        folded[start - 1] == _LONG_VOWEL_MARK or _is_katakana_letter(folded[start - 1])
    ):
        start -= 1
    word = folded[start:].lstrip(_LONG_VOWEL_MARK)  # the word starts at a letter
    return folded[:-1] if len(word) >= _MIN_LONG_VOWEL_LEN else folded


# Two-letter endings that are almost never an English plural, so stripping the
# trailing ``s`` would truncate a real word rather than singularise it:
# redis -> redi, status -> statu, chaos -> chao, alias -> alia, class -> clas.
# ``es`` is deliberately ABSENT — it is a genuine plural ending (issues, boxes)
# and excluding it would stop those folding at all.
_NON_PLURAL_ENDINGS = ("ss", "is", "us", "os", "as")

# Tags whose ending is indistinguishable from a plural by any rule (``https``
# looks exactly like ``apps``), but which are common enough that the mangled
# stem collides with a real tag — ``https`` folding to ``http`` would merge two
# tags an author kept distinct. Kept deliberately tiny: an over-strip only does
# harm when the stem is itself a real tag in the same context, so this is not a
# list of every non-plural word ending in s.
_NEVER_PLURAL = frozenset({"https"})


def _strip_plural(folded: str) -> str:
    """Strip a trailing English plural, conservatively.

    Only ``-ies -> -y`` and a bare trailing ``-s`` are folded, never on a stem
    short enough that the result would collide with unrelated tags, and never
    when the word ends in one of ``_NON_PLURAL_ENDINGS``.

    This is deliberately under-inclusive. A missed plural costs one unmatched
    spelling; an over-strip silently merges two tags an author kept distinct,
    and ``expand_tag_filter`` groups the whole vocabulary by this fold — so a
    wrong merge widens a real filter. Non-Latin tags are unaffected because they
    do not end in ``s``.
    """
    if len(folded) > 4 and folded.endswith("ies"):
        return folded[:-3] + "y"
    if (
        len(folded) > 3
        and folded.endswith("s")
        and folded not in _NEVER_PLURAL
        and not folded.endswith(_NON_PLURAL_ENDINGS)
    ):
        return folded[:-1]
    return folded


def _edit_distance_within(a: str, b: str, limit: int) -> bool:
    """True when Levenshtein(a, b) <= limit. Bounded, so it exits early."""
    if abs(len(a) - len(b)) > limit:
        return False
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (ca != cb),
                )
            )
        if min(current) > limit:
            return False
        previous = current
    return previous[-1] <= limit


def _digit_skeleton(tag: str) -> str:
    """Fold a tag with every run of digits masked to a single placeholder.

    The mask runs BEFORE :func:`normalize_tag` drops separators, so the number
    of numeric fields survives: ``v0.73.0`` is ``v000`` and ``v0.7`` is ``v00``.
    Masking the folded form instead would merge ``0.73.0`` into one run and call
    those two the same series. NFKC comes first so superscript and circled
    digits, which the regex digit class does not match, are masked like ASCII
    ones (full-width digits match it either way).
    """
    return normalize_tag(_DIGIT_RUN.sub("0", unicodedata.normalize("NFKC", tag)))


def _raw_digit_runs(tag: str) -> list[str]:
    """The tag's maximal digit runs as written, in order.

    Taken after NFKC (so full-width, superscript and circled digits count as
    the ASCII digit they fold to) and BEFORE separator removal, which is what
    keeps ``0.11.0`` (``0``, ``11``, ``0``) apart from ``0.1.10``.
    """
    return _DIGIT_RUN.findall(unicodedata.normalize("NFKC", tag))


def _digit_runs(tag: str) -> list[str]:
    """The tag's numbers with zero padding dropped, so ``07`` and ``7`` compare equal.

    Compared as strings rather than ``int``: a tag is caller-controlled and
    ``int()`` refuses a run longer than the interpreter's digit limit.
    """
    return [run.lstrip("0") for run in _raw_digit_runs(tag)]


def is_mechanical_variant(a: str, b: str) -> bool:
    """Whether two tags are ONE tag written two ways, safely enough to store one as the other.

    The write-side relation (#1871). :func:`normalize_tag` removes separators,
    so on tags that carry numbers it is not injective: ``v0.11.0`` and
    ``v0.1.10`` both fold to ``v0110``, ``pr-123`` and ``pr-1-23`` to ``pr123``.
    Widening a read filter by that fold only returns more; replacing a tag on
    write files the memory under another release, PR or date. So this
    predicate asks for the same fold AND the same digit runs, in order, as
    written (:func:`_raw_digit_runs`): a separator may be added, dropped or
    swapped anywhere except where it would split or join a number.

    The runs are compared raw, not zero-stripped like :func:`_digit_runs`:
    ``v0.01`` and ``v00.1`` share a fold and their stripped runs, and are still
    two identifiers. (``sprint-07`` / ``sprint-7`` never get here — their folds
    differ.)

    Args:
        a: One tag, as written.
        b: The other tag, as written.

    Returns:
        True if the tags share a non-empty fold and the same numbers. Symmetric.

    Example:
        >>> is_mechanical_variant("Dev_Environment", "dev-environment")
        True
        >>> is_mechanical_variant("V0.94.0", "v0.94.0")
        True
        >>> is_mechanical_variant("v0.11.0", "v0.1.10")
        False
    """
    folded = normalize_tag(a)
    if not folded or folded != normalize_tag(b):
        return False
    return _raw_digit_runs(a) == _raw_digit_runs(b)


def mechanical_variant_key(tag: str) -> tuple[str, tuple[str, ...]] | None:
    """A hashable key two tags share exactly when :func:`is_mechanical_variant` holds.

    Lets a caller bucket many tags in one pass instead of comparing every pair.

    Args:
        tag: A tag, as written.

    Returns:
        ``(fold, digit runs)``, or ``None`` for an empty fold (such a tag is
        nobody's variant, not even its own).
    """
    folded = normalize_tag(tag)
    return (folded, tuple(_raw_digit_runs(tag))) if folded else None


def is_near_duplicate(requested: str, candidate: str) -> bool:
    """Whether ``candidate`` is worth SUGGESTING for a ``requested`` tag.

    Advisory only — never used to widen a filter, because each rule below can
    relate tags an author meant to keep distinct.

    Fires when the folded forms are:

    * equal — a pure mechanical variant (also matched by the filter widening);
    * one an affix of the other, both at least 4 chars — catches the
      abbreviation case (``dev-env`` / ``dev-environment``) that no distance
      threshold reaches;
    * within 2 edits, both at least 5 chars — catches typos.

    Never fires for two members of the same NUMBERED SERIES (#1608): folded
    forms that differ while their digit skeletons (:func:`_digit_skeleton`) are
    equal, i.e. the tags differ only in the values of their numbers.
    ``issue:#1599`` is not a misspelling of ``issue:#179``, nor ``v0.73.0`` of
    ``v0.69.0``, nor one ``session-<date>`` of another — yet all sit within 2
    edits or share a prefix, so workspaces that tag by issue, version or date
    would get a hint on almost every write. A pair whose letters or number of
    numeric fields differ is not a series and goes through the rules above
    unchanged (``isue:#1599`` / ``issue:#1599``, ``oauth`` / ``oauth2``,
    ``v0.73`` / ``v0.73.0``). Neither is a pair whose numbers are equal in value
    and differ only in zero padding (``sprint-07`` / ``sprint-7``,
    :func:`_digit_runs`): that is one identifier written two ways, which the
    fold does not unify, so it stays a suggestion.

    Args:
        requested: The tag the caller filtered on.
        candidate: A tag that exists in the context's vocabulary.

    Returns:
        True if the pair should be surfaced as a suggestion.
    """
    a, b = normalize_tag(requested), normalize_tag(candidate)
    if not a or not b or a == b:
        return bool(a) and a == b
    # Equal skeletons need a digit on both sides, so the search is only a fast
    # path that keeps the extra fold off the (far more common) unnumbered pairs.
    if (
        _DIGIT_RUN.search(a)
        and _DIGIT_RUN.search(b)
        and _digit_skeleton(requested) == _digit_skeleton(candidate)
        and _digit_runs(requested) != _digit_runs(candidate)
    ):
        return False
    if len(a) >= _MIN_AFFIX_LEN and len(b) >= _MIN_AFFIX_LEN:
        # Prefix only. A shared SUFFIX is far weaker evidence of abbreviation and
        # relates plainly unrelated tags (test/latest, prod/reprod, auth/oauth),
        # and noisy suggestions are how an agent learns to ignore the field.
        # The case this rule exists for — dev-env / dev-environment — is a prefix.
        if a.startswith(b) or b.startswith(a):
            return True
    if len(a) >= _MIN_EDIT_LEN and len(b) >= _MIN_EDIT_LEN:
        return _edit_distance_within(a, b, _MAX_EDIT_DISTANCE)
    return False


def _segments(tag: str) -> list[str]:
    """The tag's segments, each folded like :func:`normalize_tag`.

    NFKC runs first so full-width separators (``－``, ``：``) split like ASCII
    ones. Folding per segment (rather than splitting the folded whole, which
    has no separators left) is what makes ``sessions`` the generic of
    ``session-cookie`` and ``NEXT_PUBLIC`` the generic of ``next-public-plan``.
    A segment whose fold is empty (``session-.-cookie``) carries no signal and
    is dropped, so it can neither match nor break a match.

    The word-final ``ー`` drop (#2028) applies to the LAST non-empty segment
    only, as it does in the whole fold: ``サーバー-ログ`` is
    ``["サーバー", "ログ"]`` (its whole fold keeps the inner mark too) and
    ``ログ-サーバー`` is ``["ログ", "サーバ"]``. So ``サーバー-ログ`` /
    ``サーバ-ログ`` are two tags here as in :func:`normalize_tag` — a
    near-duplicate hint, never a variant or a specialisation.
    """
    pieces = _SEGMENT_BOUNDARY.split(unicodedata.normalize("NFKC", tag))
    segments = [folded for folded in map(_fold_before_long_vowel, pieces) if folded]
    if segments:
        segments[-1] = _drop_long_vowel(segments[-1])
    return segments


def is_specialisation(a: str, b: str) -> bool:
    """Whether one tag is a sub-topic of the other, i.e. a compound built on it.

    True when the segments of one tag are a PROPER whole-segment prefix of the
    other's: ``session-cookie`` / ``session``, ``cache-layer-redis`` /
    ``cache-layer``, ``some-repo#62`` / ``some-repo``. Such a pair is a topic
    and a sub-topic, which an author means differently — not two spellings of
    one tag — so the write lint must not call it a near-duplicate. Symmetric,
    pure, and reads no vocabulary.

    The boundary is the whole signal. :func:`is_near_duplicate` compares FOLDED
    forms, from which :func:`normalize_tag` has already removed the separators,
    so ``sessioncookie.startswith("session")`` is indistinguishable from
    ``devenvironment.startswith("devenv")``. Splitting before folding restores
    it: ``dev-env`` / ``dev-environment`` (``env`` != ``environment``),
    ``deploy-check`` / ``deploy-checklist`` and every single-segment pair
    (``oauth`` / ``oauth2``, ``kube`` / ``kubernetes``) are NOT specialisations,
    so the abbreviation case the prefix rule exists for survives. The accepted
    price is that a respelling which happens to end on a boundary — ``auth`` /
    ``auth-n``, ``front`` / ``front-end``, ``python`` / ``python-3`` — goes
    silent too: it is structurally identical to ``java`` / ``java-script``,
    which must be. The unseparated spellings (``authn``, ``frontend``,
    ``python3``) still hint.

    Never true when the whole folds are equal: ``deploy`` / ``deploy-s`` and
    ``session`` / ``session-`` are mechanical variants and stay flagged, even
    though the second has an extra segment. Checked first, before segmenting.

    Never true for two PRECISIONS of one numeric identifier: when the shorter
    tag's LAST segment ends in a digit and every extra segment is all digits
    (``session-2026-09`` / ``session-2026-09-21``, ``2026-09`` / ``2026-09-21``)
    the pair stays a near-duplicate, as the docs promise. The test is on the
    last segment only, not on any digit in the shorter tag: a bare series name
    does not end in a digit, so ``session`` / ``session-2026-09-11`` IS a
    specialisation, and so is ``s3-bucket`` / ``s3-bucket-2`` despite the ``3``.

    Args:
        a: One tag, as written.
        b: The other tag, as written.

    Returns:
        True if the pair is a topic and a sub-topic of it.
    """
    whole_a, whole_b = normalize_tag(a), normalize_tag(b)
    if not whole_a or not whole_b or whole_a == whole_b:
        return False
    segments_a, segments_b = _segments(a), _segments(b)
    if len(segments_a) == len(segments_b):
        return False  # a proper prefix needs one side to be longer
    shorter, longer = sorted((segments_a, segments_b), key=len)
    if not shorter or longer[: len(shorter)] != shorter:
        return False
    extra = longer[len(shorter) :]
    if shorter[-1][-1].isdigit() and all(segment.isdigit() for segment in extra):
        return False  # one numeric identifier at two precisions, not a sub-topic
    return True
