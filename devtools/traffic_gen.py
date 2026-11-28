"""Synthetic checkout traffic for the demo.

  python traffic_gen.py --url http://localhost:8000 --rps 3

Runs until Ctrl+C; prints a rolling success ratio every 10s.
"""

import argparse
import asyncio
import random
import time

import httpx

SKUS = ["nimbus-scooter", "nimbus-buds", "nimbus-watch"]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8002")
    ap.add_argument("--rps", type=float, default=3.0)
    args = ap.parse_args()

    ok = fail = 0
    last_report = time.monotonic()
    interval = 1.0 / max(args.rps, 0.1)

    print(f"traffic: {args.rps} req/s -> {args.url}  (Ctrl+C to stop)")
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            loop_start = time.monotonic()
            try:
                resp = await client.post(
                    f"{args.url}/api/checkout",
                    json={"sku": random.choice(SKUS), "quantity": 1},
                )
                if resp.status_code < 300:
                    ok += 1
                else:
                    fail += 1
            except httpx.HTTPError:
                fail += 1
            if loop_start - last_report >= 10:
                total = ok + fail
                print(f"  traffic: {total} requests · success {ok}/{total} "
                      f"({100.0 * ok / max(total, 1):.1f}%)")
                last_report = loop_start
            sleep_for = interval - (time.monotonic() - loop_start)
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\ntraffic stopped")
