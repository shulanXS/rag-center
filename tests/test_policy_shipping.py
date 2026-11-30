import asyncio
from datetime import date

import pytest
from fastapi import HTTPException

from app.policy.evaluation import score
from app.policy.imports import parse_source
from app.policy.main import app
from app.policy.rules import Rule


def test_employee_server_does_not_mount_retired_tenant_api():
    assert not any(getattr(route, "path", "").startswith("/api/v1") for route in app.routes)


def test_table_header_and_units_survive_import():
    raw = "# 城市标准\n\n| 地区 | 金额（元/晚） |\n|---|---|\n| 上海 | 650 |"
    sections = asyncio.run(parse_source("standard.md", raw.encode()))
    assert sections[0].heading == "城市标准"
    assert sections[0].text == raw.split("\n\n")[1]


def test_empty_source_requires_manual_review():
    with pytest.raises(HTTPException):
        asyncio.run(parse_source("empty.md", b" "))


def test_number_must_be_in_confirmed_quote():
    rule = Rule(topic="expense", terms=["餐费"], value="80", unit="元", quote="餐费 180 元")
    with pytest.raises(ValueError):
        rule.span(rule.quote)


def test_missing_section_is_a_retrieval_error():
    case = {
        "id": "probe",
        "role": "employee",
        "evidence": ["new/2"],
        "forbidden": ["hr"],
        "kind": "answered",
        "required": ["650"],
    }
    stage = {
        "stage": "retrieval_selection",
        "revisions": ["new-id"],
        "spans": [{"revision": "new-id", "section": "1", "start": 0, "end": 8}],
    }
    job = {
        "result": {"kind": "insufficient", "citations": [], "answer": ""},
        "inputs": ["new-id"],
        "stages": [stage],
        "travel_date": date(2026, 12, 1),
        "queue_ms": 0,
    }
    assert score(case, job, {"new": "new-id", "hr": "private"})["errors"] == ["retrieval"]
