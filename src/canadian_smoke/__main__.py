"""One-shot persistent forecast collection; no background polling."""
import argparse
import asyncio
import json
import logging
import sys
from datetime import timedelta
from .collector import CollectionPolicy, ForecastCollector, estimate_cost
from .storage import JSONStore
import aiohttp
from . import GeoMetClient, GeoMetError, Location

async def run(args) -> int:
    async with aiohttp.ClientSession() as session:
        client = GeoMetClient(session, connect_timeout=args.connect_timeout,
                              total_timeout=args.total_timeout, concurrency=args.concurrency)
        location = Location(args.latitude, args.longitude)
        if getattr(args, "cache", None) is not None:
            if args.hours > 6 and not (args.acknowledge_large_horizon or args.cache_only or args.dry_run):
                raise ValueError("Live horizons above six require --acknowledge-large-horizon")
            estimate_cost(args.hours, args.refreshes_per_day, installations=args.installations)
            policy = CollectionPolicy(horizon=args.hours, max_requests=args.max_requests,
                                      daily_requests=args.daily_requests,
                                      stale_after=timedelta(hours=args.stale_after_hours))
            collector = ForecastCollector(client, JSONStore(args.cache), policy=policy)
            result = await collector.collect(location, cache_only=args.cache_only,
                                             dry_run=args.dry_run, force=args.force)
            print(json.dumps({"requests": result.to_dict()["requests"],
                              "estimate": estimate_cost(args.hours, args.refreshes_per_day,
                                                        installations=args.installations)}), file=sys.stderr)
        else:
            # Only when called from code without a cache (the command line always sets
            # --cache): fetch six hours directly, without the cache or request limits.
            result = await client.six_hours(location)
    payload = json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)
    print(payload)
    times = [item.datetime.isoformat() for item in result.forecast]
    print(f"Run: {result.model_run}; coverage: {times[0] if times else 'none'} to {times[-1] if times else 'none'}; status: {result.status}; stale: {result.stale}", file=sys.stderr)
    return 0 if result.status == "ok" and not result.stale else 2 if result.status == "partial" or result.stale else 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latitude", type=float, required=True)
    parser.add_argument("--longitude", type=float, required=True)
    parser.add_argument("--hours", type=int, choices=range(1, 74), default=6)
    parser.add_argument("--connect-timeout", type=float, default=5)
    parser.add_argument("--total-timeout", type=float, default=20)
    parser.add_argument("--concurrency", type=int, choices=[1, 2], default=2)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--cache", default=".smoke-cache.json")
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Plan using cached metadata; no GeoMet calls")
    parser.add_argument("--force", action="store_true", help="Refresh metadata subject to safety cooldowns")
    parser.add_argument("--acknowledge-large-horizon", action="store_true")
    parser.add_argument("--max-requests", type=int, default=24)
    parser.add_argument("--daily-requests", type=int, default=200)
    parser.add_argument("--stale-after-hours", type=float, default=24)
    parser.add_argument("--refreshes-per-day", type=int, default=2)
    parser.add_argument("--installations", type=int, default=1)
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING)
    try:
        return asyncio.run(run(args))
    except (GeoMetError, ValueError, OSError) as exc:
        print(json.dumps({"status": "unavailable", "error": getattr(exc, "code", "invalid_argument"), "message": "Cache filesystem operation failed" if isinstance(exc, OSError) else str(exc)}))
        return 3

if __name__ == "__main__":
    sys.exit(main())
