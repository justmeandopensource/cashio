"""Find the record a person means by a name.

The first of these that finds anything decides:

1. the id, when the text is only digits
2. the whole name, ignoring case, spacing and punctuation
3. a part of the name
4. every word is the start of a word of the name or of its context (the owner,
   or a category's group and type), and at least one is in the name

One record found is the match. Several are returned for the caller to choose
from. With none, the most similar names are returned as suggestions, never as
the match.
"""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.models.model import Account, Category, MutualFund, Tag
from app.repositories import transaction_crud
from app.schemas.resolve_schema import Candidate, Kind, Resolution

LABELS = {
    Kind.store: transaction_crud.get_distinct_stores,
    Kind.location: transaction_crud.get_distinct_locations,
}
LEDGER_KINDS = frozenset({Kind.account, Kind.fund, *LABELS})

MAX_LISTED = 20
MAX_SIMILAR = 5
SIMILAR_ENOUGH = 0.7


def _plain(text: str) -> str:
    """``Marks & Spencer's`` → ``marks and spencers``."""
    text = re.sub(r"['’`]", "", text.casefold()).replace("&", " and ")
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _spaced(text: str) -> str:
    return " ".join(text.casefold().split())


@dataclass
class _Entry:
    candidate: Candidate
    context: str = ""
    plain: str = field(init=False)
    words: list[str] = field(init=False)
    context_words: list[str] = field(init=False)

    def __post_init__(self) -> None:
        self.plain = _plain(self.candidate.name)
        self.words = self.plain.split()
        self.context_words = _plain(self.context).split()


def _entries(db: Session, user_id: int, ledger_id: int | None, kind: Kind) -> list[_Entry]:
    if kind in LABELS:  # most used first
        return [
            _Entry(Candidate(id=None, name=row["name"], count=row["count"]))
            for row in LABELS[kind](db, ledger_id)
        ]
    if kind is Kind.account:
        rows = db.execute(
            select(Account.account_id, Account.name, Account.owner)
            .where(Account.ledger_id == ledger_id)
            .order_by(Account.name, Account.account_id)
        )
        return [
            _Entry(Candidate(id=pk, name=name, owner=owner), owner or "")
            for pk, name, owner in rows
        ]
    if kind is Kind.fund:
        rows = db.execute(
            select(MutualFund.mutual_fund_id, MutualFund.name, MutualFund.owner, MutualFund.plan)
            .where(MutualFund.ledger_id == ledger_id)
            .order_by(MutualFund.name, MutualFund.mutual_fund_id)
        )
        return [
            _Entry(
                Candidate(id=pk, name=name, owner=owner, plan=plan),
                f"{owner or ''} {plan or ''}",
            )
            for pk, name, owner, plan in rows
        ]
    if kind is Kind.category:
        parent = aliased(Category)
        rows = db.execute(
            select(
                Category.category_id, Category.name, Category.type, Category.is_group, parent.name
            )
            .outerjoin(parent, parent.category_id == Category.parent_category_id)
            .where(Category.user_id == user_id)
            .order_by(Category.name, Category.category_id)
        )
        return [
            _Entry(
                Candidate(id=pk, name=name, type=type_, is_group=is_group, parent=group),
                f"{type_} {group or ''}",
            )
            for pk, name, type_, is_group, group in rows
        ]
    rows = db.execute(select(Tag.tag_id, Tag.name).where(Tag.user_id == user_id).order_by(Tag.name))
    return [_Entry(Candidate(id=pk, name=name)) for pk, name in rows]


def _word_match(entry: _Entry, words: list[str]) -> bool:
    in_name = [any(w.startswith(word) for w in entry.words) for word in words]
    return any(in_name) and all(
        found or any(w.startswith(word) for w in entry.context_words)
        for word, found in zip(words, in_name)
    )


def _similarity(entry: _Entry, plain: str) -> float:
    """1.0 for equal; the better of comparing whole names and word by word."""

    def ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b, autojunk=False).ratio()

    words = plain.split()
    if not entry.words or not words:
        return 0.0
    if set(entry.words) <= set(words):
        return 0.9  # "Tesco Express" when only "Tesco" exists
    in_name = [max(ratio(word, known) for known in entry.words) for word in words]
    if max(in_name) < SIMILAR_ENOUGH:  # the context alone does not make a name similar
        return ratio(plain, entry.plain)
    by_word = sum(
        max([score, *(ratio(word, known) for known in entry.context_words)])
        for word, score in zip(words, in_name)
    ) / len(words)
    return max(ratio(plain, entry.plain), by_word)


def _find(entries: list[_Entry], kind: Kind, text: str) -> tuple[str | None, list[_Entry]]:
    if text.isdecimal() and kind not in LABELS and kind is not Kind.tag:
        # Never a part of a name: a wrong id must not turn into another record.
        found = [e for e in entries if str(e.candidate.id) == text]
        return ("id" if found else None), found

    plain, words = _plain(text), _plain(text).split()
    for same in (
        lambda e: e.candidate.name == text,
        lambda e: _spaced(e.candidate.name) == _spaced(text),
        lambda e: plain and e.plain == plain,
    ):
        if found := [e for e in entries if same(e)]:
            # Spellings of one store: the most used one.
            return "name", found[:1] if kind in LABELS else found
    if not plain:
        return None, []
    if found := [e for e in entries if plain in e.plain]:
        return "partial", found
    if found := [e for e in entries if _word_match(e, words)]:
        return "partial", found
    scored = [(score, e) for e in entries if (score := _similarity(e, plain)) >= SIMILAR_ENOUGH]
    scored.sort(key=lambda pair: -pair[0])
    return ("similar" if scored else None), [e for _, e in scored[:MAX_SIMILAR]]


def resolve(db: Session, user_id: int, ledger_id: int | None, kind: Kind, q: str) -> Resolution:
    text = q.strip()
    if kind is Kind.tag:
        text = text.removeprefix("#")
    found_by, found = _find(_entries(db, user_id, ledger_id, kind), kind, text)
    candidates = [e.candidate for e in found]
    return Resolution(
        match=candidates[0] if len(candidates) == 1 and found_by != "similar" else None,
        found_by=found_by,
        candidates=candidates[:MAX_LISTED],
        total=len(candidates),
    )
