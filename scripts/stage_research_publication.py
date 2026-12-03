"""Stage an append-only catalog candidate. No process or installed catalog changes."""
import argparse
from copy import deepcopy
from pathlib import Path
import re

from app.services.dated_research_model import digest, encoded
from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_saved_research import load_saved_research, read_pinned
from app.services.unified_run_artifacts import durable_bytes, durable_json


def stage_publication(*, base, addition, ticker, generation, destination):
    if not re.fullmatch(r"(?:[0-9]{6}|[A-Z][A-Z0-9.-]{0,11})", ticker):
        raise ValueError("exact_publication_ticker_required")
    if not re.fullmatch(r"MODEL_[A-Z][A-Z0-9_]{0,30}", generation):
        raise ValueError("exact_publication_generation_required")
    current, isolated = (read_pinned(pin) for pin in (base, addition))
    entry = isolated["research"][ticker][generation]
    if isolated["research"] != {ticker: {generation: entry}} or set(entry) != {"input", "accepted", "stock"}:
        raise ValueError("one_isolated_producer_entry_required")
    if generation in current["research"].get(ticker, {}):
        raise ValueError("catalog_existing_generation_conflict")
    load_saved_research(entry, ticker)
    origin = plain_path(Path(addition["path"])).parent
    destination = plain_path(Path(destination))
    if destination == origin or destination.is_relative_to(origin):
        raise ValueError("publication_staging_must_be_separate")
    sources = {}
    for kind, pin in entry.items():
        if pin is None and kind == "stock":
            continue
        path = plain_path(Path(pin["path"]))
        if not path.is_relative_to(origin):
            raise ValueError("isolated_producer_entry_path_mismatch")
        data = path.read_bytes()
        if digest(data) != pin["sha256"]:
            raise ValueError("isolated_producer_bytes_changed")
        sources[kind] = (path.name, data)
    if len({name for name, _ in sources.values()}) != len(sources):
        raise ValueError("isolated_producer_alias")
    destination.mkdir(mode=0o700, exist_ok=False)
    assets = destination / "entry"
    assets.mkdir(mode=0o700)
    forwarded = {"stock": None}
    for kind, (name, data) in sources.items():
        copy = assets / name
        durable_bytes(copy, data, exclusive=True)
        forwarded[kind] = {"path": str(copy), "sha256": entry[kind]["sha256"]}
    load_saved_research(forwarded, ticker)
    merged = deepcopy(current)
    merged["research"].setdefault(ticker, {})[generation] = forwarded
    catalog = destination / "CATALOG.json"
    durable_json(catalog, merged, exclusive=True)
    return dict(status="ISOLATED_CATALOG_STAGED", ticker=ticker, research_reference=generation,
                retained_catalog=base, addition=addition, entry=forwarded,
                staged_catalog={"path": str(catalog), "sha256": digest(catalog.read_bytes())}, NO_SEND=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--base-sha256", required=True)
    parser.add_argument("--addition", required=True)
    parser.add_argument("--addition-sha256", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    result = stage_publication(base={"path":args.base,"sha256":args.base_sha256},
        addition={"path":args.addition,"sha256":args.addition_sha256}, ticker=args.ticker,
        generation=args.generation,destination=args.destination)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
