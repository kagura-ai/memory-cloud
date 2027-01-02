"""Unit tests for MeasurementService (Issue #1333).

Pins the validation contract (metric length, finite-number values, period/agg
allowlists, window cap) and the SQL shape of ``recall_series`` (date_trunc +
GROUP BY with every dynamic piece bound, never interpolated) without a
database — the session is mocked. DB-backed behaviour (defaults, FK cascade,
index) is covered in tests/integration/test_e71_1333_measurements_migration.py.
"""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from services.measurement_service import (
    CURSOR_MAX_CHARS,
    DEFAULT_WINDOW_DAYS,
    MAX_LOOKBACK_DAYS,
    METRIC_MAX_LEN,
    UNIT_MODES,
    VALID_AGGS,
    VALID_PERIODS,
    MeasurementFilter,
    MeasurementReadScope,
    MeasurementService,
    _decode_cursor,
    _encode_cursor,
    _fingerprint,
    build_measurement_filter,
    parse_iso_argument,
)
from utils.datetime import utcnow

CTX = uuid4()
SHARED = MeasurementReadScope(owner_user_id=None, binding=None)


def _compiled(db: MagicMock) -> tuple[str, list]:
    """The one statement sent, as PostgreSQL gets it: SQL text, bound values."""
    (statement,) = db.execute.await_args.args
    compiled = statement.compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), list(compiled.params.values())


def _db(rows: list | None = None) -> MagicMock:
    """Mock AsyncSession: add/commit for record, execute().all() for series."""
    result = MagicMock()
    result.all.return_value = rows or []
    return MagicMock(
        add=MagicMock(),
        commit=AsyncMock(),
        execute=AsyncMock(return_value=result),
    )


class TestRecord:
    @pytest.mark.asyncio
    async def test_rejects_bad_metric(self):
        db = _db()
        svc = MeasurementService(db)
        for bad in ("", "m" * (METRIC_MAX_LEN + 1), 42, None):
            with pytest.raises(ValueError):
                await svc.record(CTX, bad, 1.0)  # type: ignore[arg-type]
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_non_finite_and_non_number_values(self):
        db = _db()
        svc = MeasurementService(db)
        for bad in (True, False, float("inf"), float("-inf"), float("nan"), "72.5", None):
            with pytest.raises(ValueError):
                await svc.record(CTX, "weight_kg", bad)  # type: ignore[arg-type]
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_bad_unit(self):
        db = _db()
        svc = MeasurementService(db)
        for bad in ("u" * 33, "", 7):
            with pytest.raises(ValueError):
                await svc.record(CTX, "weight_kg", 1.0, unit=bad)  # type: ignore[arg-type]
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_non_dict_details(self):
        db = _db()
        svc = MeasurementService(db)
        with pytest.raises(ValueError):
            await svc.record(CTX, "weight_kg", 1.0, details=["not", "a", "dict"])  # type: ignore[arg-type]
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_happy_path_defaults_measured_at_to_now(self):
        db = _db()
        row = await MeasurementService(db).record(
            CTX, "weight_kg", 72.5, unit="kg", details={"device": "scale"}
        )
        db.add.assert_called_once_with(row)
        db.commit.assert_awaited_once()
        assert row.context_id == CTX
        assert row.metric == "weight_kg"
        assert row.value == 72.5
        assert row.unit == "kg"
        assert row.details == {"device": "scale"}
        # naive UTC, defaulted to "now"
        assert row.measured_at.tzinfo is None
        assert abs((utcnow() - row.measured_at).total_seconds()) < 5

    @pytest.mark.asyncio
    async def test_aware_measured_at_is_normalized_to_naive_utc(self):
        db = _db()
        aware = datetime(2026, 7, 1, 12, 30, tzinfo=UTC)
        row = await MeasurementService(db).record(CTX, "weight_kg", 70, measured_at=aware)
        assert row.measured_at == datetime(2026, 7, 1, 12, 30)
        assert row.measured_at.tzinfo is None

    @pytest.mark.asyncio
    async def test_int_value_is_accepted(self):
        db = _db()
        row = await MeasurementService(db).record(CTX, "steps", 10000)
        assert row.value == 10000


