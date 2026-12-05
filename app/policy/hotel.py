"""English hotel guidance from reviewed policy clauses and employee-supplied quotes."""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

POLICY_CODE = "CONFERENCE_HOTELS"
BLOCK = r"\b(?:conference|convention|event|group|room block)\b"
VENDOR = r"\bnavan\b"
MONEY = re.compile(
    r"(?:(?P<currency>US\$|USD|CAD|EUR|GBP|AUD|\$|€|£)\s*(?P<value>\d+(?:,\d{3})*(?:\.\d{1,2})?)|(?P<post>\d+(?:\.\d{1,2})?)\s*(?P<code>USD|CAD|EUR|GBP|AUD)\b)",
    re.IGNORECASE,
)
NIGHT = re.compile(r"\b(?:per|a|each)\s+night\b|/\s*(?:night|nt)\b|\bnightly\b", re.IGNORECASE)
TAX = re.compile(
    r"(?:incl(?:uding|usive of)?\.?|with|after)\s+(?:all\s+)?tax(?:es)?\b|\btax(?:es)?\s+incl(?:uded)?\b|\ball[- ]in\b",
    re.IGNORECASE,
)
UNUSABLE = re.compile(
    r"\b(?:whole|entire)\s+stay\b|\btotal\b|\bfor\s+(?:\d+|two|three|four|five|six|seven)\s+nights?\b"
    r"|\b(?:before|excluding|plus|without)\s+tax|\bpre[- ]tax\b"
    r"|\btax(?:es)?\s+(?:(?:is|are|was|were)\s+)?(?:not included|excluded|extra)\b"
    r"|\bno tax(?:es)? included|\b(?:does|did|do) not include tax|\b(?:CAD|EUR|GBP|AUD)\b|[£€]"
    r"|\b(?:Canadian dollars?|Australian dollars?|euros?|British pounds?)\b",
    re.IGNORECASE,
)
QUOTE_WITHDRAWN = re.compile(
    r"\b(?:quote|rate|price)(?:\s+(?:of|at))?\s+(?:(?:has|was|is)\s+)?(?:expired|withdrawn|no longer valid)\b"
    r"|\b(?:withdrew|retracted) (?:its|the|that)\s+(?:quote|rate|price)\b"
)
OWNERS = re.compile(f"{BLOCK}|{VENDOR}", re.IGNORECASE)
# A strict discount excludes an equal quote. Negating "more expensive" still allows a tie.
_DIRECTION = (
    r"\b(?P<neg>(?:not|no longer|no) (?:(?:any|actually|really) )?(?:costs? )?)?(?P<relation>cheaper|less expensive|less|lower|below|under"
    r"|more expensive|more|higher|above|the same(?: price)?|same(?: price)?|equal)"
)
_BLOCK_VS_NAVAN = re.compile(_DIRECTION + r"\s+(?:(?:than|as|to) )?navan\b")
_NAVAN_VS_BLOCK = re.compile(r"\bnavan (?:(?:is|does|costs?) )?" + _DIRECTION + r"\b")
_REPLY = re.compile(r"^(yes|no)\b(?:[.!]?|,\s*.+)$")


def _comparison(text: str, pending: str | None) -> tuple[bool, bool | None]:
    """Distinguish an unmentioned comparison from one the employee says is unknown."""
    if pending == "ask_comparison" and re.search(r"\b(?:not sure|do not know|cannot tell)\b", text):
        return True, None
    uncertain = re.search(
        r"\b(?:if|whether|assuming|assume|might|may be|not sure|do not know|cannot tell|"
        r"is (?:it|this|that|navan|the (?:conference|block|hotel))|would it be)\b[^.;!?]*"
        r"(?:cheaper|less|lower|more expensive|higher|same price)",
        text,
    )
    if uncertain:
        return True, None
    against_navan = _BLOCK_VS_NAVAN.search(text)
    match = against_navan or _NAVAN_VS_BLOCK.search(text)
    if match:
        relation = match["relation"]
        if relation in {"same", "the same", "same price", "the same price", "equal"}:
            return True, None if match["neg"] else False
        lower = relation in {"cheaper", "less expensive", "less", "lower", "below", "under"}
        cheaper = lower if against_navan else not lower
        if match["neg"]:
            return True, False if cheaper else None
        return True, cheaper
    if re.search(VENDOR, text) and re.search(
        r"\b(?:conference|event) (?:rate|hotel|block) (?:is |costs )(?:cheaper|less)\b", text
    ):
        return True, True
    if pending == "ask_comparison" and (reply := _REPLY.fullmatch(text.strip())):
        return True, reply[1] == "yes"
    return False, None


