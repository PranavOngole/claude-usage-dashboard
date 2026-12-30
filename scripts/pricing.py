"""Point-in-time cost stamping for the usage builders.

Rates live in data/pricing.json as dated periods. cost_for(day, ...) prices
a day's usage with the rates in effect ON that day, and the builders stamp
the result into the data file as est_cost. The page displays the stamp, so
a future rate change (a new period appended to pricing.json) never
re-prices history, while a correction to a past period (a price cut found
late) does reach it on the next build.
"""

import json
from pathlib import Path
from zoneinfo import ZoneInfo

# Usage is grouped into days in ONE fixed zone, never the Mac's current one.
# Builders keep the larger count per day, so when the Mac moved to India time
# usage shifted dates and was counted twice (about $8.4K, found 2026-12-30).
DAY_ZONE = ZoneInfo("America/Chicago")

PRICING_PATH = Path(__file__).resolve().parent.parent / "data" / "pricing.json"

_cfg = {}
_periods = []
_mtime = None


def _load():
    """(Re)load pricing.json when it changes on disk, so long-running
    processes (the live tracker) never keep pricing stale rates."""
    global _cfg, _periods, _mtime
    m = PRICING_PATH.stat().st_mtime
    if m == _mtime:
        return
    with open(PRICING_PATH) as f:
        _cfg = json.load(f)
    # Newest first, so the first period at-or-before the day wins.
    _periods = sorted(_cfg["periods"], key=lambda p: p["effective_from"], reverse=True)
    _mtime = m


_load()


def _rates_for(day, model):
    """Return [input, output] $/M for the period covering `day` (YYYY-MM-DD)."""
    _load()
    for period in _periods:
        if period["effective_from"] <= day:
            rates = period["rates"]
            # Longest matching prefix wins (claude-opus-4-8 over claude-opus-4).
            best = None
            for prefix, r in rates.items():
                if model.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
                    best = (prefix, r)
            if best:
                return best[1]
    return None


def _cache_read_mult(day, model):
    """Longest-prefix per-model override of cache_read_multiplier. A
    period's own overrides apply from its effective_from on and carry into
    later periods (Sonnet 5.5 cache reads dropped to 0.05x on 2026-10-07)."""
    ov = dict(_cfg.get("cache_read_multiplier_overrides", {}))
    for period in reversed(_periods):
        if period["effective_from"] > day:
            break
        ov.update(period.get("cache_read_multiplier_overrides", {}))
    best = None
    for prefix, m in ov.items():
        if model.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, m)
    return best[1] if best else _cfg["cache_read_multiplier"]


def cost_for(day, model, uncached, cache_read, cc_5m, cc_1h, output, long=None):
    """Estimated cost in dollars for one day/model bucket; None if the model
    has no published rate (the page falls back to its own estimate)."""
    r = _rates_for(day, model)
    if r is None:
        return None
    inp, out = r
    cost = (
        uncached * inp
        + cache_read * inp * _cache_read_mult(day, model)
        + cc_5m * inp * _cfg["cache_write_5m_multiplier"]
        + cc_1h * inp * _cfg["cache_write_1h_multiplier"]
        + output * out
    )
    cost += _long_context_extra(model, inp, out, _cache_read_mult(day, model), long)
    cost /= 1e6
    return round(cost, 6)


def _long_context_extra(model, inp, out, read_mult, long):
    """OpenAI bills a whole request at higher rates once its input passes the
    threshold. `long` holds the tokens of those requests (already included in
    the totals), so only the premium is added here."""
    cfg = _cfg.get("long_context")
    if not long or not cfg or model in cfg["exclude"]:
        return 0
    if not model.startswith(tuple(cfg["models"])):
        return 0
    inputs = (long.get("uncached_input_tokens") or 0) * inp
    inputs += (long.get("cache_read_input_tokens") or 0) * inp * read_mult
    return (inputs * (cfg["input_multiplier"] - 1)
            + (long.get("output_tokens") or 0) * out * (cfg["output_multiplier"] - 1))


def stamp_bucket(bucket):
    """(Re)stamp est_cost on every result in a day bucket. Restamping all
    rows, not just new ones, is what lets a corrected past period reach
    days whose source logs are gone (2026-10-21: GPT-5.6 Sol's 8/21 price
    cut was missing, and those Codex days survive only in the data file)."""
    day = bucket["starting_at"][:10]
    for r in bucket.get("results", []):
        cc = r.get("cache_creation") or {}
        r["est_cost"] = cost_for(
            day,
            r.get("model") or "unknown",
            r.get("uncached_input_tokens") or 0,
            r.get("cache_read_input_tokens") or 0,
            cc.get("ephemeral_5m_input_tokens") or 0,
            cc.get("ephemeral_1h_input_tokens") or 0,
            r.get("output_tokens") or 0,
            r.get("long_context"),
        )
    return bucket