class TestRecallSeriesValidation:
    @pytest.mark.asyncio
    async def test_rejects_unknown_period(self):
        db = _db()
        svc = MeasurementService(db)
        for bad in ("hour", "DAY", "day; DROP TABLE measurements", ""):
            with pytest.raises(ValueError):
                await svc.recall_series(CTX, "weight_kg", SHARED, period=bad)
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_unknown_agg(self):
        db = _db()
        svc = MeasurementService(db)
        for bad in ("median", "AVG", "avg)--", ""):
            with pytest.raises(ValueError):
                await svc.recall_series(CTX, "weight_kg", SHARED, agg=bad)
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_bad_metric(self):
        db = _db()
        with pytest.raises(ValueError):
            await MeasurementService(db).recall_series(CTX, "m" * (METRIC_MAX_LEN + 1), SHARED)
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metric", ["a\x00b", "a\ud800b"])
    async def test_rejects_a_metric_no_row_can_hold(self, metric):
        db = _db()
        with pytest.raises(ValueError) as exc:
            await MeasurementService(db).recall_series(CTX, metric, SHARED)
        assert type(exc.value) is ValueError
        assert str(exc.value) == "'metric' contains characters that cannot be stored"
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_inverted_window(self):
        db = _db()
        end = utcnow()
        with pytest.raises(ValueError):
            await MeasurementService(db).recall_series(
                CTX, "weight_kg", SHARED, start=end, end=end - timedelta(days=1)
            )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_window_wider_than_cap(self):
        db = _db()
        end = utcnow()
        with pytest.raises(ValueError):
            await MeasurementService(db).recall_series(
                CTX,
                "weight_kg",
                SHARED,
                start=end - timedelta(days=MAX_LOOKBACK_DAYS, seconds=1),
                end=end,
            )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_accepts_window_exactly_at_cap(self):
        db = _db()
        end = utcnow()
        await MeasurementService(db).recall_series(
            CTX, "weight_kg", SHARED, start=end - timedelta(days=MAX_LOOKBACK_DAYS), end=end
        )
        db.execute.assert_awaited_once()

    def test_allowlists_are_pinned(self):
        assert VALID_PERIODS == ("day", "week", "month")
        assert set(VALID_AGGS) >= {"avg", "min", "max", "sum", "count"}