def _owner(phrase, fallback):
    # In "conference rate cheaper than Navan: $320", Navan is the benchmark.
    owners = list(OWNERS.finditer(_BLOCK_VS_NAVAN.sub("", phrase)))
    if not owners:
        return fallback
    return "navan" if owners[-1][0] == "navan" else "rate"


class Facts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    booking: Literal["conference", "corporate", "outside", "unknown"] = "unknown"
    rate: Decimal | None = None
    navan: Decimal | None = None
    cheaper: bool | None = None
    rate_source: str | None = None
    navan_source: str | None = None


def _number(match):
    currency = (match["currency"] or match["code"]).upper()
    if currency not in ("$", "USD", "US$"):
        return None
    return Decimal((match["value"] or match["post"]).replace(",", ""))


def parse(text: str, previous: Facts | None = None, pending: str | None = None) -> Facts:
    facts = previous.model_copy() if previous else Facts()
    lower = text.lower().replace("’", "'")
    normalized = lower.replace("n't", " not")
    comparison_mentioned, comparison = _comparison(normalized, pending)
    if (
        previous
        and not re.search(
            r"hotel|navan|conference|event|block|cheaper|expensive|lower|higher|tax|rate|price|night|total|usd|[0-9$£€]",
            lower,
        )
        and not comparison_mentioned
    ):
        return Facts()
    if (
        re.search(r"\bcorporate events?\b", lower)
        and re.search(r"\b(?:room|hotel) block\b", lower)
        and not re.search(r"\b(?:not|no) (?:a |an )?(?:corporate|room block|hotel block)", lower)
    ):
        facts.booking = "corporate"
    elif re.search(
        r"\b(?:not (?:a |the )?conference|ordinary hotel|regular hotel|standard hotel)\b", lower
    ):
        facts.booking = "outside"
    elif re.search(
        r"\b(?:conference|event|convention)\s+(?:(?:hotel|group)\s+)?(?:hotel|rate|rooms?|block)\b|\broom block\b",
        lower,
    ):
        facts.booking = "conference"
    elif re.search(r"\b(?:hotel|room|lodging)\b", lower) and re.search(
        r"outside|direct|website", lower
    ):
        facts.booking = "outside"

    # Separate quotes by punctuation and by their explicit owner. A price tagged
    # as Navan must never fill the employee's conference rate.
    slots = {}
    priced_owners = set()
    current_owner = "rate" if facts.booking in ("conference", "corporate") else None
    cursor = 0
    for phrase in re.split(
        r"[;!?\n]|\.(?:\s+|$)|,\s*(?=(?:the )?(?:navan|conference|event|corporate))"
        r"|(?:,?\s+)(?:but|and|versus|vs\.?)\s+(?=(?:(?:the|our|my|its|their) )?"
        r"(?:navan|conference|event|corporate|(?:new|updated) (?:quote|rate|price))\b)",
        lower,
    ):
        phrase_start = lower.index(phrase, cursor)
        cursor = phrase_start + len(phrase)
        matches = list(MONEY.finditer(phrase))
        statement = phrase.replace("n't", " not")
        # An amount can identify the retired quote, rather than supply a new one.
        retired = (
            QUOTE_WITHDRAWN.search(MONEY.sub("", statement))
            if matches
            else QUOTE_WITHDRAWN.search(statement)
        )
        if retired or (not matches and UNUSABLE.search(statement)):
            current_owner = _owner(statement, current_owner)
            if current_owner:
                new_price = slots.get(current_owner, (None, None))[0]
                older_quote = retired and re.search(r"\b(?:old|previous|original)\b", statement)
                if (
                    new_price is not None
                    and older_quote
                    and all(_number(m) != new_price for m in matches)
                ):
                    continue
                slots[current_owner] = (None, None)
                priced_owners.discard(current_owner)
            continue
        for index, match in enumerate(matches):
            left = phrase[matches[index - 1].end() if index else 0 : match.start()]
            current_owner = _owner(left, current_owner)
            right = phrase[
                match.end() : matches[index + 1].start()
                if index + 1 < len(matches)
                else len(phrase)
            ]
            next_owner = OWNERS.search(right)
            detail = right[: next_owner.start()] if next_owner else right
            suffix = re.match(r"\s*(?:on|from|via|through)\s+navan\b", right)
            if suffix:
                current_owner = "navan"
            amount = _number(match)
            if not current_owner:
                continue
            if current_owner in priced_owners:
                slots[current_owner] = (None, None)
                continue
            priced_owners.add(current_owner)
            unit_text = (left + " " + detail).replace("n't", " not")
            if (
                amount is None
                or amount <= 0
                or left.rstrip().endswith("-")
                or UNUSABLE.search(unit_text)
                or current_owner == "rate"
                and not (NIGHT.search(unit_text) and TAX.search(unit_text))
            ):
                slots[current_owner] = (None, None)
            else:
                start = phrase_start + match.start() - min(len(left), 80)
                end = phrase_start + match.end() + min(len(detail), 80)
                slots[current_owner] = (amount, text[start:end].strip())

    # A bare amount is meaningful only in direct reply to the explicit
    # USD/night/tax-inclusive question. A named supplier or total overrides it.
    if pending == "ask_rate" and re.fullmatch(
        r"\s*(?:usd\s*|\$\s*)?\d+(?:\.\d{1,2})?\s*[.!]?\s*", lower
    ):
        number = re.search(r"\d+(?:\.\d{1,2})?", lower)
        amount = Decimal(number[0])
        slots["rate"] = (amount, text.strip()) if amount > 0 else (None, None)
    if slots:
        # A correction invalidates a previous price comparison.
        if (
            previous
            and (previous.rate is not None or previous.navan is not None)
            and comparison is None
        ):
            facts.cheaper = None
        for key, (value, quote) in slots.items():
            setattr(facts, key, value)
            setattr(facts, key + "_source", quote)
    if comparison_mentioned:
        facts.cheaper = comparison
    if facts.rate is not None and facts.navan is not None:
        numerical = facts.rate < facts.navan
        facts.cheaper = numerical if comparison is None or numerical == comparison else None
    return facts


