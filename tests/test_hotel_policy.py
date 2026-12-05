import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.policy.hotel import Facts, decide, parse, reviewed_clauses

LIMIT = Decimal(300)


@pytest.mark.parametrize(
    "q,expected",
    [
        ("The event rate is cheaper than Navan: USD 320 a night after tax.", "ap_exception"),
        ("Navan is $380/night with tax. Conference block price unknown.", "ask_rate"),
        ("Conference hotel is $299/night before tax; cheaper than Navan.", "ask_rate"),
        ("Conference room block is $300/night including tax, below Navan.", "block_guidance"),
        (
            "The conference hotel is $280/night with tax. Is it cheaper than Navan?",
            "ask_comparison",
        ),
        (
            "Navan costs $250/night. The conference hotel costs $325/night including tax.",
            "outside_approval",
        ),
        ("The conference block costs EUR 280 per night after tax, less than Navan.", "ask_rate"),
        ("My conference room block costs $680 for the entire stay. Navan costs more.", "ask_rate"),
    ],
)
def test_rate_binding(q, expected):
    assert decide(parse(q), LIMIT) == expected


def test_supplement_and_correction():
    prior = parse("Our conference room block costs less than Navan.")
    answer = parse("$320", prior, "ask_rate")
    assert decide(answer, LIMIT) == "ap_exception"
    corrected = parse(
        "Actually the conference rate is $290/night including tax, cheaper than Navan.", answer
    )
    assert decide(corrected, LIMIT) == "block_guidance"
    assert prior.rate is None
    assert decide(corrected, Decimal(280)) == "ap_exception"


def test_pending_comparison():
    facts = Facts(booking="conference", rate=Decimal(275))
    assert decide(parse("No", facts, "ask_comparison"), LIMIT) == "outside_approval"


def test_incommensurate_comparison_and_corrected_basis():
    prior = parse("The conference rate is $290 per night with tax. Navan is $700 total.")
    assert decide(prior, LIMIT) == "ask_comparison"
    correction = parse("Actually that was before tax.", prior)
    assert decide(correction, LIMIT) == "ask_rate"
    uncertain = parse("The conference rate is $280 per night with tax. Is it cheaper than Navan?")
    assert decide(uncertain, LIMIT) == "ask_comparison"


def test_attending_conference_alone_does_not_make_an_approved_block():
    q = "I am attending a conference. Can I book my hotel directly on its website?"
    assert decide(parse(q), LIMIT) == "outside_approval"


def test_scope_and_comparison_corrections():
    prior = parse("The conference room block costs $320/night incl tax, below Navan.")
    assert decide(parse("Where do I order a laptop?", prior), LIMIT) == "unsupported"
    assert (
        decide(parse("My conference rate is $250/night with tax, not less than Navan."), LIMIT)
        == "outside_approval"
    )
    assert (
        decide(parse("I'm attending a corporate event and booked a regular hotel directly."), LIMIT)
        == "outside_approval"
    )
    quotes = parse("Navan is $350. The conference rate is $320/night including tax.")
    assert "Navan is $350" in quotes.navan_source
    assert "conference rate is $320" in quotes.rate_source


def test_reviewed_revision_cannot_silently_change_payment_instructions():
    spec = json.loads((Path(__file__).parents[1] / "app/policy/hotel_source.json").read_text())
    rows = []
    for section in spec["sections"]:
        text = section["text"].replace("$300", "$450")
        rule = {"quote": text, "hotel_clause": section["key"]}
        if section["key"] in {"limit", "exception"}:
            rule.update(value="450", unit="USD")
        rows.append({"revision_id": "test", "content": text, "rule": rule})
    assert reviewed_clauses(rows)[1] == Decimal(450)
    rows[-1]["rule"]["quote"] = rows[-1]["content"] = "Use a corporate credit card."
    assert reviewed_clauses(rows) is None


@pytest.mark.parametrize(
    "description, expected",
    [
        ("The block isn't cheaper than Navan.", "outside_approval"),
        ("The block no longer costs less than Navan.", "outside_approval"),
        ("The block isn't more expensive than Navan.", "ask_comparison"),
        ("Navan isn't more expensive than the block.", "outside_approval"),
        ("Navan isn't cheaper than the block.", "ask_comparison"),
        ("Navan is more expensive than the block.", "block_guidance"),
        ("Is Navan cheaper than the conference block?", "ask_comparison"),
    ],
)
def test_comparison_direction_and_possible_ties(description, expected):
    question = "The conference rate is USD 280 per night including tax. " + description
    assert decide(parse(question), LIMIT) == expected


def test_coordination_keeps_price_basis_and_withdrawal_with_the_supplier():
    split = parse("Navan is $350/night including tax and the conference rate is $280.")
    assert split.navan == Decimal(350)
    assert split.rate is None
    prior = parse("The conference rate is $280/night including tax. Navan is $350.")
    changed = parse(
        "Navan's quote expired, but the conference rate is $285/night including tax.", prior
    )
    assert changed.rate == Decimal(285)
    assert changed.navan is changed.navan_source is changed.cheaper is None
    assert prior.navan == Decimal(350)
    excluded = parse("The conference rate is $280 per night, no tax included, below Navan.")
    assert excluded.rate is None


def test_uncertainty_after_a_clarification_keeps_the_room_block_rate():
    prior = parse("My conference rate is $280/night with tax.")
    update = parse("I'm not sure yet.", prior, "ask_comparison")
    assert update == prior
    assert decide(update, LIMIT) == "ask_comparison"


def test_amount_mentioned_in_a_withdrawal_is_not_a_new_offer():
    prior = parse("The conference rate is $280/night with tax. Navan is $350.")
    for wording in (
        "Navan's $350 quote expired.",
        "The Navan quote of $350 was withdrawn.",
        "Navan withdrew its $350 quote.",
    ):
        update = parse(wording, prior)
        assert update.rate == prior.rate
        assert update.navan is update.navan_source is update.cheaper is None
        assert decide(update, LIMIT) == "ask_comparison"
    for correction in (
        "Navan's old $350 quote expired and its new quote is $260/night with tax.",
        "Navan now quotes $260/night with tax. Its old $350 quote expired.",
    ):
        update = parse(correction, prior)
        assert update.navan == Decimal(260)
        assert decide(update, LIMIT) == "outside_approval"