class TestRecallSeriesSQL:
    @pytest.mark.asyncio
    async def test_sql_shape_and_bound_params(self):
        db = _db()
        await MeasurementService(db).recall_series(
            CTX, "weight_kg", SHARED, period="week", agg="max"
        )
        sql, values = _compiled(db)
        # date_trunc bucketing with the period BOUND (allowlist-gated), not
        # interpolated, and once: grouped and ordered by the alias.
        assert "measurements.measured_at) AS bucket" in sql
        assert sql.count("date_trunc(") == 1
        assert sql.endswith("GROUP BY bucket ORDER BY bucket ASC")
        # every dynamic piece is a bind param — the metric never appears in SQL
        assert "weight_kg" not in sql and str(CTX) not in sql
        assert "week" in values and "weight_kg" in values and CTX in values
        assert "MAX(value)::float8 AS value" in sql

    @pytest.mark.asyncio
    async def test_default_window_is_30_days_ending_now(self):
        db = _db()
        await MeasurementService(db).recall_series(CTX, "weight_kg", SHARED)
        start, end = sorted(v for v in _compiled(db)[1] if isinstance(v, datetime))
        assert end - start == timedelta(days=DEFAULT_WINDOW_DAYS)
        assert abs((utcnow() - end).total_seconds()) < 5

    @pytest.mark.asyncio
    async def test_rows_map_to_bucket_value_count(self):
        rows = [
            SimpleNamespace(bucket=datetime(2026, 7, 1), value=71.2, row_count=3),
            SimpleNamespace(bucket=datetime(2026, 7, 2), value=70.8, row_count=1),
        ]
        db = _db(rows)
        series = await MeasurementService(db).recall_series(CTX, "weight_kg", SHARED)
        assert series == [
            {"bucket": datetime(2026, 7, 1), "value": 71.2, "count": 3},
            {"bucket": datetime(2026, 7, 2), "value": 70.8, "count": 1},
        ]

    @pytest.mark.asyncio
    async def test_an_exact_sum_is_returned_as_a_float(self):
        rows = [SimpleNamespace(bucket=datetime(2026, 7, 1), value=Decimal("0.3"), row_count=2)]
        (row,) = await MeasurementService(_db(rows)).recall_series(
            CTX, "weight_kg", SHARED, agg="sum"
        )
        assert (type(row["value"]), row["value"]) == (float, 0.3)

    @pytest.mark.asyncio
    async def test_a_sum_no_float_can_hold_is_refused(self):
        rows = [SimpleNamespace(bucket=datetime(2026, 7, 1), value=Decimal("2e308"), row_count=2)]
        with pytest.raises(ValueError) as exc:
            await MeasurementService(_db(rows)).recall_series(CTX, "weight_kg", SHARED, agg="sum")
        assert (type(exc.value), str(exc.value)) == (
            ValueError,
            "sum is out of range for this window",
        )

    @pytest.mark.asyncio
    async def test_aware_window_bounds_are_normalized_to_naive_utc(self):
        db = _db()
        start = datetime(2026, 6, 1, tzinfo=UTC)
        end = datetime(2026, 7, 1, tzinfo=UTC)
        await MeasurementService(db).recall_series(CTX, "weight_kg", SHARED, start=start, end=end)
        bounds = sorted(v for v in _compiled(db)[1] if isinstance(v, datetime))
        assert bounds == [datetime(2026, 6, 1), datetime(2026, 7, 1)]


class TestRecallSeriesUnits:
    """#3380: the optional unit selection, by the rule of the observation list."""

    START, END = datetime(2026, 6, 1), datetime(2026, 7, 1)

    async def _sent(self, **kwargs) -> tuple[str, list]:
        db = _db()
        await MeasurementService(db).recall_series(
            CTX, "weight_kg", SHARED, start=self.START, end=self.END, **kwargs
        )
        return _compiled(db)

    @pytest.mark.asyncio
    async def test_without_a_unit_the_statement_is_the_old_one(self):
        sql, values = await self._sent()
        assert (sql, values) == await self._sent(unit_mode="all")
        assert "measurements.unit" not in sql

    @pytest.mark.asyncio
    async def test_an_exact_unit_is_bound(self):
        sql, values = await self._sent(unit="kg")
        assert "measurements.unit = " in sql
        assert "kg" in values and "kg" not in sql

    @pytest.mark.asyncio
    async def test_unitless_reads_the_rows_without_a_unit(self):
        sql, _values = await self._sent(unit_mode="unitless")
        assert "measurements.unit IS NULL" in sql

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"unit_mode": "exact"}, "'unit' is required when unit_mode is 'exact'"),
            (
                {"unit_mode": "all", "unit": "kg"},
                "'unit' is only accepted with unit_mode 'exact'",
            ),
            ({"unit_mode": "some"}, "Invalid unit_mode 'some'. Valid: all, unitless, exact"),
            ({"unit": ""}, "'unit' must be a non-empty string when provided"),
            ({"unit": "u" * 33}, "'unit' must be at most 32 characters"),
        ],
    )
    async def test_a_selection_that_does_not_fit_is_refused(self, kwargs, message):
        db = _db()
        with pytest.raises(ValueError) as exc:
            await MeasurementService(db).recall_series(CTX, "weight_kg", SHARED, **kwargs)
        assert (type(exc.value), str(exc.value)) == (ValueError, message)
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bounds", "field"),
        [
            ({"start": datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=9)))}, "start"),
            ({"end": datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-9)))}, "end"),
            # Convertible, but the default start lies before year 1.
            ({"end": datetime(1, 1, 5)}, "end"),
        ],
    )
    async def test_a_bound_out_of_range_is_refused(self, bounds, field):
        db = _db()
        with pytest.raises(ValueError) as exc:
            await MeasurementService(db).recall_series(CTX, "weight_kg", SHARED, **bounds)
        assert (type(exc.value), str(exc.value)) == (ValueError, f"'{field}' is out of range")
        db.execute.assert_not_awaited()


