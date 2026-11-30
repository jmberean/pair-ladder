"""Load per-environment TOML config. Parameters live here, never in code (CLAUDE.md)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Product:
    name: str
    asset: str
    slug_prefix: str
    tenor_s: int
    time_edges: tuple[int, ...]

    def slug(self, window_start: int) -> str:
        return f"{self.slug_prefix}-{window_start}"

    def window_starts(self, start_ts: int, end_ts: int) -> list[int]:
        """Window starts aligned to the tenor with start_ts <= ws < end_ts."""
        first = -(-start_ts // self.tenor_s) * self.tenor_s
        return list(range(first, end_ts, self.tenor_s))


def load(env: str = "research", path: Path | None = None) -> dict:
    p = path or CONFIG_DIR / f"{env}.toml"
    with p.open("rb") as f:
        return tomllib.load(f)


def product(cfg: dict, name: str) -> Product:
    try:
        raw = cfg["products"][name]
    except KeyError as e:
        known = ", ".join(cfg.get("products", {}))
        raise SystemExit(f"unknown product {name!r}; known: {known}") from e
    return Product(
        name=name,
        asset=raw["asset"],
        slug_prefix=raw["slug_prefix"],
        tenor_s=int(raw["tenor_s"]),
        time_edges=tuple(int(x) for x in raw["time_edges"]),
    )
