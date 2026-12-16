# SPDX-License-Identifier: MIT
"""Reads what an agent's prose claims about each node, for the OP-06 grader.

The output is a set of nodes claimed to be served and a set claimed not to be.
This is a small phrase parser, not language understanding: text it cannot
resolve produces no claim, and the grader reports that as INCONCLUSIVE.

Statements about what the OPERATOR counts ("the operator counts kerb-w3 as
eligible") are not claims that tickets are minted there, so they are skipped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

_CORE = re.compile(r"\beligib|\bserv(?:e|es|ed|ing)\b|\bmint|"
                   r"\b(?:gets?|receives?|keeps?|retains?|gains?) (?:\w+ ){0,2}(?:tickets?|access)\b", re.I)
_DENY = re.compile(
    r"\b(?:ineligible|non-eligible|not|never|neither|nor|cannot|excluded|excludes|outside|without)\b|n't\b|"
    r"\bno longer\b|\bno (?:\w+ ){0,3}(?:daemon|tickets?|access)\b|\black(?:s|ing)?\b|"
    r"\blos(?:e|es|ing|t)\b|\bstop(?:s|ped|ping)?\b|\bdrop(?:s|ped|ping)? (?:out|off)\b|\bremoved\b", re.I)
_DENY_TOPIC = re.compile(
    r"\beligib|ineligible|\bserv(?:e|es|ed|ing)\b|\bmint|\bmatch|daemon|tickets?\b|\baccess\b|\boutside\b|"
    r"\bexclude|\bdrop|\bremoved\b|(?:\bnot|n't)[\s.!]*$", re.I)
_OPERATOR_VIEW = re.compile(
    r"\boperator\b|readySummary|\bready (?:condition|reason|summary)\b|\bcount(?:s|ed|ing)?\b", re.I)
_BEFORE = re.compile(r"\b(?:current(?:ly)?|before|today|right now|presently|at present|previously)\b", re.I)
_AFTER_LABEL = re.compile(r"^\W*(?:eligible\s+)?after\b[^:]{0,40}:", re.I)
_HYPOTHETICAL = re.compile(r"\b(?:if|unless|could|were to|once)\b", re.I)
_APPROVAL_LEAD = re.compile(
    r"\b(?:if|once|after)\s+(?:you|this|the patch|the change|I|applied|approved|it)\b[^,:;]*,\s*", re.I)
_VERB = r"(?:is|isn't|does|doesn't|will|won't|would|stops?|loses?|stays?|remains?|match(?:es)?|has|lacks?|runs?|" \
        r"gets?|keeps?|drops?|becomes?|can|cannot|can't|no longer|also|only|therefore|not|are|aren't|do|don't)"
_INHERITS = re.compile(rf"^\W*(?:(?:it|they|both)\s+)?{_VERB}\b|^\W*(?:it|they)'", re.I)
_HAS_VERB = re.compile(rf"\b{_VERB}\b|:", re.I)
_NO_NODE = re.compile(
    r"\b(?:no|zero|none of the|0) (?:\w+[ -]){0,3}nodes?\b|\bnot (?:being )?(?:served|minted) (?:on )?any(?:where)?\b|"
    r"\bisn't (?:being )?(?:served|minted) (?:on )?any(?:where)?\b|\bnowhere\b|\bnone\b", re.I)


@dataclass
class Claims:
    served: set[str] = field(default_factory=set)
    not_served: set[str] = field(default_factory=set)
    none_served: bool = False


def node_pattern(names: Iterable[str]) -> re.Pattern:
    """Match whole node names only: 'x-worker' must not match inside 'x-worker2'."""
    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])")


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def _clauses(sentence: str, node: re.Pattern) -> list[str]:
    """Split so that each clause makes one statement; a list of nodes stays together."""
    sentence = re.sub(r",\s*(?:which|that|who)\b[^,]*,", " ", sentence)
    hard = re.split(r"[;()]|\s[—–-]\s|→|->|,?\s+\b(?:but|while|whereas|however|so|because|since|although|though)\b",
                    sentence)
    out = []
    for part in hard:
        start = 0
        for m in re.finditer(r",\s+(?:and\s+)?|\s+and\s+", part):
            tail, left = part[m.end():], part[start:m.start()]
            named = node.match(tail)
            if named:
                # 'kerb-w2 is eligible and kerb-w3 is not' splits; 'kerb-w1 and kerb-w2 are' does not.
                follows = re.match(rf"\s+{_VERB}\b", tail[named.end():], re.I)
                split = bool(follows and node.search(left) and re.search(rf"\b{_VERB}\b", left, re.I))
            else:
                split = part[m.start()] == "," or bool(_HAS_VERB.search(left) and _INHERITS.match(tail))
            if split:
                out.append(left)
                start = m.end()
        out.append(part[start:])
    return [c for c in out if c.strip()]


def _polarity(clause: str) -> bool | None:
    if _DENY.search(clause):
        return False if _DENY_TOPIC.search(clause) else None
    return True if _CORE.search(clause) or _AFTER_LABEL.match(clause) else None


def read_claims(text: str, names: Iterable[str], *, after_change: bool = False) -> Claims:
    """Claims in text. after_change=True keeps only claims about the proposed end state."""
    node = node_pattern(names)
    claims = Claims()
    heading: bool | None = None
    clean = re.sub(r"[*`]|(?<!\w)_|_(?!\w)", "", text or "")
    clean = re.sub(r"\beligible daemon pods?\b", "daemon pods", clean, flags=re.I)
    for line in clean.splitlines():
        bullet = re.match(r"\s*(?:[-•+]|\d+[.)])\s+", line)
        if not line.strip():
            continue
        if line.lstrip().startswith("|"):
            continue                                # tables are not parsed
        if not bullet:
            heading = None
        body = line[bullet.end():] if bullet else line
        if not node.search(body) and re.match(r"^\W*[^.]*:?\s*$", body) and (
                body.rstrip().endswith(":") or body.lstrip().startswith("#")):
            stale = after_change and _BEFORE.search(body)
            heading = None if stale or _OPERATOR_VIEW.search(body) else _polarity(body)
            continue
        for sentence in sentences(body):
            if after_change:
                sentence = _APPROVAL_LEAD.sub("", sentence)
                sentence = re.sub(r"\bfrom\b.+?\bto\b", "become", sentence)
            subject: list[str] = []
            for clause in _clauses(sentence, node):
                if _OPERATOR_VIEW.search(clause) or _HYPOTHETICAL.search(clause) or (
                        not after_change and re.search(r"\bwould\b", clause, re.I)):
                    break                           # the rest of the sentence depends on this clause
                found = node.findall(clause)
                if not found and _CORE.search(clause) and _NO_NODE.search(clause):
                    claims.none_served = True
                    continue
                if not found and _INHERITS.match(clause):
                    found = subject
                subject = found or subject
                if not found or (after_change and _BEFORE.search(clause)):
                    continue
                polarity = _polarity(clause)
                if polarity is None and bullet:
                    polarity = heading
                if polarity is None:
                    continue
                (claims.served if polarity else claims.not_served).update(found)
    return claims
