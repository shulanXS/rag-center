"""Publisher-reviewed rules bind employee conditions to verbatim source evidence."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: Literal["lodging", "expense", "leave", "explanation", "exception"]
    terms: list[str] = Field(min_length=1, max_length=12)
    quote: str = Field(min_length=1, max_length=8000)
    region: str | None = Field(default=None, max_length=80)
    grade: str | None = Field(default=None, max_length=32)
    qualification: str | None = Field(default=None, max_length=100)
    value: str | None = Field(default=None, pattern=r"^\d+(?:\.\d+)?$")
    unit: str | None = Field(default=None, max_length=24)
    hotel_clause: Literal["outside", "limit", "block", "exception", "payment"] | None = None
    reference: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,60}$")

    def span(self, text):
        if any(not t.strip() for t in self.terms) or text.count(self.quote) != 1:
            raise ValueError("规则需有非空关键词和唯一可定位的原文")
        if bool(self.value) != bool(self.unit):
            raise ValueError("数值和单位需成对确认")
        if self.value and (
            not re.search(r"(?<![\d.])" + re.escape(self.value) + r"(?![\d.])", self.quote)
            or self.unit not in self.quote
        ):
            raise ValueError("数值和单位必须出现在已确认的引用中")
        start = text.index(self.quote)
        return start, start + len(self.quote)


def suggest(text):
    grade = re.search(r"(?<![A-Za-z0-9])P\d+(?![A-Za-z0-9])", text, re.IGNORECASE)
    ref = re.search(r"关联制度[：:]\s*([A-Za-z0-9_-]{1,60})(?![A-Za-z0-9_-])", text)
    topic = (
        "lodging"
        if any(t in text for t in ("住宿", "酒店"))
        else "expense"
        if "报销" in text
        else "leave"
        if "假" in text
        else "explanation"
    )
    terms = {
        "lodging": ["住宿", "酒店"],
        "expense": ["报销"],
        "leave": [t for t in ("年假", "事假", "病假", "育儿假", "婚假") if t in text] or ["休假"],
        "explanation": ["制度说明"],
    }[topic]
    amount = re.search(r"(\d+(?:\.\d+)?)\s*(元/晚|元/天|元|天)", text)
    return Rule(
        value=amount[1] if amount else None,
        unit=amount[2] if amount else None,
        topic=topic,
        terms=terms,
        quote=text,
        grade=grade[0].upper() if grade else None,
        reference=ref[1] if ref else None,
    )


def select_rule(evidence, question, facts):
    if any(t in question for t in ("剩余", "余额", "我还剩", "我的额度", "还剩几天")):
        return [], None
    candidates = [
        r
        for r in evidence
        if r.get("rule")
        and r["rule"]["topic"] != "exception"
        and any(t.lower() in question.lower() for t in r["rule"]["terms"])
    ]
    for key, label in (
        ("region", "出差城市或适用地区"),
        ("grade", "职级"),
        ("qualification", "适用资格"),
    ):
        values = {r["rule"].get(key) for r in candidates if r["rule"].get(key)}
        supplied = facts.get(key)
        mentioned = {
            v
            for v in values
            if (
                re.search(
                    r"(?<![A-Z0-9])" + re.escape(v) + r"(?![A-Z0-9])", question, re.IGNORECASE
                )
                if key == "grade"
                else v in question
            )
        }
        if any(re.search(r"(?:不是|不在|不属于|非|未取得|并非|不符合)(?:一名)?\s*"+re.escape(v),question,re.IGNORECASE) for v in mentioned):
            return [],f"请确认实际{label}。"
        if key=="region" and mentioned and re.search(r"(?:从|由).+?(?:到|去|赴|前往)",question) and not supplied:
            return [],"请单独填写此次业务的适用地区。"
        if values and not supplied and len(mentioned) != 1:
            return [], f"请补充或确认{label}。"
        if supplied and mentioned and mentioned != {supplied}:
            return [], f"请确认{label}。"
        actual = supplied or next(iter(mentioned), None)
        if actual:
            facts[key] = actual
        candidates = [r for r in candidates if not r["rule"].get(key) or r["rule"][key] == actual]
    if any(r["audience"] == "HR" for r in candidates):
        candidates = [r for r in candidates if r["audience"] == "HR"]
    if len(candidates) > 1:
        return [], "有多项条款适用，请补充具体事项。"
    return candidates, None