class TestCrossModulePins:
    """#1333 review: clones and schemas must not drift silently."""

    def test_window_cap_matches_cost_aggregation(self):
        # The measurement window constants clone cost_aggregation_service's
        # (importing would couple the lanes) — this pin is what makes the
        # clone safe: tune one, and this fails until the other follows.
        from services import cost_aggregation_service as cost
        from services import measurement_service as meas

        assert meas.VALID_PERIODS == cost.VALID_PERIODS
        assert meas.MAX_LOOKBACK_DAYS == cost.MAX_LOOKBACK_DAYS

    def test_tool_schema_enums_match_service_allowlists_exactly(self):
        # A schema/service mismatch either 500s an advertised value or hides
        # an implemented one.
        from mcp_server.tools._definitions import get_tool_definitions
        from services.measurement_service import VALID_AGGS, VALID_PERIODS

        tools = {t["name"]: t for t in get_tool_definitions()}
        props = tools["recall_series"]["inputSchema"]["properties"]
        assert tuple(props["period"]["enum"]) == VALID_PERIODS
        assert tuple(props["agg"]["enum"]) == VALID_AGGS

    def test_all_aggs_including_last_are_implemented(self):
        from services.measurement_service import _AGG_SQL, VALID_AGGS

        assert set(VALID_AGGS) == set(_AGG_SQL)
        assert "last" in VALID_AGGS


class TestIsoArgument:
    """The one reader of a time argument, for MCP and REST."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2026-03-10T08:00:00Z", datetime(2026, 3, 10, 8, tzinfo=UTC)),
            ("2026-03-10T08:00:00", datetime(2026, 3, 10, 8)),
            ("20260310", datetime(2026, 3, 10)),  # a basic-format date, not a Unix time
        ],
    )
    def test_reads_iso_8601(self, raw, expected):
        assert parse_iso_argument(raw, "start") == expected

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            ("1700000000", "'start' is not a valid ISO 8601 datetime: '1700000000'"),
            ("", "'start' is not a valid ISO 8601 datetime: ''"),
            (1700000000, "'start' must be an ISO 8601 datetime string"),
        ],
    )
    def test_refuses_anything_else(self, raw, message):
        with pytest.raises(ValueError) as exc:
            parse_iso_argument(raw, "start")
        assert (type(exc.value), str(exc.value)) == (ValueError, message)


class TestReviewHardening:
    """#1333 review: overflow normalization."""

    @pytest.mark.asyncio
    async def test_huge_int_value_is_validation_error_not_overflow(self):
        # JSON ints are arbitrary-precision; math.isfinite(10**400) raises
        # OverflowError, which the MCP boundary does not map — the service
        # must normalize it to the documented ValueError.
        from unittest.mock import MagicMock

        from services.measurement_service import MeasurementService

        service = MeasurementService(MagicMock())
        with pytest.raises(ValueError, match="finite"):
            await service.record(uuid4(), "metric", 10**400)


FIXED_CTX = UUID("11111111-1111-4111-8111-111111111111")
AT = datetime(2026, 3, 10, 8, 0, 0, 123456)


