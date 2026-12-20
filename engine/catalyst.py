"""Catalyst classification by keyword rules (SPEC §11, v1). An AI classifier can replace this later.

classify(headlines) -> {"primary": category, "all": [categories], "matches": {category: [keywords]}}
Categories follow the spec list; "sympathy move" is set by the scorer (same industry or shared keywords with
today's movers), and "no identifiable news" when nothing matches.
"""
from __future__ import annotations

import re

# Order = priority when a headline matches several categories.
RULES: list[tuple[str, list[str]]] = [
    ("offerings and dilution filings", [
        r"\boffering\b", r"registered direct", r"\bpipe\b", r"private placement", r"at[- ]the[- ]market",
        r"\batm (program|facility|offering)\b", r"\bwarrants?\b", r"equity line", r"purchase agreement",
        r"shelf registration", r"\bs-1\b", r"\bs-3\b", r"\bf-1\b", r"\bf-3\b", r"\b424b", r"convertible notes?",
        r"priced? (an? )?(underwritten|public)", r"securities purchase agreement"]),
    ("going-concern or delisting notice", [
        r"going concern", r"delist", r"deficiency (letter|notice)", r"non-?compliance", r"minimum bid price",
        r"stockholders'? equity requirement"]),
    ("reverse split", [r"reverse (stock )?split", r"share consolidation"]),
    ("M&A and buyouts", [
        r"\bmerger\b", r"\bacquisition\b", r"\bacquire[sd]?\b", r"buyout", r"take[- ]private", r"tender offer",
        r"definitive agreement to be acquired", r"to be acquired"]),
    ("SPAC and merger news", [r"\bspac\b", r"business combination", r"blank[- ]check"]),
    ("FDA and clinical results", [
        r"\bfda\b", r"clinical", r"phase (1|2|3|i|ii|iii)\b", r"topline", r"\btrial\b", r"breakthrough therapy",
        r"fast track", r"orphan drug", r"\bpdufa\b", r"\bnda\b", r"\bbla\b", r"approval", r"510\(k\)", r"\bemea?\b"]),
    ("earnings and guidance", [
        r"earnings", r"quarter(ly)? results", r"\bq[1-4]\b", r"revenue", r"guidance", r"\beps\b",
        r"fiscal (year|20\d\d)", r"financial results", r"preliminary results"]),
    ("contracts, partnerships and government or defense awards", [
        r"contract", r"partnership", r"collaborat", r"\bawarded?\b", r"purchase order", r"department of defense",
        r"\bdod\b", r"\barmy\b", r"\bnavy\b", r"air force", r"government", r"agreement with", r"strategic alliance",
        r"distribution agreement", r"licens(e|ing) agreement"]),
    ("uplisting and listing changes", [r"uplist", r"approved for listing", r"begin trading on (the )?nasdaq",
                                       r"listing on (the )?(nasdaq|nyse)"]),
    ("short-seller report", [r"short[- ]seller", r"short report", r"hindenburg", r"muddy waters", r"citron",
                             r"spruce point", r"culper", r"wolfpack"]),
    ("patent and IP news", [r"\bpatent", r"intellectual property", r"\bip portfolio"]),
    ("AI, crypto and other hype themes", [
        r"\bai\b", r"artificial intelligence", r"machine learning", r"\bgpu\b", r"data cent(er|re)", r"bitcoin",
        r"\bcrypto", r"blockchain", r"ethereum", r"\btoken\b", r"quantum", r"nuclear", r"drone", r"\bev\b",
        r"robot", r"space", r"treasury (strategy|reserve)"]),
    ("insider buying", [r"insider (buy|purchas)", r"\bceo (buys|purchases)\b", r"director (buys|purchases)",
                        r"form 4"]),
    ("index inclusion", [r"(added|join|inclusion) (to|in) (the )?(s&p|russell|nasdaq-100|index)", r"russell (2000|3000|microcap)"]),
]

COMPILED = [(cat, [re.compile(p, re.I) for p in pats]) for cat, pats in RULES]

DILUTION_WORDS = re.compile(r"offering|warrant|registered direct|at[- ]the[- ]market|private placement|"
                            r"convertible|equity line|shelf|424b|s-3|s-1", re.I)


def classify(headlines: list[str]) -> dict:
    matches: dict[str, list[str]] = {}
    for h in headlines:
        for cat, pats in COMPILED:
            for p in pats:
                m = p.search(h or "")
                if m:
                    matches.setdefault(cat, [])
                    if m.group(0).lower() not in matches[cat]:
                        matches[cat].append(m.group(0).lower())
    order = [c for c, _ in RULES]
    cats = sorted(matches, key=order.index)
    return {"primary": cats[0] if cats else "no identifiable news", "all": cats or ["no identifiable news"],
            "matches": matches}


def keywords(headlines: list[str]) -> set[str]:
    """Distinctive words for sympathy matching (shared catalyst keywords between movers)."""
    stop = set("the a an and or of to for in on with by at from as is are be its it this that inc corp ltd "
               "company announces announced reports report shares stock new update".split())
    out = set()
    for h in headlines:
        for w in re.findall(r"[a-z][a-z0-9\-]{3,}", (h or "").lower()):
            if w not in stop:
                out.add(w)
    return out
