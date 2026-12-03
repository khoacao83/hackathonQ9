"""
CLI: rank the files most likely responsible for a bug.

    python -m assembly_line.localize --project demo_project --query "transfer ignores the fee"
    python -m assembly_line.localize --project demo_project --sbfl-only
"""
import argparse
import json
import sys

from assembly_line.localize.locate import locate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m assembly_line.localize")
    parser.add_argument("--project", required=True)
    parser.add_argument("--query", default="", help="Bug description / task / error text")
    parser.add_argument("--tests", nargs="+", default=None, help="pytest targets for SBFL")
    parser.add_argument("--no-sbfl", action="store_true", help="Skip running tests (retrieval only)")
    parser.add_argument("--sbfl-only", action="store_true", help="Ignore the query; SBFL only")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    parser.add_argument("--top", type=int, default=5)
    args = parser.parse_args(argv)

    result = locate(
        args.project,
        query="" if args.sbfl_only else args.query,
        use_sbfl=not args.no_sbfl,
        test_targets=args.tests,
    )
    data = result.to_dict(limit=args.top)
    if args.json:
        print(json.dumps(data, indent=2))
        return 0 if result.top else 1

    if not result.candidates:
        print("No candidates (no query matches and no failing tests).")
        return 1
    print(f"Query: {args.query or '-'}")
    for i, cand in enumerate(data["candidates"], 1):
        sig = ", ".join(f"{k}={v}" for k, v in cand.items() if k.endswith("_rank"))
        print(f"{i:>2}. {cand['path']:<45} score={cand['score']:.5f}  ({sig})")
    sbfl = data["sbfl"]
    if sbfl and sbfl["ran"] and sbfl["top_functions"]:
        print("\nMost suspicious functions (Ochiai):")
        for item in sbfl["top_functions"]:
            print(f"    {item['score']:.3f}  {item['file']}::{item['symbol']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
