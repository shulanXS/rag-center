from datetime import date

import pytest

from app.policy.dates import ClarifyDate, travel_window
from app.policy.rules import Rule, select_rule
from app.policy.runtime import check_config

TODAY = date(2026, 11, 30)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12月15日", date(2026, 12, 15)),
        ("下周五", date(2026, 12, 11)),
        ("本周日", date(2026, 12, 6)),
    ],
)
def test_business_calendar(text, expected):
    assert travel_window(text, None, TODAY) == (expected, expected)


@pytest.mark.parametrize(
    "text,form", [("3月15日", None), ("明年春节后", None), ("12月15日", TODAY)]
)
def test_uncertain_dates_request_clarification(text, form):
    with pytest.raises(ClarifyDate):
        travel_window(text, form, TODAY)


def test_confirmed_quote_survives_paraphrase_and_nonleading_position():
    body = "适用范围见首页。P2 员工赴上海出差，每晚住宿费最高报销 650 元。"
    rule = Rule(
        topic="lodging",
        terms=["住宿", "酒店"],
        quote=body.split("。")[1] + "。",
        region="上海",
        grade="P2",
    )
    item = {"content": body, "audience": "全员", "rule": rule.model_dump()}
    assert rule.span(body) == (8, len(body))
    assert select_rule([item], "上海酒店额度", {"grade": "P2"})[0] == [item]
    assert select_rule([item], "上海酒店额度", {})[1]
    with pytest.raises(ValueError):
        rule.span("这段原文没有该结论。")


def test_enterprise_requires_explicit_destinations(monkeypatch):
    monkeypatch.setenv("POLICY_PROFILE", "enterprise")
    monkeypatch.delenv("POLICY_PUBLIC_URL", raising=False)
    with pytest.raises(RuntimeError):
        check_config()

def test_negated_qualification_does_not_grant_leave():
    rule=Rule(topic="leave",terms=["事假"],quote="正式员工可休 8 天事假。",qualification="正式员工")
    found,question=select_rule([{"rule":rule.model_dump(),"audience":"全员"}],"我不是正式员工，有几天事假？",{})
    assert not found and "资格" in question
