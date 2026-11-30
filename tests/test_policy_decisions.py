from datetime import date

from app.policy.answer import supported_quotes, travel_window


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


def test_valid_source_does_not_make_an_unsupported_claim_acceptable():
    docs = [{"content": "上海 P2 住宿上限：650 元/晚。"}]
    assert supported_quotes([docs[0]["content"]], docs)
    assert not supported_quotes(["上海 P2 住宿上限：950 元/晚。"], docs)
    assert not supported_quotes([], [])
