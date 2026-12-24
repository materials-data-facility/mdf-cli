#!/usr/bin/env python3
"""Run ``mdf context`` over every public MDF dataset and write one JSON line each.

Read only: datasets come from the public search index without signing in, and
folders are read with the service client in MDF_CLIENT_ID / MDF_CLIENT_SECRET.
Without one, only the public records are read. About 2 minutes for 1,000 datasets.

    python scripts/extract_context.py --out context.jsonl
    python scripts/extract_context.py --out context.jsonl --only mdr_item_1321

Run it again to redo only the datasets missing from the file. The output holds
quotes from authors' files: keep it out of git.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterator, List

import globus_sdk

from mdf.core import context, explore
from mdf.core.exceptions import AuthRequired

#: The original MDF index. Search it, never write to it.
PRODUCTION_INDEX = "1a57bbe5-5272-477f-9d31-343b8258b7a5"


def public_datasets() -> Iterator[Dict[str, Any]]:
    """Every dataset record in the production index that an anonymous visitor can see."""
    query = {
        "q": "*",
        "filters": [{"type": "match_any", "field_name": "mdf.resource_type", "values": ["dataset"]}],
        "limit": 100,
    }
    client = globus_sdk.SearchClient()
    for page in client.paginated.post_search(PRODUCTION_INDEX, query):
        for result in page["gmeta"]:
            yield result["entries"][0]["content"]


def as_card(record: Dict[str, Any]) -> Dict[str, Any]:
    dc, mdf = record.get("dc") or {}, record.get("mdf") or {}
    titles, descriptions = dc.get("titles") or [], dc.get("descriptions") or []
    return {
        "source_id": mdf.get("source_name") or mdf.get("source_id"),
        "version": str(mdf.get("version") or ""),
        "title": (titles[0].get("title") if titles else "") or "",
        "description": " ".join(d.get("description") or "" for d in descriptions),
        "keywords": [s.get("subject") for s in dc.get("subjects") or [] if s.get("subject")],
        "data_sources": [(record.get("data") or {}).get("endpoint_path") or ""],
    }


def newest(cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def order(card: Dict[str, Any]) -> List[int]:
        return [int(part) if part.isdigit() else 0 for part in card["version"].split(".")]

    latest: Dict[str, Dict[str, Any]] = {}
    for card in cards:
        old = latest.get(card["source_id"])
        if old is None or order(card) > order(old):
            latest[card["source_id"]] = card
    return list(latest.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="JSON Lines file to add to")
    parser.add_argument("--only", action="append", default=[], help="only this source_id (repeatable)")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    done = set()
    if args.out.exists():
        done = {json.loads(line)["source_id"] for line in args.out.read_text("utf-8").splitlines()}
    cards = [card for card in newest([as_card(r) for r in public_datasets()]) if card["source_id"] not in done]
    if args.only:
        cards = [card for card in cards if card["source_id"] in args.only]

    try:
        transfer = explore.transfer_client(allow_user_login=False)
    except AuthRequired:
        transfer = None
        print("No service client: reading public records only.", file=sys.stderr)
    token = explore.service_data_token() if transfer else None

    def read(card: Dict[str, Any]) -> Dict[str, Any]:
        try:
            root = explore.root_of(card)
        except explore.ExploreError:
            root = None
        return context.dataset_context(card, root, transfer, token)

    with ThreadPoolExecutor(args.workers) as pool, args.out.open("a", encoding="utf-8") as out:
        for result in pool.map(read, cards):
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(f"{len(cards)} datasets read, {len(done)} already in {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
