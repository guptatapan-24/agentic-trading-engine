"""Command line: normal, --check-only, --once, --discard-scratch --yes."""
from __future__ import annotations

import argparse
import logging
import sys
import threading

from . import __version__
from .api import BackendClient
from .checks import NO_DATA_MESSAGE, Checks
from .dropbox_listing import ListingDropboxAcquirer
from .redact import Redactor, RedactingFilter
from .runner_config import ConfigError, load_config
from .service_loop import HeartbeatLoop, claim_loop
from .workflow import RunnerState, Workflow, default_deps, revision_warning
from . import files

log = logging.getLogger("ingestion_runner")


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m ingestion_runner", description="NFO ingestion runner")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-only", action="store_true",
                      help="print every check, the latest DB date and pending dates, then exit without claiming")
    mode.add_argument("--once", action="store_true", help="claim at most one run, perform it, then exit")
    mode.add_argument("--discard-scratch", action="store_true",
                      help="MOVE the retained scratch Parquet to quarantine (never deletes); needs --yes")
    parser.add_argument("--yes", action="store_true", help="confirm --discard-scratch")
    parser.add_argument("--env-file", help="runner env file (default: ENV_FILE or ingestion_runner/.env)")
    parser.add_argument("--idle-timeout", type=float, default=0.0,
                        help="with --once: give up after this many seconds without a run (0 = wait)")
    return parser


def _setup_logging(redactor):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(redactor))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def _fmt(value):
    return value.isoformat() if value else "none"


def check_only(cfg, checks, out=print):
    results = checks.run_all_fresh()
    out(f"ingestion_runner {__version__}  runner_id={cfg.runner_id}  env_file={cfg.env_file}")
    for name, result in results.items():
        latency = f" ({result.latency_ms} ms)" if result.latency_ms is not None else ""
        out(f"  [{'OK  ' if result.ok else 'FAIL'}] {name:8s} {checks.redactor.text(result.detail)}{latency}")
    out(f"latest DB session : {_fmt(checks.latest_db_date)}" + ("" if checks.latest_db_date else f"  ({NO_DATA_MESSAGE})"))
    out(f"Dropbox newest    : {_fmt(checks.dropbox_newest_date)}")
    out(f"pending dates     : {', '.join(checks.pending_dates) or 'none'}")
    warning = revision_warning()
    out("code revision    : " + (f"WARNING {warning}" if warning else "git HEAD readable"))
    for path in files.retained_scratch(cfg.scratch_dir):
        out(f"retained scratch  : {path.name}")
    return 0 if all(r.ok for r in results.values()) else 1


def discard_scratch(cfg, confirmed, out=print):
    found = files.retained_scratch(cfg.scratch_dir)
    if not found:
        out("No retained scratch file.")
        return 0
    if not confirmed:
        out("Retained scratch: " + ", ".join(p.name for p in found))
        out("Re-run with --yes to MOVE it into " + str(cfg.quarantine_dir) + " (nothing is deleted).")
        return 2
    for path in found:
        target = files.quarantine_path(path, cfg.quarantine_dir, "moved by --discard-scratch --yes")
        out(f"moved {path.name} -> {target}")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.env_file, require_backend=not (args.check_only or args.discard_scratch))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    redactor = Redactor(cfg.secrets())
    _setup_logging(redactor)
    cfg.input_dir.mkdir(parents=True, exist_ok=True)
    cfg.scratch_dir.mkdir(parents=True, exist_ok=True)
    if args.discard_scratch:
        return discard_scratch(cfg, args.yes)
    lister = ListingDropboxAcquirer()
    checks = Checks(cfg, lister, redactor)
    if args.check_only:
        return check_only(cfg, checks)

    warning = revision_warning()
    if warning:
        log.warning(warning)
    api = BackendClient(cfg)
    state = RunnerState()
    heartbeat = HeartbeatLoop(cfg, api, checks, state)
    workflow = Workflow(cfg, api, checks, redactor, default_deps(lister), state)
    checks.start()
    heartbeat.start()
    log.info("runner %s started (%s); waiting for a requested run", cfg.runner_id, __version__)
    try:
        claim_loop(cfg, api, heartbeat, workflow, once=args.once, idle_timeout=args.idle_timeout, stop=threading.Event())
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        checks.stop()
        heartbeat.stop()
    return 0