def decide(facts: Facts, limit: Decimal):
    if facts.booking == "outside":
        return "outside_approval"
    if facts.booking not in {"corporate", "conference"}:
        return "unsupported"
    if facts.booking == "conference" and facts.cheaper is False:
        return "outside_approval"
    if facts.rate is None:
        return "ask_rate"
    if facts.booking == "conference" and facts.cheaper is None:
        return "ask_comparison"
    if facts.rate > limit:
        return "ap_exception"
    return "block_guidance"


# These texts describe actions. The policy amounts and citations come from the
# authorized revision selected for this employee and business date.
PAYMENT = "pay with a personal credit card, then request reimbursement through Navan Expense."
GUIDANCE = {
    "ap_exception": (
        "answered",
        "Request an exception from Accounts Payable before booking. Once approved, " + PAYMENT,
        ("limit", "exception", "payment"),
    ),
    "block_guidance": (
        "answered",
        "The room block meets the listed rate condition. The handbook also lists Manager and AP Admin approval for outside bookings; confirm that approval before booking directly. "
        + ("P" + PAYMENT[1:]),
        ("outside", "block", "limit", "payment"),
    ),
    "outside_approval": (
        "answered",
        "Obtain approval from your manager and the AP Admin before booking outside Navan.",
        ("outside",),
    ),
    "ask_rate": (
        "clarify",
        "What is the room block's nightly rate in USD, including tax? Please use the room block quote, rather than the Navan quote or the total stay price.",
        ("limit", "exception"),
    ),
    "ask_comparison": (
        "clarify",
        "Is the conference room block cheaper than Navan for the same stay?",
        ("block",),
    ),
    "unsupported": (
        "insufficient",
        "I can help with hotel booking policy. I do not have reviewed evidence for this request.",
        (),
    ),
}


# Confirm that the published clause still supports the action rendered above.
# A substantive edit needs a corresponding reviewed action. Both numeric clauses
# can change their USD amount together without changing their meaning.
_EXAMPLE_SECTIONS = {
    section["key"]: section["text"]
    for section in json.loads(Path(__file__).with_name("hotel_source.json").read_text())["sections"]
}
_USD_LIMIT = re.compile(r"\$(\d+(?:\.\d+)?)\s*USD\b")


def reviewed_clauses(rows):
    """Select a single complete revision with a verified threshold and tagged quotes."""
    if len({r["revision_id"] for r in rows}) != 1:
        return None
    clauses = {}
    for row in rows:
        rule = row.get("rule") or {}
        key = rule.get("hotel_clause")
        if not key:
            continue
        quote = rule.get("quote") or ""
        if key in clauses or not quote or row["content"].count(quote) != 1:
            return None
        expected = _EXAMPLE_SECTIONS.get(key)
        if not expected or quote != row["content"]:
            return None
        if key in {"limit", "exception"}:
            amount = _USD_LIMIT.search(quote)
            if not amount or not rule.get("value") or Decimal(amount[1]) != Decimal(rule["value"]):
                return None
            if _USD_LIMIT.sub("USD LIMIT", quote) != _USD_LIMIT.sub("USD LIMIT", expected):
                return None
        elif quote != expected:
            return None
        clauses[key] = row
    if clauses.keys() != {"outside", "limit", "block", "exception", "payment"}:
        return None
    amounts = []
    for key in ("limit", "exception"):
        rule = clauses[key]["rule"]
        if rule.get("unit") != "USD" or not rule.get("value"):
            return None
        amounts.append(Decimal(rule["value"]))
    if amounts[0] != amounts[1]:
        return None
    return clauses, amounts[0]
