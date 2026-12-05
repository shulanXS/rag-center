import asyncio
from contextlib import asynccontextmanager
from datetime import date

from app.policy.answer import evidence_span, travel_window


def test_travel_date_attached_to_chinese_text():
    assert travel_window("我2027-01-01去上海", None, date(2026, 12, 24)) == (date(2027, 1, 1),) * 2


def test_relative_month_crosses_year_end():
    assert travel_window("下个月3号", None, date(2026, 12, 24)) == (date(2027, 1, 3),) * 2
    assert travel_window("2026-12-31至2027年1月2日", None, date(2026, 12, 24)) == (
        date(2026, 12, 31),
        date(2027, 1, 2),
    )
    assert travel_window("下个月出差", None, date(2026, 12, 31)) == (
        date(2027, 1, 1),
        date(2027, 1, 31),
    )


def test_render_span_points_to_the_reviewed_quote():
    row = {
        "revision_id": "r",
        "section_id": "1",
        "content": "适用职级 P2。住宿上限 650 元。",
        "rule": {"quote": "住宿上限 650 元。"},
    }
    span = evidence_span(row, True)
    assert row["content"][span["start"] : span["end"]] == row["rule"]["quote"]


def test_reference_counts_distinct_applicable_sections(monkeypatch):
    from app.policy import answer

    @asynccontextmanager
    async def connection():
        yield object()

    row = {"revision_id": "r1", "section_id": "s1", "rule": {"grade": "P2", "region": "上海"}}
    candidates = [row, dict(row), {**row, "revision_id": "other", "rule": {"grade": "P3"}}]

    async def scoped_sections(db, subject, business_date, *, policy_code):
        assert (subject, business_date, policy_code) == ("hr", date(2026, 12, 1), "EX")
        return candidates

    monkeypatch.setattr(answer, "transaction", connection)
    monkeypatch.setattr(answer, "sections", scoped_sections)
    facts = {"grade": "P2", "region": "上海"}

    def resolve():
        return asyncio.run(answer.resolve_reference("hr", date(2026, 12, 1), "EX", facts))

    assert resolve() == [row]
    candidates.append({**row, "section_id": "s2"})
    assert len(resolve()) == 2
    assert asyncio.run(answer.resolve_reference("hr", date(2026, 12, 1), "EX", {})) == []


def test_import_preserves_the_full_reference_code():
    from app.policy.rules import suggest

    assert suggest("上海酒店住宿；关联制度：Trip-2026_02。").reference == "Trip-2026_02"
    assert suggest("关联制度：" + "A" * 61).reference is None
