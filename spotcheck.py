#!/usr/bin/env python3
"""Draw a reproducible stratified sample of tags for hand verification.

Usage:
    python3 spotcheck.py --n 30            # print the sample to judge by hand
    python3 spotcheck.py --n 30 --json     # machine-readable, for saving verdicts

Sampling is stratified by label and seeded, so the same 30 rows come out on
every run and the accuracy figure in the report can be reproduced exactly.
"""
from __future__ import annotations

import argparse
import json
import random

import db

SEED = 20261116


def sample(con, n: int) -> list[dict]:
    labels = [r["label"] for r in con.execute(
        "SELECT label, COUNT(*) c FROM item_tags GROUP BY label ORDER BY c ASC")]
    rng = random.Random(SEED)

    # one slot per label first (rarest labels get guaranteed representation),
    # then fill the remainder from the full pool
    picks: list[dict] = []
    seen: set[int] = set()
    for label in labels:
        rows = con.execute(
            "SELECT t.item_id, t.label, t.keywords, i.title, i.desc_text, i.feed_name "
            "FROM item_tags t JOIN smoke_items i ON i.id=t.item_id WHERE t.label=? "
            "ORDER BY t.item_id", (label,)).fetchall()
        if not rows:
            continue
        r = rng.choice(rows)
        picks.append(dict(r))
        seen.add(r["item_id"])

    pool = con.execute(
        "SELECT t.item_id, t.label, t.keywords, i.title, i.desc_text, i.feed_name "
        "FROM item_tags t JOIN smoke_items i ON i.id=t.item_id ORDER BY t.item_id").fetchall()
    pool = [dict(r) for r in pool]
    rng.shuffle(pool)
    for r in pool:
        if len(picks) >= n:
            break
        if r["item_id"] in seen:
            continue
        picks.append(r)
        seen.add(r["item_id"])
    return picks[:n]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    con = db.connect()
    rows = sample(con, a.n)
    if a.json:
        print(json.dumps(rows, indent=1, default=str))
        return
    for i, r in enumerate(rows, 1):
        desc = (r["desc_text"] or "").strip().replace("\n", " ")[:150]
        print(f"[{i:02d}] {r['label']:12} <- {r['keywords']}")
        print(f"     feed : {r['feed_name']}")
        print(f"     title: {(r['title'] or '')[:120]}")
        print(f"     desc : {desc}")
        print()


if __name__ == "__main__":
    main()
