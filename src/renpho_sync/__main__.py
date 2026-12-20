"""renpho-sync: Renpho (through a friend "reader" account) -> Health Assistant.

python -m renpho_sync                    the service: a pass every RENPHO_SYNC_INTERVAL_SECONDS
python -m renpho_sync once [--backfill]  one pass now (--backfill re-reads from
                                         RENPHO_SYNC_BACKFILL_SINCE and retries the
                                         catalog at once; still idempotent)
python -m renpho_sync check              validate the settings

Settings come from the environment (README.md, "Configuration").
"""

from __future__ import annotations

import argparse
import logging
import sys

from renpho_sync import __version__, telemetry
from renpho_sync.metrics import Metrics, serve
from renpho_sync.sync import Config, locked_pass, run_forever

NOT_CONFIGURED = "not configured: %s"
log = logging.getLogger("renpho_sync")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="renpho-sync")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run a pass every interval (the default)")
    once = sub.add_parser("once", help="run one pass now")
    once.add_argument(
        "--backfill",
        action="store_true",
        help="re-read from RENPHO_SYNC_BACKFILL_SINCE and retry missing definitions now",
    )
    sub.add_parser("check", help="validate the settings, then exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _check(cfg: Config) -> int:
    if problems := cfg.problems():
        for problem in problems:
            log.error(NOT_CONFIGURED, problem)
        return 2
    log.info("configuration ok: Renpho (%s) -> %s", cfg.renpho_url, cfg.ha_url)
    return 0


def _once(cfg: Config, metrics: Metrics, *, backfill: bool) -> int:
    if problems := cfg.problems():
        log.error(NOT_CONFIGURED, "; ".join(problems))
        return 2
    try:
        return 0 if locked_pass(cfg, metrics, backfill=backfill) else 1
    finally:
        telemetry.shutdown()  # flush the pass's spans and metrics before exiting


def _serve(cfg: Config, metrics: Metrics) -> int:
    serve(metrics, cfg.metrics_port)
    log.info(
        "renpho-sync: Renpho -> %s every %ds; metrics on :%d",
        cfg.ha_url,
        cfg.interval_seconds,
        cfg.metrics_port,
    )
    run_forever(cfg, metrics)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    # One line per HTTP call (a backfill makes thousands) stays out of the logs; the
    # spans already carry every call.
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = Config.from_env()
    if args.command == "check":
        return _check(cfg)
    metrics = Metrics()
    telemetry.setup(metrics)
    if args.command == "once":
        return _once(cfg, metrics, backfill=args.backfill)
    return _serve(cfg, metrics)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
