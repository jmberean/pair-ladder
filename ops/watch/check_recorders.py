"""Read-only freshness check for the background recorders (Gemini audit #19).

For each recorder's newest Parquet file, print its age (file modification time). A file
older than 120 s is stale, and so is a table with no files. Exit 0 when all are fresh, 1
otherwise. It never starts, stops or signals a process.

    uv run python ops/watch/check_recorders.py

Checked: the BRTI proxy stream (with the constituents used in its newest row), the Coinbase
signal trades and ticker, and the US btc-5m books and trades.
"""
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
STALE_S = 120.0


@dataclass
class Check:
    name: str
    path: Path | None
    age_s: float | None
    detail: str
    stale: bool


def newest(table_dir):
    """Newest finished .parquet under a table dir (the writer renames .tmp into place)."""
    files = list(table_dir.glob("**/*.parquet")) if table_dir.is_dir() else []
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def brti_detail(constituents):
    def detail(path):
        try:
            col = pl.read_parquet(path, columns=["n_used"])["n_used"]
        except Exception as e:  # a bad file is a finding, not a crash
            return f"unreadable: {e}"
        if col.len() == 0:
            return "empty file"
        n = int(col[-1])
        flag = "" if n >= constituents else "  LOW: fewer constituents than configured"
        return f"n_used {n}/{constituents}{flag}"

    return detail


def check_table(name, table_dir, now, stale_s=STALE_S, detail=None):
    path = newest(table_dir)
    if path is None:
        return Check(name, None, None, f"no files under {table_dir}", stale=True)
    age = now - path.stat().st_mtime
    text = detail(path) if detail else ""
    return Check(name, path, age, text, stale=age > stale_s)


def run_checks(data_root, now, constituents, stale_s=STALE_S):
    data_root = Path(data_root)
    return [
        check_table("brti_proxy_ws", data_root / "index/btc-usd/brti_proxy_ws", now, stale_s,
                    brti_detail(constituents)),
        check_table("signals coinbase trades", data_root / "signals/coinbase/trades", now,
                    stale_s),
        check_table("signals coinbase ticker", data_root / "signals/coinbase/ticker", now,
                    stale_s),
        check_table("us btc-5m books", data_root / "us/btc-5m/books", now, stale_s),
        check_table("us btc-5m trades", data_root / "us/btc-5m/trades", now, stale_s),
    ]


def report(checks):
    lines = []
    for c in checks:
        status = "STALE" if c.stale else "ok   "
        if c.age_s is None:
            lines.append(f"{status} {c.name:<26} {c.detail}")
            continue
        where = c.path.name if c.path is not None else ""
        extra = f"  {c.detail}" if c.detail else ""
        lines.append(f"{status} {c.name:<26} age {c.age_s:7.0f} s  {where}{extra}")
    stale = sum(c.stale for c in checks)
    lines.append("all fresh" if stale == 0 else f"{stale} stale or missing")
    return "\n".join(lines)


def exit_code(checks):
    return 1 if any(c.stale for c in checks) else 0


def main(argv=None, now=None):
    cfg = tomllib.loads((REPO / "config/research.toml").read_text())
    data_root = REPO / cfg["data"]["root"]
    constituents = len(cfg["brti"]["exchanges"])
    checks = run_checks(data_root, time.time() if now is None else now, constituents)
    print(report(checks))
    return exit_code(checks)


if __name__ == "__main__":
    sys.exit(main())
