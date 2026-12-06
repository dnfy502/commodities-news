#!/usr/bin/env python3
"""Keyword lists used to tag commodity-news items.

These lists are the whole tagging model -- there is no ML here. The report
prints them verbatim so the tagging can be argued with.

Matching is case-insensitive with word boundaries (\\b), so "gold" matches
"gold price" but not "goldman". A small exclusion list stops "oil" matching
"palm oil" / "olive oil" and "crude" matching unrelated senses.
"""

# commodity -> list of keyword regexes
COMMODITY_KEYWORDS = {
    "gold": [
        r"gold", r"bullion", r"xau", r"sovereign gold bond", r"gold etf",
        r"gold rate", r"gold price", r"precious metal",
    ],
    "silver": [
        r"silver", r"xag", r"silver price", r"silver etf", r"silver institute",
    ],
    "copper": [
        r"copper", r"lme copper", r"comex copper", r"copper cathode",
        r"copper concentrate", r"copper mine", r"copper smelter", r"hindalco",
        r"vedanta", r"freeport",
    ],
    "crude": [
        r"crude", r"brent", r"wti", r"oil", r"opec", r"petroleum", r"barrel",
        r"diesel", r"gasoline", r"petrol", r"refinery", r"aramco", r"sour crude",
    ],
}

MACRO_KEYWORDS = {
    "fed": [
        r"fed", r"federal reserve", r"fomc", r"powell", r"rate cut", r"rate hike",
        r"interest rate", r"monetary policy", r"central bank",
    ],
    "dollar": [
        r"dollar", r"dxy", r"greenback", r"usd", r"rupee", r"currency",
        r"forex", r"exchange rate",
    ],
    "china": [
        r"china", r"chinese", r"beijing", r"pboc", r"yuan", r"renminbi",
        r"stimulus", r"property crisis",
    ],
    "opec": [
        r"opec", r"opec\+", r"aramco", r"saudi", r"oil ministers",
    ],
    "geopolitics": [
        r"war", r"sanction", r"tariff", r"conflict", r"geopolitical",
        r"red sea", r"houthi", r"russia", r"ukraine", r"israel", r"iran",
        r"middle east", r"election", r"coup", r"embargo",
    ],
    "inventories": [
        r"inventor", r"stockpile", r"crude stocks", r"eia report", r"api report",
        r"warehouse", r"lme stocks", r"comex stocks", r"draw", r"build",
        r"supply glut", r"stock data",
    ],
}

# keyword matches suppressed when these phrases occur in the same text
EXCLUSIONS = [
    (r"\boil\b", [r"palm oil", r"olive oil", r"essential oil", r"hair oil",
                  r"cooking oil", r"oilseed", r"mustard oil", r"edible oil"]),
    (r"\bdraw\b", [r"drawdown", r"drawing", r"draw up", r"draw on"]),
    (r"\bbuild\b", [r"building", r"built", r"buildup of debt"]),
]

ALL_LABELS = list(COMMODITY_KEYWORDS) + list(MACRO_KEYWORDS)


def keyword_table_markdown() -> str:
    out = []
    for kind, groups in (("Commodity", COMMODITY_KEYWORDS), ("Macro", MACRO_KEYWORDS)):
        for label, terms in groups.items():
            pretty = ", ".join(f"`{t}`" for t in terms)
            out.append(f"| {kind} | **{label}** | {pretty} |")
    return "\n".join(out)
