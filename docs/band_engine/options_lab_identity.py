"""The Options Lab T0 control, run locally on real data: dump a replay's summary, trades and equity as JSON, and compare two.

Why: every phase from 2 to 8 must show that, with its switches off, the Options Lab control gives the same trades as
`zerodha_backend`. A run on the deployed backend uses the deployed code, so it cannot test a branch. This script runs the
same `replay()` the Options Lab runs, on the branch you have checked out, against the read-only market-data database.

Needs the read-only database (`REMOTE_FEATURE_DB_URL`, the `app_ro` role in `.env.example`) to be reachable from where it runs.
It only reads. From the repo root, in the test image (pass the URL in, do not write it to a file):

    docker run --rm -v "$PWD":/app -w /app -e REMOTE_FEATURE_DB_URL="$REMOTE_FEATURE_DB_URL" \\
        finflock-backend-test:local python -I docs/band_engine/options_lab_identity.py run /app/t0_<branch>.json \\
        --params-file c1_parameters.json --timeframe 5m --from 2026-08-20 --to 2026-12-10 --capital 100000

`c1_parameters.json` is the frozen `parameters` of the C1 run (`GET .../backtest/runs/<id>/` on the deployed backend, field
`parameters`) or the C1 instance's (`GET strategy-instances/<id>/`). Without `--params-file` the script uses the preset for
`--key` / `--profile` from `apps.intelligence.prediction.studies.setups()`, which is a stand-in for C1, not C1.

Run it once on `zerodha_backend` and once on the branch (same arguments, same day: the database is append-only but a late
ingestion can add rows), then:

    python -I docs/band_engine/options_lab_identity.py compare t0_zerodha_backend.json t0_<branch>.json

The comparison ignores only the additive keys the band phases add (`band_id`, `entry_band_id`, `exit_band_id`, `locked_profit_exec_rs`) and prints
the first differences. Exit code 0 means identical, 1 means different.
"""
import argparse
import json
import os
import sys
from decimal import Decimal

ADDITIVE = {"band_id", "entry_band_id", "exit_band_id", "locked_profit_exec_rs"}


def _strip(value):
    if isinstance(value, dict):
        return {key: _strip(item) for key, item in value.items() if key not in ADDITIVE}
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def _differences(left, right, path="", limit=20):
    out = []
    if type(left) is not type(right):
        return [f"{path}: {left!r} != {right!r}"]
    if isinstance(left, dict):
        for key in sorted(set(left) | set(right)):
            if key not in left or key not in right:
                out.append(f"{path}/{key}: only in {'first' if key in left else 'second'}")
            else:
                out += _differences(left[key], right[key], f"{path}/{key}", limit)
            if len(out) >= limit:
                break
    elif isinstance(left, list):
        if len(left) != len(right):
            out.append(f"{path}: {len(left)} items != {len(right)} items")
        for index, (a, b) in enumerate(zip(left, right)):
            out += _differences(a, b, f"{path}[{index}]", limit)
            if len(out) >= limit:
                break
    elif left != right:
        out.append(f"{path}: {left!r} != {right!r}")
    return out[:limit]


def compare(first, second):
    a, b = _strip(json.load(open(first))), _strip(json.load(open(second)))
    # Which code made the file is recorded, and is expected to differ.
    for item in (a, b):
        item.pop("meta", None)
    found = _differences(a, b)
    if found:
        print(f"DIFFERENT ({len(found)} shown, limit 20):")
        print("\n".join(found))
        return 1
    print(f"IDENTICAL: {a['summary']['trades']} trades, net {a['summary']['net_pnl']}, "
          f"max drawdown {a['summary']['max_drawdown']}, {a['summary']['sessions_replayed']} sessions")
    return 0


def run(reader, args, parameters=None):
    """Replay with `reader`. Split out so a test can hand it a fixture reader."""
    from apps.backtest.replay.runner import ReplayConfig, replay, summarise

    config = ReplayConfig(
        symbol=args.symbol, definition_key=args.key, parameters=parameters, timeframe=args.timeframe,
        capital=Decimal(str(args.capital)), cost_multiplier=Decimal(str(args.cost_multiplier)),
    )
    from datetime import date

    sessions = reader.completed_sessions(date.fromisoformat(args.date_from), date.fromisoformat(args.date_to))
    strategy, equity = replay(config, reader, sessions, keep_decisions=args.decisions)
    summary = summarise(strategy, equity, config.capital)
    return {
        "meta": {"key": args.key, "timeframe": args.timeframe, "from": args.date_from, "to": args.date_to,
                 "capital": str(config.capital), "sessions": [s.isoformat() for s in sessions], "parameters": parameters},
        "summary": summary, "warnings": strategy.warnings, "trades": strategy.trades, "equity": equity,
        **({"decisions": strategy.decisions} if args.decisions else {}),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("run")
    one.add_argument("out")
    one.add_argument("--key", default="RPS_OPTIONS_AUTO_SELECTOR")
    one.add_argument("--profile", default="NEUTRAL")
    one.add_argument("--timeframe", default="5m")
    one.add_argument("--symbol", default="NIFTY")
    one.add_argument("--from", dest="date_from", default="2026-08-20")
    one.add_argument("--to", dest="date_to", default="2026-12-10")
    one.add_argument("--capital", default="100000")
    one.add_argument("--cost-multiplier", default="1")
    one.add_argument("--params-file", help="JSON: the frozen parameters of the C1 run or instance")
    one.add_argument("--decisions", action="store_true", help="also keep every bar's decision (large)")
    two = sub.add_parser("compare")
    two.add_argument("first")
    two.add_argument("second")
    args = parser.parse_args(argv)
    if args.command == "compare":
        return compare(args.first, args.second)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.test_settings")
    sys.path.insert(0, os.getcwd())
    import django

    django.setup()
    if args.params_file:
        parameters = json.load(open(args.params_file))
        source = f"file {args.params_file}"
    else:
        from apps.intelligence.prediction.studies import setups

        match = [p for key, profile, tf, p in setups() if (key, profile, tf) == (args.key, args.profile, args.timeframe)]
        if not match:
            sys.exit(f"no preset for {args.key} / {args.profile} / {args.timeframe}")
        parameters, source = match[0], "preset (a stand-in for C1)"
    from apps.backtest.replay.data import TimescaleReader

    # The test settings blank the URL, so a run reads it from the environment. The reader opens every connection read-only.
    reader = TimescaleReader(url=os.environ.get("REMOTE_FEATURE_DB_URL") or None)
    try:
        result = run(reader, args, parameters)
    finally:
        reader.close()
    result["meta"]["parameters_source"] = source
    json.dump(result, open(args.out, "w"), indent=1, sort_keys=True, default=str)
    s = result["summary"]
    print(f"{s['trades']} trades, net {s['net_pnl']} ({s['return_pct']}%), max drawdown {s['max_drawdown']} "
          f"({s['max_drawdown_pct']}%), {s['sessions_replayed']} sessions; parameters from {source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
