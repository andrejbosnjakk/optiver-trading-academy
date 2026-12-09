"""Read-only European option values using the team's book context and replay clock."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Greeks:
    price: float
    delta: float   # per unit of spot or index level
    gamma: float | None
    vega: float    # per 1.0 change in annualized volatility


def option_value(spot, strike, tau, rate, vol, kind):
    """No-dividend Black-Scholes; years to expiry and annual rates in decimals."""
    if kind not in ("CALL", "PUT"):
        raise ValueError("unknown option kind")
    if not all(math.isfinite(x) for x in (spot, strike, tau, rate, vol)):
        raise ValueError("nonfinite pricing input")
    if min(spot, strike, vol) <= 0 or tau < 0:
        raise ValueError("positive spot, strike and volatility, and nonnegative time required")

    sign = 1 if kind == "CALL" else -1
    if tau == 0:
        call_delta = 0.5 if spot == strike else float(spot > strike)
        return Greeks(max(sign * (spot - strike), 0.0), call_delta - (kind == "PUT"),
                      None if spot == strike else 0.0, 0.0)

    root_t = math.sqrt(tau)
    width = vol * root_t
    d1 = (math.log(spot / strike) + rate * tau) / width + width / 2
    d2 = d1 - width
    n1 = 0.5 * math.erfc(-sign * d1 / math.sqrt(2))
    n2 = 0.5 * math.erfc(-sign * d2 / math.sqrt(2))
    density = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    price = sign * (spot * n1 - strike * math.exp(-rate * tau) * n2)
    return Greeks(max(0.0, price), sign * n1, density / (spot * width), spot * density * root_t)


def _name(value):
    return getattr(value, "name", value)


def _index_expiry(d):
    if d.index_id is None or not isinstance(d.expiry, datetime):
        return None
    expiry = d.expiry if d.expiry.tzinfo else d.expiry.replace(tzinfo=timezone.utc)
    return d.index_id, expiry


class OptionValuation:
    """Discover contracts from metadata and price them once per book context."""
    def __init__(self, defs, volatility, default_rate):
        if not math.isfinite(volatility) or volatility <= 0:
            raise ValueError("option volatility must be finite and positive")
        self.volatility = volatility
        self.competition = False
        self.default_rate = default_rate
        futures = {}
        for iid, d in sorted(defs.items()):
            if _name(d.instrument_type) == "INDEX_FUTURE" and _index_expiry(d) is not None:
                futures.setdefault(_index_expiry(d), []).append(iid)
        self.sources = {}
        for iid, d in sorted(defs.items()):
            typ = _name(d.instrument_type)
            if typ == "STOCK_OPTION":
                self.sources[iid] = [d.base_instrument_id] if d.base_instrument_id in defs else []
            elif typ == "INDEX_OPTION":
                self.sources[iid] = futures.get(_index_expiry(d), [])
        self.inputs = sorted(set(self.sources).union(s for src in self.sources.values() for s in src))
        self.rows = {}
        self._context = None

    def mark(self, iid, ctx):
        """Value a single contract from the supplied book and clock."""
        d = ctx.defs[iid]
        kind = _name(d.option_kind)
        rate = self.default_rate if d.interest_rate is None else d.interest_rate
        vol = getattr(d, "index_volatility", None)
        vol = self.volatility if vol is None else vol
        if self.competition:
            rate = 0.03
            vol = 1.5 if _name(d.instrument_type) == "INDEX_OPTION" else 3.0
        bid, ask = ctx.best(iid, "bid", True), ctx.best(iid, "ask", True)
        row = dict(timestamp_ns=ctx.now, instrument=iid, underlying=d.base_instrument_id or d.index_id,
                   expiry=d.expiry, strike=d.strike, kind=kind, rate=rate, volatility=vol,
                   reference=None, spot=None, tau=None, bid=bid[0] if bid else None,
                   ask=ask[0] if ask else None, fair=None, delta=None, gamma=None, vega=None,
                   hedge_delta=None, status="ok")
        if not isinstance(d.expiry, datetime) or d.strike is None or kind not in ("CALL", "PUT"):
            return dict(row, status="invalid option metadata")
        tau = row["tau"] = ctx.tau(iid)
        if tau < 0 or getattr(d, "expired", False):
            return dict(row, status="expired")
        if not self.sources[iid]:
            return dict(row, status="missing underlying or same-expiry index future")
        for source in self.sources[iid]:
            h = ctx.defs[source]
            if getattr(h, "paused", False) or getattr(h, "expired", False):
                continue
            if self.competition:
                reference_price = ctx.option_reference(source)
                if reference_price is None or not math.isfinite(reference_price) or reference_price <= 0:
                    continue
            else:
                b, a = ctx.best(source, "bid", True), ctx.best(source, "ask", True)
                if not (b and a and 0 < b[0] <= a[0] and math.isfinite(a[0])):
                    continue
                reference_price = (b[0] + a[0]) / 2
            try:
                discount = 1.0
                if _name(h.instrument_type) == "INDEX_FUTURE":
                    carry = self.default_rate if h.interest_rate is None else h.interest_rate
                    discount = math.exp(-carry * ctx.tau(source))
                spot = reference_price * discount
                row.update(reference=source, spot=spot)
                g = option_value(spot, d.strike, tau, rate, vol, kind)
            except (TypeError, ValueError, OverflowError) as exc:
                return dict(row, status=str(exc))
            row.update(fair=g.price, delta=g.delta, gamma=g.gamma, vega=g.vega,
                       hedge_delta=g.delta * discount)
            return row
        return dict(row, status="no usable two-sided reference book")

    def snapshot(self, ctx):
        # Hedging and taking share a context. A newly captured context, including
        # the one used for quoting after taking, always gets fresh marks.
        if ctx is not self._context:
            self.rows = {iid: self.mark(iid, ctx) for iid in self.sources}
            self._context = ctx
        return self.rows