class TestMeasurementFilter:
    """#3344: the caller's filters, validated once for both surfaces."""

    def test_unit_mode_defaults_from_unit(self):
        assert build_measurement_filter().unit_mode == "all"
        assert build_measurement_filter(unit="kg").unit_mode == "exact"
        assert build_measurement_filter(unit_mode="exact", unit="kg").unit == "kg"
        assert build_measurement_filter(unit_mode="unitless").unit is None

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"unit_mode": "none"}, "Invalid unit_mode 'none'. Valid: all, unitless, exact"),
            ({"unit_mode": []}, "Invalid unit_mode []. Valid: all, unitless, exact"),
            ({"unit_mode": "exact"}, "'unit' is required when unit_mode is 'exact'"),
            (
                {"unit_mode": "all", "unit": "kg"},
                "'unit' is only accepted with unit_mode 'exact'",
            ),
            (
                {"unit_mode": "unitless", "unit": "kg"},
                "'unit' is only accepted with unit_mode 'exact'",
            ),
            ({"unit": ""}, "'unit' must be a non-empty string when provided"),
            ({"unit": "u" * 33}, "'unit' must be at most 32 characters"),
            ({"metric": ""}, "'metric' must be a non-empty string"),
            ({"metric": "m" * 65}, "'metric' must be at most 64 characters"),
            ({"metric": "a\x00"}, "'metric' contains characters that cannot be stored"),
            ({"unit": "\ud800"}, "'unit' contains characters that cannot be stored"),
            ({"start": AT, "end": AT}, "'start' must be before 'end'"),
            ({"start": AT, "end": AT - timedelta(seconds=1)}, "'start' must be before 'end'"),
            ({"start": "2026-03-10"}, "'start' must be a datetime when provided"),
            (
                {"end": datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-9)))},
                "'end' is out of range",
            ),
        ],
    )
    def test_refusals(self, kwargs, message):
        with pytest.raises(ValueError) as exc:
            build_measurement_filter(**kwargs)
        assert type(exc.value) is ValueError  # the caller's error, not a server's
        assert str(exc.value) == message

    def test_bounds_are_normalized_to_naive_utc(self):
        tokyo = timezone(timedelta(hours=9))
        flt = build_measurement_filter(start=datetime(2026, 3, 10, 9, tzinfo=tokyo))
        assert flt.start == datetime(2026, 3, 10)
        assert flt.end is None

    def test_memory_id(self):
        """#3380: a filter about the parent, so a standalone row cannot match."""
        assert build_measurement_filter().memory_id is None
        assert not build_measurement_filter().needs_parent
        memory = uuid4()
        flt = build_measurement_filter(memory_id=memory)
        assert flt.memory_id == memory
        assert flt.needs_parent
        with pytest.raises(ValueError) as exc:
            build_measurement_filter(memory_id=str(memory))
        assert (type(exc.value), str(exc.value)) == (ValueError, "'memory_id' must be a UUID")

    def test_tag_groups(self):
        """About the parent, so a standalone row cannot match; the order of the
        tags and of the groups has no meaning."""
        assert build_measurement_filter().tag_groups == ()
        flt = build_measurement_filter(tag_groups=[["C"], ["B", "A", "B"], ["C"]])
        assert flt.tag_groups == (("A", "B"), ("C",), ("C",))
        assert (flt.tags, flt.tags_match) == ((), "any")
        assert flt.needs_parent

    @pytest.mark.parametrize("flat", [{"tags": ["A"]}, {"tags": []}, {"tags_match": "any"}])
    def test_tag_groups_stand_alone(self, flat):
        with pytest.raises(ValueError) as exc:
            build_measurement_filter(tag_groups=[["A"]], **flat)
        assert type(exc.value) is ValueError
        assert str(exc.value) == (
            "tag_groups cannot be combined with tags, tags_match or tags_normalize"
        )


