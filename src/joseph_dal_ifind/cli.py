"""Explicit live acquisition and pinned-only offline replay commands."""

import argparse
import json
from datetime import date, datetime, time
from pathlib import Path

from joseph_dal.exceptions import RevisionVerificationError

from .model import CandidateSet
from .revision import publish_contract_day, replay_contract_day, replay_sample


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="joseph-ifind")
    subcommands = parser.add_subparsers(dest="command", required=True)
    publish = subcommands.add_parser("publish", help="acquire and publish one private sample")
    publish.add_argument("sample_dir", type=Path)
    publish.add_argument("--trade-date", required=True, type=date.fromisoformat)
    publish.add_argument("--start", required=True, type=time.fromisoformat, help="China local time")
    publish.add_argument("--end", required=True, type=time.fromisoformat, help="China local time")
    publish.add_argument(
        "--candidates",
        type=Path,
        required=True,
        help="JSON candidate set with trade_date, basis and contracts",
    )
    publish.add_argument("--contract", help="explicit physical iFinD contract from the day's list")
    publish.add_argument("--historical-database", action="store_true")
    replay = subcommands.add_parser(
        "replay", help="read a sample using the independently saved pins"
    )
    _replay_arguments(replay)
    publish_day = subcommands.add_parser(
        "publish-contract-day", help="acquire and publish one physical CFFEX contract-day row"
    )
    publish_day.add_argument("sample_dir", type=Path)
    publish_day.add_argument("--trade-date", required=True, type=date.fromisoformat)
    publish_day.add_argument("--contract", required=True, help="physical iFinD contract code")
    publish_day.add_argument("--historical-database", action="store_true")
    replay_day = subcommands.add_parser(
        "replay-contract-day", help="read a verified contract-day revision offline"
    )
    _replay_arguments(replay_day)
    constituents = subcommands.add_parser(
        "publish-index-constituents", help="acquire one private dated index constituent sample"
    )
    constituents.add_argument("sample_dir", type=Path)
    constituents.add_argument("--trade-date", required=True, type=date.fromisoformat)
    constituents.add_argument("--index", required=True, help="canonical index code")
    args = parser.parse_args(argv)
    try:
        if args.command == "replay":
            sample = replay_sample(args.sample_dir, expected_pins_sha256=args.expected_pins_sha256)
            print(sample.model_dump_json())
        elif args.command == "replay-contract-day":
            day = replay_contract_day(
                args.sample_dir, expected_pins_sha256=args.expected_pins_sha256
            )
            print(day.model_dump_json())
        elif args.command == "publish-index-constituents":
            from joseph_api import resolve_auth

            from .index_constituents import publish as publish_constituents
            from .provider import IfindProvider

            provider = IfindProvider(credentials=resolve_auth(IfindProvider.auth))
            sample = provider.acquire_index_constituents(args.index, args.trade_date)
            revision = publish_constituents(sample, args.sample_dir)
            print(
                json.dumps(
                    {
                        "revision_id": revision.revision_id,
                        "rows": len(sample["observation"]["membership"]["members"]),
                    }
                )
            )
        elif args.command == "publish-contract-day":
            _publish_contract_day(args)
        else:
            _publish(args)
    except (OSError, RuntimeError, ValueError, RevisionVerificationError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    return 0


def _replay_arguments(replay: argparse.ArgumentParser) -> None:
    replay.add_argument("sample_dir", type=Path)
    replay.add_argument(
        "--expected-pins-sha256",
        required=True,
        metavar="HEX",
        help="SHA-256 recorded independently when the sample was published",
    )


def _publish(args: argparse.Namespace) -> None:
    from joseph_api import resolve_auth

    from .client import SHANGHAI
    from .provider import IfindProvider

    if args.start.tzinfo is not None or args.end.tzinfo is not None:
        raise ValueError("enter --start and --end as local times without an offset")
    start = datetime.combine(args.trade_date, args.start, SHANGHAI)
    end = datetime.combine(args.trade_date, args.end, SHANGHAI)
    candidates = CandidateSet.model_validate_json(args.candidates.read_bytes(), strict=True)
    provider = IfindProvider(credentials=resolve_auth(IfindProvider.auth))
    provider.acquire(
        args.trade_date,
        start,
        end,
        candidates=candidates,
        contract=args.contract,
        historical_database=args.historical_database,
    )
    pins = provider.publish(args.sample_dir)
    print(json.dumps({"pins_sha256": pins.sha256(), "pins": pins.model_dump(mode="json")}))


def _publish_contract_day(args: argparse.Namespace) -> None:
    from joseph_api import resolve_auth

    from .provider import IfindProvider

    provider = IfindProvider(credentials=resolve_auth(IfindProvider.auth))
    sample = provider.acquire_contract_day(
        args.trade_date, args.contract, historical_database=args.historical_database
    )
    pins = publish_contract_day(sample, args.sample_dir)
    print(json.dumps({"pins_sha256": pins.sha256(), "pins": pins.model_dump(mode="json")}))


if __name__ == "__main__":
    raise SystemExit(main())