class TestMeasurementCursor:
    """#3344: opaque, and bound to the context, the operation and the filters."""

    FLT = build_measurement_filter(metric="weight", unit="kg", start=AT, end=AT + timedelta(1))

    def test_round_trip(self):
        for unit in (None, "kg"):
            token = _encode_cursor("m", FIXED_CTX, MeasurementFilter(), ("weight", unit))
            assert _decode_cursor(token, "m", FIXED_CTX, MeasurementFilter()) == ("weight", unit)
        row = uuid4()
        token = _encode_cursor("o", FIXED_CTX, self.FLT, (AT.isoformat(), str(row)))
        assert _decode_cursor(token, "o", FIXED_CTX, self.FLT) == (AT, row)

    def test_the_fingerprint_of_an_unfiltered_question_is_pinned(self):
        """A filter added later must not invalidate tokens that do not use it."""
        assert _fingerprint("o", FIXED_CTX, MeasurementFilter()) == "d5e3eba6e4316efc"
        assert _fingerprint("m", FIXED_CTX, MeasurementFilter()) == "deeb79d145e06781"
        assert _fingerprint("o", FIXED_CTX, self.FLT) == "c35c02808efd6c5c"

    @pytest.mark.parametrize(
        "change",
        [
            {"metric": None},
            {"metric": "Weight"},
            {"unit": "KG"},
            {"unit": None, "unit_mode": "all"},
            {"unit": None, "unit_mode": "unitless"},
            {"start": None},
            {"start": AT + timedelta(microseconds=1)},
            {"end": None},
            {"memory_id": UUID("22222222-2222-4222-8222-222222222222")},
            {"tag_groups": (("A",),)},
        ],
    )
    def test_refused_for_other_filters(self, change):
        token = _encode_cursor("o", FIXED_CTX, self.FLT, (AT.isoformat(), str(uuid4())))
        with pytest.raises(ValueError, match="same context and filters"):
            _decode_cursor(token, "o", FIXED_CTX, replace(self.FLT, **change))

    def test_tag_groups_are_part_of_the_question(self):
        def fingerprint(**filters):
            return _fingerprint("o", FIXED_CTX, build_measurement_filter(**filters))

        # The flat filter's tokens stay valid.
        assert fingerprint(tags=["A", "B"]) == "825651a369278481"
        assert fingerprint(tags=["A", "B"], tags_match="all") == "0ccfe974952a0543"
        groups = fingerprint(tag_groups=[["A", "B"], ["C"]])
        assert fingerprint(tag_groups=[["C"], ["B", "A", "A"]]) == groups
        others = [
            fingerprint(),
            fingerprint(tags=["A", "B", "C"]),
            fingerprint(tag_groups=[["A", "B", "C"]]),
            fingerprint(tag_groups=[["A"], ["B", "C"]]),
            fingerprint(tag_groups=[["A,B"], ["C"]]),
        ]
        assert len({groups, *others}) == 6

    def test_refused_for_another_context_or_operation(self):
        flt = MeasurementFilter()
        token = _encode_cursor("o", FIXED_CTX, flt, (AT.isoformat(), str(uuid4())))
        with pytest.raises(ValueError, match="previous list_measurements response"):
            _decode_cursor(token, "o", uuid4(), flt)
        with pytest.raises(ValueError, match="previous list_measurement_metrics response"):
            _decode_cursor(token, "m", FIXED_CTX, flt)

    def test_refuses_every_malformed_token(self):
        flt = MeasurementFilter()
        fp_o = _fingerprint("o", FIXED_CTX, flt)
        fp_m = _fingerprint("m", FIXED_CTX, flt)
        row = str(uuid4())

        def token(parts: object) -> str:
            return base64.urlsafe_b64encode(json.dumps(parts).encode()).decode().rstrip("=")

        good = token([1, "o", fp_o, AT.isoformat(), row])
        assert _decode_cursor(good, "o", FIXED_CTX, flt)
        bad_o = [
            "",
            "garbage",
            "日本語",
            good + "!",
            "A" * (CURSOR_MAX_CHARS + 1),
            42,
            None,
            ["x"],
            token({"v": 1}),
            token([]),
            token("x"),
            token([2, "o", fp_o, AT.isoformat(), row]),
            token([True, "o", fp_o, AT.isoformat(), row]),
            token([1, "o", fp_o, AT.isoformat()]),
            token([1, "o", fp_o, AT.isoformat(), row, "extra"]),
            token([1, "o", "0" * 16, AT.isoformat(), row]),
            token([1, "o", fp_o, AT.isoformat() + "+00:00", row]),
            token([1, "o", fp_o, "yesterday", row]),
            token([1, "o", fp_o, 1, row]),
            token([1, "o", fp_o, AT.isoformat(), "not-a-uuid"]),
            token([1, "o", fp_o, AT.isoformat(), None]),
        ]
        bad_m = [
            token([1, "m", fp_m, None, None]),
            token([1, "m", fp_m, "", None]),
            token([1, "m", fp_m, "m" * 65, None]),
            token([1, "m", fp_m, "a\x00", None]),
            token([1, "m", fp_m, "\ud800", None]),
            token([1, "m", fp_m, "m", "u" * 33]),
            token([1, "m", fp_m, "m", 1]),
        ]
        for op, tokens in (("o", bad_o), ("m", bad_m)):
            for value in tokens:
                with pytest.raises(ValueError) as exc:
                    _decode_cursor(value, op, FIXED_CTX, flt)
                assert type(exc.value) is ValueError
                assert str(exc.value).startswith("cursor must be the next_cursor of"), value


class TestMetricSummaryFilters:
    @pytest.mark.asyncio
    async def test_metric_and_unit_filters_are_refused(self):
        db = _db()
        access = MeasurementReadScope(owner_user_id=None, binding=None)
        for kwargs in ({"metric": "m"}, {"unit": "kg"}, {"unit_mode": "unitless"}):
            with pytest.raises(ValueError, match="takes no metric or unit filter"):
                await MeasurementService(db).list_metrics(
                    CTX, build_measurement_filter(**kwargs), access
                )
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_time_window_reaches_the_summary(self):
        db = _db()
        end = AT + timedelta(days=1)
        await MeasurementService(db).list_metrics(
            CTX, build_measurement_filter(start=AT, end=end), SHARED
        )
        sql, values = _compiled(db)
        assert "measurements.measured_at >=" in sql and "measurements.measured_at <" in sql
        assert AT in values and end in values

    def test_unit_modes_match_the_tool_schema(self):
        from mcp_server.tools._definitions import get_tool_definitions

        tools = {t["name"]: t for t in get_tool_definitions()}
        props = tools["list_measurements"]["inputSchema"]["properties"]
        assert tuple(props["unit_mode"]["enum"]) == UNIT_MODES


class TestObservationFilters:
    @pytest.mark.asyncio
    async def test_memory_id_reaches_the_statement(self):
        db = _db()
        memory = uuid4()
        await MeasurementService(db).list_observations(
            CTX, build_measurement_filter(memory_id=memory), SHARED
        )
        sql, values = _compiled(db)
        # Not only through the parent's EXISTS, whose join reads the other way round.
        assert "measurements.memory_id = " in sql
        assert memory in values
        assert "measurements.memory_id IS NULL" not in sql


class TestAddObservationsKeepsRequestOrder:
    """Items without a time keep the order they were sent in (#3345)."""

    async def test_defaulted_items_get_increasing_times(self) -> None:
        from services.measurement_service import ObservationInput

        db = SimpleNamespace(add_all=MagicMock(), flush=AsyncMock())
        now = datetime(2026, 12, 27, 12, 0, 0)
        explicit = datetime(2026, 12, 1, 8, 0, 0)
        items = [
            ObservationInput("reps", 10.0, None, None),
            ObservationInput("reps", 8.0, None, explicit),
            ObservationInput("reps", 6.0, None, None),
            ObservationInput("reps", 4.0, None, None),
        ]

        ids = await MeasurementService(db).add_observations(CTX, uuid4(), items, now=now)  # type: ignore[arg-type]

        rows = db.add_all.call_args.args[0]
        assert [row.id for row in rows] == ids
        assert [row.value for row in rows] == [10.0, 8.0, 6.0, 4.0]
        assert [row.measured_at for row in rows] == [
            now,
            explicit,
            now + timedelta(microseconds=1),
            now + timedelta(microseconds=2),
        ]

    def test_last_breaks_equal_times_like_the_lists(self) -> None:
        from services.measurement_service import _AGG_SQL

        assert "ORDER BY measured_at DESC, id DESC" in _AGG_SQL["last"]
