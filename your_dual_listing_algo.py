import logging
import math
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Optional

from optibook.common_types import InstrumentType
from optibook.synchronous_client import Exchange

ENTRY_VOLUME = 20
ACTIVE_MAX_VOLUME = 30
QUOTE_VOLUME = 3
PASSIVE_MAX_VOLUME = 8
PASSIVE_EXTRA_EDGE_TICKS = 3
PASSIVE_IMPROVEMENT_TICKS = 4
QUOTE_SKEW_STEP = 20
QUOTE_ADD_LIMIT = 60
INVENTORY_LEAN_START = 35
MIN_EDGE_TICKS = 2
LATENCY_BUFFER_TICKS = 1
HEDGE_DEPTH_TICKS = 4
MISSED_HEDGE_RETRY = 0.10
QUOTE_MOVE_WINDOW = 0.20
QUOTE_MOVE_TICKS = 2
ENTRY_POSITION_LIMIT = 90
EXCHANGE_POSITION_LIMIT = 100
MAX_ORDERS_PER_SECOND = 20
IDLE_INTERVAL = 0.010
QUOTE_UPDATE_INTERVAL = 0.25
FILL_WAIT = 0.25
FILL_POLL_INTERVAL = 0.005
STATUS_INTERVAL = 5.0
FEEDBACK_INTERVAL = 0.10
FEEDBACK_MAX_AGE = 10.0
QUALITY_MAX_AGE = 60.0
FEEDBACK_ORDER_LIMIT = 32000
BASIS_CARRY_RATE = 0.03
BASIS_CARRY_BAND = 0.01
BASIS_CONTRACT_CAP = 12
BASIS_WIND_DOWN = timedelta(minutes=30)
BASIS_MIN_EDGE_TICKS = 3
SECONDS_PER_YEAR = 365 * 24 * 3600

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Pair:
    primary: str
    dual: str
    min_edge: float
    dual_tick: float
    primary_tick: float


@dataclass(frozen=True)
class BasisContract:
    future: str
    cash: str
    expiry: datetime
    future_tick: float
    cash_tick: float
    units: int = 1
    cash_offset: float = 0.0

    def carry(self, now, rate=BASIS_CARRY_RATE):
        years = max(0.0, (self.expiry - now).total_seconds() / SECONDS_PER_YEAR)
        return math.exp(rate * years)

    def cash_delta(self, now):
        return self.units * self.carry(now)


@dataclass(frozen=True)
class Order:
    instrument_id: str
    side: str
    price: float
    volume: int
    reason: str
    expected_edge: float = 0.0
    basis: Optional[BasisContract] = None


@dataclass(frozen=True)
class PriceLevel:
    price: float
    volume: int


@dataclass
class SideQuality:
    samples: int = 0
    edge: float = 0.0
    adverse: float = 0.0
    loss_streak: int = 0
    pause_until: float = 0.0
    updated_at: float = 0.0
    lots: int = 0
    gross: float = 0.0

    def update(self, realized, expected, volume, now):
        if now - self.updated_at >= QUALITY_MAX_AGE:
            self.samples = 0
            self.loss_streak = 0
        weight = 1.0 if self.samples == 0 else min(0.35, 0.15 + 0.01 * volume)
        self.edge += weight * (realized - self.edge)
        self.adverse += weight * (max(0.0, expected - realized) - self.adverse)
        self.samples += 1
        self.updated_at = now
        self.lots += volume
        self.gross += volume * realized
        self.loss_streak = self.loss_streak + 1 if realized < -1e-8 else 0
        if self.loss_streak >= 3:
            self.pause_until = now + 2.0
            self.loss_streak = 0

    def has_signal(self, now):
        return self.samples >= 2 and now - self.updated_at < QUALITY_MAX_AGE


@dataclass(frozen=True)
class Fill:
    side: str
    volume: int
    price: float
    order: Optional[Order]


class ExecutionFeedback:
    def __init__(self, pairs, basis=()):
        self.by_instrument = {
            instrument: pair for pair in pairs for instrument in (pair.primary, pair.dual)
        }
        self.orders = OrderedDict()
        self.instruments = sorted(set(self.by_instrument) | {
            instrument for contract in basis for instrument in (contract.future, contract.cash)
        })
        self.pending = {}
        self.netted_spread = {pair: 0.0 for pair in pairs}
        self.quality = {
            (pair, side, strategy): SideQuality()
            for pair in pairs for side in ("bid", "ask") for strategy in ("entry", "quote")
        }

    def record(self, order_id, order):
        self.orders[order.instrument_id, order_id] = order
        if len(self.orders) > FEEDBACK_ORDER_LIMIT:
            self.orders.popitem(last=False)

    def collect(self, exchange, now):
        for instrument in self.instruments:
            pair = self.by_instrument.get(instrument)
            for trade in exchange.poll_new_trades(instrument):
                order_id = getattr(trade, "order_id", None)
                logger.info(
                    "Execution %s %s %d @ %.4f | order_id=%s",
                    trade.side, instrument, trade.volume, trade.price, order_id,
                )
                order = self.orders.get((instrument, order_id))
                if pair is None or (order is not None and order.basis is not None):
                    continue
                _, fills = self.pending.setdefault(pair, (now, []))
                fills.append(Fill(
                    trade.side, trade.volume, trade.price, order
                ))
        for pair, (started, fills) in list(self.pending.items()):
            net = sum(fill.volume if fill.side == "bid" else -fill.volume for fill in fills)
            if net == 0:
                self.netted_spread[pair] += sum(
                    fill.price * fill.volume * (1 if fill.side == "ask" else -1)
                    for fill in fills
                )
                self.settle(pair, fills, now)
                del self.pending[pair]
            elif now - started >= FEEDBACK_MAX_AGE:
                logger.debug("Skipped stale execution attribution for %s", pair.primary)
                del self.pending[pair]

    def settle(self, pair, fills, now):
        if any(fill.order is None for fill in fills):
            return
        for side in ("bid", "ask"):
            entries = [
                fill for fill in fills
                if fill.side == side and fill.order.reason != "hedge"
            ]
            hedges = [
                fill for fill in fills
                if fill.side == opposite(side) and fill.order.reason == "hedge"
            ]
            volume = sum(fill.volume for fill in entries)
            strategies = {fill.order.reason.split()[0] for fill in entries}
            # Only learn from batches whose hedge cost belongs to a single strategy.
            if len(strategies) != 1 or volume != sum(fill.volume for fill in hedges):
                continue
            strategy = strategies.pop()
            direction = 1 if side == "bid" else -1
            entry_cash = sum(fill.price * fill.volume for fill in entries)
            hedge_cash = sum(fill.price * fill.volume for fill in hedges)
            realized = direction * (hedge_cash - entry_cash) / volume
            expected = sum(fill.order.expected_edge * fill.volume for fill in entries) / volume
            quality = self.quality[pair, side, strategy]
            quality.update(realized, expected, volume, now)
            logger.info(
                "Hedged %s %s %s | lots=%d | spread_usd=%.4f | per_lot=%.4f | expected=%.4f",
                pair.primary, side, strategy, volume, realized * volume, realized, expected,
            )

    def summary(self):
        return {
            f"{pair.primary}/{side}/{strategy}": {
                "matched_lots": quality.lots,
                "spread_usd": round(quality.gross, 4),
            }
            for (pair, side, strategy), quality in self.quality.items() if quality.lots
        }

    def pair_summary(self):
        attributed = {pair: 0.0 for pair in self.netted_spread}
        for (pair, _, _), quality in self.quality.items():
            attributed[pair] += quality.gross
        return {
            pair.primary: {
                "netted_usd": round(total, 4),
                "unattributed_usd": round(total - attributed[pair], 4),
            }
            for pair, total in self.netted_spread.items()
        }


class OrderBudget:
    def __init__(self):
        self.sent = deque()

    def has_room(self, now, required):
        while self.sent and now - self.sent[0] >= 1.0:
            self.sent.popleft()
        return len(self.sent) + required <= MAX_ORDERS_PER_SECOND


class HedgeMoves:
    def __init__(self):
        self.prices = {}

    def moved_against_quote(self, pair, side, price, now):
        prices = self.prices.setdefault((pair.primary, side), deque())
        while prices and now - prices[0][0] > QUOTE_MOVE_WINDOW:
            prices.popleft()
        prices.append((now, price))
        if side == "bid":
            move = max(previous for _, previous in prices) - price
        else:
            move = price - min(previous for _, previous in prices)
        return move + 1e-8 >= QUOTE_MOVE_TICKS * pair.primary_tick


def discover_pairs(instruments):
    stocks = {
        instrument_id: instrument
        for instrument_id, instrument in instruments.items()
        if instrument.instrument_type == InstrumentType.STOCK
    }
    pairs = []
    for dual in sorted(stocks):
        if dual.endswith("_DUAL"):
            primary = dual[:-len("_DUAL")]
            if primary in stocks:
                primary_tick = stocks[primary].tick_size
                dual_tick = stocks[dual].tick_size
                min_edge = MIN_EDGE_TICKS * max(primary_tick, dual_tick)
                min_edge += LATENCY_BUFFER_TICKS * primary_tick
                pairs.append(Pair(primary, dual, min_edge, dual_tick, primary_tick))
    return pairs


def price_levels(book, side):
    if book is None:
        return ()
    return (book.asks if side == "bid" else book.bids) or ()


def best_price_level(book, side):
    levels = price_levels(book, side)
    return levels[0] if levels else None


def position_room(position, side, limit):
    return limit - position if side == "bid" else limit + position


def opposite(side):
    return "ask" if side == "bid" else "bid"


def reserved_volume(quotes, side):
    return sum(quote.volume for quote in quotes.values() if quote.side == side)


def external_levels(book, side, resting):
    own_volume = {}
    for quote in resting.values():
        if quote.side == opposite(side):
            price = round(quote.price, 10)
            own_volume[price] = own_volume.get(price, 0) + quote.volume
    for level in price_levels(book, side):
        volume = level.volume - own_volume.get(round(level.price, 10), 0)
        if volume > 0:
            yield PriceLevel(level.price, volume)


def executable_cross(dual_levels, hedge_levels, side, cap, min_edge):
    """Match displayed depth in price order and stop before edge falls too far."""
    dual = iter(dual_levels)
    hedge = iter(hedge_levels)
    entry_level = next(dual, None)
    hedge_level = next(hedge, None)
    entry_left = entry_level.volume if entry_level else 0
    hedge_left = hedge_level.volume if hedge_level else 0
    direction = 1 if side == "bid" else -1
    volume = 0
    gross_edge = 0.0
    limit = None
    while entry_level is not None and hedge_level is not None and volume < cap:
        if entry_left <= 0:
            entry_level = next(dual, None)
            entry_left = entry_level.volume if entry_level else 0
            continue
        if hedge_left <= 0:
            hedge_level = next(hedge, None)
            hedge_left = hedge_level.volume if hedge_level else 0
            continue
        edge = direction * (hedge_level.price - entry_level.price)
        if edge + 1e-8 < min_edge:
            break
        matched = min(entry_left, hedge_left, cap - volume)
        volume += matched
        gross_edge += edge * matched
        limit = entry_level.price
        entry_left -= matched
        hedge_left -= matched
    return volume, limit, gross_edge


def find_entry(exchange, pairs, positions, resting, feedback=None):
    best_order = None
    best_value = 0.0
    now = time.monotonic()
    for pair in pairs:
        primary_book = exchange.get_last_price_book(pair.primary)
        dual_book = exchange.get_last_price_book(pair.dual)
        dual_position = positions[pair.dual]
        for side in ("bid", "ask"):
            hedge_side = opposite(side)
            reserved = reserved_volume(resting[pair.dual], side)
            size = ENTRY_VOLUME
            min_edge = pair.min_edge
            quality = feedback.quality[pair, side, "entry"] if feedback is not None else None
            if quality is not None and quality.has_signal(now):
                slip_ticks = math.ceil(max(0.0, quality.adverse / pair.primary_tick - LATENCY_BUFFER_TICKS))
                min_edge += min(8, slip_ticks) * pair.primary_tick
                if quality.edge <= 0:
                    size //= 2
                elif quality.samples >= 5 and quality.edge >= pair.min_edge:
                    size = min(ACTIVE_MAX_VOLUME, ENTRY_VOLUME + quality.samples)
            cap = min(
                size,
                position_room(dual_position, side, ENTRY_POSITION_LIMIT) - reserved,
                position_room(positions[pair.primary], hedge_side, ENTRY_POSITION_LIMIT) - reserved,
            )
            inventory = dual_position if side == "bid" else -dual_position
            if inventory >= INVENTORY_LEAN_START:
                min_edge += pair.dual_tick
            elif inventory <= -INVENTORY_LEAN_START:
                min_edge -= pair.dual_tick
                cap = min(cap, -inventory)
            volume, limit, gross_edge = executable_cross(
                external_levels(dual_book, side, resting[pair.dual]),
                price_levels(primary_book, hedge_side),
                side, cap, min_edge,
            )
            # Rank larger trades by their edge above the hurdle, with a
            # small allowance for trades that just meet the threshold.
            score = gross_edge - min_edge * volume + 0.5 * pair.primary_tick * volume
            if volume > 0 and score > best_value:
                expected = gross_edge / volume
                best_order = Order(pair.dual, side, limit, volume, f"entry avg_edge={expected:.4f}", expected)
                best_value = score
    return best_order


def find_hedge(exchange, exposures, positions, resting, missed=None):
    now = time.monotonic()
    for pair, net_position in sorted(exposures.items(), key=lambda item: -abs(item[1])):
        side = "ask" if net_position > 0 else "bid"
        best_order = None
        best_score = None
        for instrument_id in (pair.primary, pair.dual):
            quotes = resting.get(instrument_id, {})
            book = exchange.get_last_price_book(instrument_id)
            levels = iter(external_levels(book, side, quotes))
            first_level = next(levels, None)
            if first_level is None:
                continue
            cap = min(
                abs(net_position),
                position_room(positions[instrument_id], side, EXCHANGE_POSITION_LIMIT)
                - reserved_volume(quotes, side),
            )
            tick = pair.primary_tick if instrument_id == pair.primary else pair.dual_tick
            best_price = first_level.price
            volume = 0
            cash = 0.0
            limit = best_price
            opposing_prices = [quote.price for quote in quotes.values() if quote.side == opposite(side)]
            own_limit = (max(opposing_prices) if side == "ask" else min(opposing_prices)) if opposing_prices else None
            level = first_level
            while level is not None and volume < cap:
                if abs(level.price - best_price) > HEDGE_DEPTH_TICKS * tick + 1e-8:
                    break
                if own_limit is not None and (
                    (side == "ask" and level.price <= own_limit)
                    or (side == "bid" and level.price >= own_limit)
                ):
                    break
                take = min(level.volume, cap - volume)
                volume += take
                cash += level.price * take
                limit = level.price
                level = next(levels, None)
            if volume:
                last_miss = missed.get((instrument_id, side)) if missed is not None else None
                if last_miss is not None and last_miss[0] == limit and now < last_miss[1]:
                    continue
                # Reduce as much exposure as possible first, then compare prices.
                score = (volume, round(cash / volume * (1 if side == "ask" else -1), 10))
                if best_score is None or score > best_score:
                    best_score = score
                    best_order = Order(instrument_id, side, limit, volume, "hedge")
        if best_order is not None:
            return best_order
    return None


def desired_quotes(exchange, pairs, positions, resting, moves, feedback=None):
    desired = {}
    now = time.monotonic()
    for pair in pairs:
        primary_book = exchange.get_last_price_book(pair.primary)
        dual_book = exchange.get_last_price_book(pair.dual)
        if dual_book is None:
            continue
        dual_position = positions[pair.dual]
        for side in ("bid", "ask"):
            hedge_side = opposite(side)
            hedge_level = best_price_level(primary_book, hedge_side)
            if hedge_level is None:
                continue
            if moves.moved_against_quote(pair, side, hedge_level.price, now):
                continue

            inventory = max(0, dual_position if side == "bid" else -dual_position)
            if inventory >= QUOTE_ADD_LIMIT:
                continue
            skew = inventory // QUOTE_SKEW_STEP
            size = QUOTE_VOLUME
            extra_ticks = PASSIVE_EXTRA_EDGE_TICKS
            quality = feedback.quality[pair, side, "quote"] if feedback is not None else None
            if quality is not None and quality.has_signal(now):
                if now < quality.pause_until:
                    continue
                extra_ticks += min(8, math.ceil(max(0.0, quality.adverse / pair.dual_tick - 1)))
                if quality.edge <= 0:
                    size = 1
                elif quality.edge >= 2 * pair.dual_tick:
                    size = min(PASSIVE_MAX_VOLUME, QUOTE_VOLUME + quality.samples // 2)
                    if quality.samples >= 6:
                        extra_ticks -= 1
            volume = min(
                max(1, size - 2 * skew),
                hedge_level.volume,
                position_room(dual_position, side, ENTRY_POSITION_LIMIT),
                position_room(positions[pair.primary], hedge_side, ENTRY_POSITION_LIMIT),
            )
            if volume <= 0:
                continue

            tick = pair.dual_tick
            edge = pair.min_edge + (extra_ticks + skew) * tick
            opposing = [
                quote.price for quote in resting[pair.dual].values() if quote.side == hedge_side
            ]
            market_level = best_price_level(dual_book, side)
            if market_level is not None:
                opposing.append(market_level.price)
            if side == "bid":
                price = min([hedge_level.price - edge, *(other - tick for other in opposing)])
                price = math.floor(price / tick + 1e-8) * tick
            else:
                price = max([hedge_level.price + edge, *(other + tick for other in opposing)])
                price = math.ceil(price / tick - 1e-8) * tick
            if price > 0:
                expected = hedge_level.price - price if side == "bid" else price - hedge_level.price
                desired[pair.dual, side] = Order(pair.dual, side, round(price, 10), volume, "quote", expected)
    return desired


def next_quote_update(exchange, pairs, positions, resting, quote_ready_at, moves, feedback=None):
    desired = desired_quotes(exchange, pairs, positions, resting, moves, feedback)
    existing = set()
    reprice = None
    for pair in pairs:
        for order_id, quote in resting[pair.dual].items():
            key = pair.dual, quote.side
            target = desired.get(key)
            if target is None or key in existing or quote.volume > target.volume:
                return (pair.dual, order_id), None, True
            # Cancel an aggressive stale quote immediately. Leave safe quotes
            # in place unless the improvement justifies losing queue position.
            more_aggressive = quote.price - target.price
            if quote.side == "ask":
                more_aggressive = -more_aggressive
            improvement = -more_aggressive
            if more_aggressive > 1e-8:
                return (pair.dual, order_id), None, True
            if reprice is None and improvement + 1e-8 >= PASSIVE_IMPROVEMENT_TICKS * pair.dual_tick:
                reprice = (pair.dual, order_id)
            existing.add(key)
    now = time.monotonic()
    return reprice, next((
        quote for key, quote in desired.items()
        if key not in existing and now >= quote_ready_at.get(key, 0.0)
    ), None), False


def crossing_quote(order, resting):
    for order_id, quote in resting.get(order.instrument_id, {}).items():
        if quote.side == order.side:
            continue
        crosses = order.price >= quote.price if order.side == "bid" else order.price <= quote.price
        if crosses:
            return order.instrument_id, order_id
    return None


def cancel_quote(exchange, instrument_id, order_id):
    response = exchange.delete_order(instrument_id, order_id=order_id)
    if response.success:
        logger.info("Cancelled quote %s | order_id=%s", instrument_id, order_id)


def submit_quote(exchange, order):
    response = exchange.insert_order(
        instrument_id=order.instrument_id,
        price=order.price,
        volume=order.volume,
        side=order.side,
        order_type="limit",
    )
    if not response.success:
        raise RuntimeError(f"Optibook rejected {order}. Check positions before restarting.")
    logger.info(
        "quote %s %s %d @ %.4f | order_id=%s",
        order.side, order.instrument_id, order.volume, order.price, response.order_id,
    )
    return response.order_id


def submit_ioc(exchange, order, positions_before):
    response = exchange.insert_order(
        instrument_id=order.instrument_id,
        price=order.price,
        volume=order.volume,
        side=order.side,
        order_type="ioc",
    )
    if not response.success:
        raise RuntimeError(f"Optibook rejected {order}. Check positions before restarting.")

    # An accepted IOC can fill zero lots. Allow time for position updates.
    deadline = time.monotonic() + FILL_WAIT
    direction = 1 if order.side == "bid" else -1
    while True:
        positions_after = exchange.get_positions()
        position_change = positions_after[order.instrument_id] - positions_before[order.instrument_id]
        filled = direction * position_change
        # A partial IOC fill, or any concurrent quote fill, needs attention now.
        if positions_after != positions_before or time.monotonic() >= deadline:
            break
        time.sleep(FILL_POLL_INTERVAL)

    logger.info(
        "%s %s %s @ %.4f | order_id=%s | signed position change=%d | submitted=%d",
        order.reason,
        order.side,
        order.instrument_id,
        order.price,
        response.order_id,
        filled,
        order.volume,
    )
    return positions_after != positions_before, response.order_id


def net_exposures(pairs, positions):
    return {
        pair: positions[pair.primary] + positions[pair.dual]
        for pair in pairs
        if positions[pair.primary] + positions[pair.dual] != 0
    }


def discover_basis(instruments):
    contracts = []
    for instrument_id, instrument in sorted(instruments.items()):
        kind = getattr(instrument.instrument_type, "name", "")
        if kind not in ("STOCK_FUTURE", "INDEX_FUTURE"):
            continue
        parts = instrument_id.rsplit("_", 2)
        if len(parts) != 3 or parts[2] != "F":
            continue
        underlying, series, _ = parts
        if underlying == "OB5X":
            cash, units, offset = "OB5X_ETF", 4, 2.50
        elif kind == "STOCK_FUTURE":
            cash = getattr(instrument, "base_instrument_id", None) or underlying
            units, offset = 1, 0.0
        else:
            continue
        hedge = instruments.get(cash)
        if hedge is None or (units == 1 and hedge.instrument_type != InstrumentType.STOCK):
            continue
        expiry = getattr(instrument, "expiry", None)
        if not isinstance(expiry, datetime):
            try:
                first = datetime.strptime(series, "%Y%m").replace(tzinfo=timezone.utc, hour=12)
            except ValueError:
                continue
            expiry = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
        elif expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        contracts.append(BasisContract(
            instrument_id, cash, expiry, instrument.tick_size, hedge.tick_size, units, offset
        ))
    return contracts


def portfolio_exposures(pairs, basis, positions, now):
    if not basis:
        return {pair.primary: delta for pair, delta in net_exposures(pairs, positions).items()}
    # Futures and dual listings can share the same primary stock hedge.
    deltas = {pair.primary: positions[pair.primary] + positions[pair.dual] for pair in pairs}
    for contract in basis:
        deltas.setdefault(contract.cash, positions.get(contract.cash, 0))
        deltas[contract.cash] += positions.get(contract.future, 0) * contract.cash_delta(now)
    return {cash: round(delta) for cash, delta in deltas.items() if round(delta)}


def model_levels(levels, volume_ratio, price_scale, price_offset):
    total = 0
    previous = 0
    for level in levels:
        total += level.volume
        cumulative = math.floor(total * volume_ratio + 1e-8)
        if cumulative > previous:
            price = price_scale * level.price + price_offset
            if price > 0:
                yield PriceLevel(price, cumulative - previous)
            previous = cumulative


def find_basis_entry(exchange, basis, positions, resting, dual_for_cash, now):
    best = None
    best_value = 0.0
    cash_books = {}
    for contract in basis:
        if contract.expiry - now <= BASIS_WIND_DOWN:
            continue
        if contract.cash not in cash_books:
            cash_books[contract.cash] = exchange.get_last_price_book(contract.cash)
        cash_book = cash_books[contract.cash]
        future_book = exchange.get_last_price_book(contract.future)
        ratio = contract.cash_delta(now)
        for side in ("bid", "ask"):
            hedge_side = opposite(side)
            carry_band = -BASIS_CARRY_BAND if side == "bid" else BASIS_CARRY_BAND
            price_ratio = contract.units * contract.carry(now, BASIS_CARRY_RATE + carry_band)
            cash_room = position_room(positions.get(contract.cash, 0), hedge_side, ENTRY_POSITION_LIMIT)
            cash_room -= reserved_volume(resting.get(dual_for_cash.get(contract.cash), {}), side)
            future_position = positions.get(contract.future, 0)
            future_room = position_room(future_position, side, ENTRY_POSITION_LIMIT)
            cap = min(BASIS_CONTRACT_CAP, future_room, math.floor(cash_room / ratio))
            min_edge = max(BASIS_MIN_EDGE_TICKS * contract.future_tick, 2 * contract.cash_tick * ratio)
            reducing = future_position < 0 if side == "bid" else future_position > 0
            if reducing:
                cap = min(cap, abs(future_position))
                min_edge = -contract.future_tick
            future_levels = price_levels(future_book, side)
            cash_levels = price_levels(cash_book, hedge_side)
            reference = model_levels(cash_levels, 1 / ratio, price_ratio, -contract.cash_offset * price_ratio)
            volume, limit, edge = executable_cross(future_levels, reference, side, cap, min_edge)
            if not volume:
                continue
            score = edge + (1.5 * contract.future_tick * volume if reducing else 0)
            if score <= best_value:
                continue
            action = "close" if reducing else "entry"
            best_value = score
            best = Order(contract.future, side, limit, volume,
                         f"basis {action} edge={edge / volume:.4f}", edge / volume, contract)
            # For the index trade, lead with the ETF when it has the thinner book.
            # A partial ETF fill is hedged in whole futures and any balance in cash.
            if contract.units == 1 or reducing or not cash_levels or not future_levels:
                continue
            if cash_levels[0].volume >= future_levels[0].volume * ratio:
                continue
            reference = model_levels(future_levels, ratio, 1 / price_ratio, contract.cash_offset)
            qty, price, cash_edge = executable_cross(
                cash_levels, reference, hedge_side, math.floor(volume * ratio), min_edge / price_ratio
            )
            if qty >= contract.units:
                best = Order(contract.cash, hedge_side, price, qty,
                             f"ETF entry edge={cash_edge / qty:.4f}", cash_edge / qty, contract)
    return best, best_value


def basis_ioc(exchange, instrument, side, volume, tick, reason, contract):
    levels = price_levels(exchange.get_last_price_book(instrument), side)
    if volume <= 0 or not levels:
        return None
    quantity = 0
    limit = levels[0].price
    for level in levels:
        if quantity >= volume or abs(level.price - levels[0].price) > HEDGE_DEPTH_TICKS * tick + 1e-8:
            break
        quantity += min(level.volume, volume - quantity)
        limit = level.price
    return Order(instrument, side, limit, quantity, reason, basis=contract) if quantity else None


def find_basis_hedge(exchange, group, positions, delta, now, lead, missed):
    contract = lead.basis if lead is not None else group[0]
    side = "ask" if delta > 0 else "bid"
    routes = []
    if lead is not None and lead.instrument_id == contract.cash and contract.expiry > now:
        units = contract.cash_delta(now)
        quantity = round(abs(delta) / units)
        room = position_room(positions.get(contract.future, 0), side, EXCHANGE_POSITION_LIMIT)
        routes.append((contract.future, min(quantity, room), contract.future_tick, contract))
    room = position_room(positions.get(contract.cash, 0), side, EXCHANGE_POSITION_LIMIT)
    routes.append((contract.cash, min(abs(delta), room), contract.cash_tick, contract))
    for future in group:
        position = positions.get(future.future, 0)
        if position * delta > 0 and future.expiry > now:
            units = future.cash_delta(now)
            quantity = min(abs(position), round(abs(delta) / units))
            routes.append((future.future, quantity, future.future_tick, future))
    for instrument, quantity, tick, routed in routes:
        order = basis_ioc(exchange, instrument, side, quantity, tick, "basis hedge", routed)
        if order is not None:
            miss = missed.get((instrument, side))
            if miss is None or miss[0] != order.price or time.monotonic() >= miss[1]:
                return order
    return None


def find_basis_expiry_exit(exchange, basis, positions, now):
    for contract in basis:
        position = positions.get(contract.future, 0)
        if position and timedelta(0) < contract.expiry - now <= BASIS_WIND_DOWN:
            side = "ask" if position > 0 else "bid"
            hedge_side = opposite(side)
            room = position_room(positions.get(contract.cash, 0), hedge_side, ENTRY_POSITION_LIMIT)
            cash_hedge = basis_ioc(
                exchange, contract.cash, hedge_side, room, contract.cash_tick, "basis hedge", contract
            )
            if cash_hedge is None:
                continue
            volume = min(abs(position), BASIS_CONTRACT_CAP,
                         math.floor(cash_hedge.volume / contract.cash_delta(now)))
            order = basis_ioc(exchange, contract.future, side, volume, contract.future_tick, "basis expiry exit", contract)
            if order is not None:
                return order
    return None


def run(exchange, *, passive_enabled=True, basis_enabled=True):
    catalog = exchange.get_instruments()
    pairs = discover_pairs(catalog)
    basis = discover_basis(catalog) if basis_enabled else []
    startup = datetime.now(timezone.utc) if basis else None
    positions = exchange.get_positions()
    basis = [contract for contract in basis if contract.expiry > startup or positions.get(contract.future, 0)]
    if not pairs and not basis:
        raise RuntimeError("No stock dual listings or supported futures and ETF pairs found.")

    feedback = ExecutionFeedback(pairs, basis)
    instruments = feedback.instruments
    resting = [
        instrument_id for instrument_id in instruments
        if exchange.get_outstanding_orders(instrument_id)
    ]
    if resting:
        raise RuntimeError(f"Cancel existing orders before starting: {', '.join(resting)}.")

    positions = exchange.get_positions()
    if portfolio_exposures(pairs, basis, positions, startup):
        raise RuntimeError("Resolve existing net exposure in the managed instruments before starting.")

    logger.info("Trading pairs: %s", ", ".join(f"{pair.primary}/{pair.dual}" for pair in pairs))
    logger.info("Minimum entry edges: %s", {
        pair.primary: round(pair.min_edge, 10) for pair in pairs
    })
    logger.info(
        "Mode=%s | active size=%d-%d lots before depth and risk checks",
        "combined" if passive_enabled else "active-only", ENTRY_VOLUME // 2, ACTIVE_MAX_VOLUME,
    )
    if basis_enabled:
        logger.info("Futures and ETF pairs: %s | carry assumption=%.1f%%",
                    {contract.future: contract.cash for contract in basis}, BASIS_CARRY_RATE * 100)
    if passive_enabled:
        logger.info(
            "Passive size=%d-%d lots per side | starting extra edge=%d ticks | replacement cooldown=%.0f ms",
            1, PASSIVE_MAX_VOLUME, PASSIVE_EXTRA_EDGE_TICKS, QUOTE_UPDATE_INTERVAL * 1000,
        )
    start_pnl = exchange.get_pnl()
    logger.info("Starting PnL (USD)=%s", start_pnl)
    budget = OrderBudget()
    moves = HedgeMoves()
    quote_ready_at = {}
    missed_hedges = {}
    entry_sent_at = None
    entry_dual = None
    basis_lead = None
    pair_by_primary = {pair.primary: pair for pair in pairs}
    dual_for_cash = {pair.primary: pair.dual for pair in pairs}
    basis_groups = {}
    for contract in basis:
        basis_groups.setdefault(contract.cash, []).append(contract)
    duals = [pair.dual for pair in pairs]
    entry_budget = min(2 + len(pairs), MAX_ORDERS_PER_SECOND) if passive_enabled else 2
    if basis:
        entry_budget = max(entry_budget, 3)
    last_status = time.monotonic()
    last_feedback = last_status
    try:
        while True:
            resting = {dual: exchange.get_outstanding_orders(dual) for dual in duals}
            positions = exchange.get_positions()
            utc_now = datetime.now(timezone.utc) if basis else None
            exposures = portfolio_exposures(pairs, basis, positions, utc_now)
            order = None
            cancellation = None
            quote = None
            if not exposures:
                entry_sent_at = None
                entry_dual = None
                now = time.monotonic()
                if now - last_feedback >= FEEDBACK_INTERVAL:
                    feedback.collect(exchange, now)
                    last_feedback = now
                    positions = exchange.get_positions()
                    exposures = portfolio_exposures(pairs, basis, positions, utc_now)
            if basis_lead is not None and basis_lead.basis.cash not in exposures:
                basis_lead = None
            now = time.monotonic()
            if exposures and budget.has_room(now, 1):
                cash = basis_lead.basis.cash if basis_lead is not None else None
                if cash is not None:
                    order = find_basis_hedge(
                        exchange, basis_groups[cash], positions, exposures[cash],
                        utc_now, basis_lead, missed_hedges,
                    )
                stock_exposures = {
                    pair_by_primary[primary]: delta for primary, delta in exposures.items()
                    if primary in pair_by_primary
                }
                if order is None:
                    order = find_hedge(exchange, stock_exposures, positions, resting, missed_hedges)
                    if order is not None and cash is not None and order.instrument_id in (cash, dual_for_cash.get(cash)):
                        order = replace(order, reason="basis hedge", basis=basis_lead.basis)
                if order is None:
                    for primary, delta in exposures.items():
                        if primary not in basis_groups or primary == cash:
                            continue
                        order = find_basis_hedge(
                            exchange, basis_groups[primary], positions, delta, utc_now, None, missed_hedges
                        )
                        if order is not None:
                            break
                if order is None:
                    cancellation = next((
                        (pair.dual, order_id)
                        for pair in stock_exposures
                        for order_id in resting[pair.dual]
                    ), None)
            elif not exposures and budget.has_room(now, 2):
                protective = False
                if passive_enabled:
                    cancellation, quote, protective = next_quote_update(
                        exchange, pairs, positions, resting, quote_ready_at, moves, feedback
                    )
                # Protective cancellations can use capacity reserved for fills.
                # Keep at least one slot for a hedge and spend routine updates last.
                if not protective:
                    if budget.has_room(now, entry_budget):
                        if basis:
                            order = find_basis_expiry_exit(exchange, basis, positions, utc_now)
                        if order is None:
                            order = find_entry(exchange, pairs, positions, resting, feedback)
                            if basis:
                                candidate, value = find_basis_entry(
                                    exchange, basis, positions, resting, dual_for_cash, utc_now,
                                )
                                if candidate is not None and (
                                    order is None or value > order.expected_edge * order.volume
                                ):
                                    order = candidate
                        if order is not None:
                            cancellation = crossing_quote(order, resting)
                    else:
                        cancellation = None
                        quote = None

            if cancellation is not None:
                instrument_id, order_id = cancellation
                sent_at = time.monotonic()
                budget.sent.append(sent_at)
                side = resting[instrument_id][order_id].side
                quote_ready_at[instrument_id, side] = sent_at + QUOTE_UPDATE_INTERVAL
                cancel_quote(exchange, instrument_id, order_id)
            elif order is not None:
                sent_at = time.monotonic()
                budget.sent.append(sent_at)
                if not exposures:
                    entry_sent_at = sent_at
                    entry_dual = order.instrument_id if order.basis is None else None
                    basis_lead = order if order.basis is not None else None
                changed, order_id = submit_ioc(exchange, order, positions)
                feedback.record(order_id, order)
                if exposures:
                    key = (order.instrument_id, order.side)
                    if changed:
                        missed_hedges.pop(key, None)
                    else:
                        missed_hedges[key] = (order.price, time.monotonic() + MISSED_HEDGE_RETRY)
                if not exposures and changed:
                    # Recheck positions and get a fresh hedge price immediately.
                    continue
                if entry_sent_at is not None and any(
                    pair.dual == entry_dual and order.instrument_id in (pair.primary, pair.dual)
                    for pair in pairs
                ):
                    logger.info("Entry to hedge submit: %.1f ms", (sent_at - entry_sent_at) * 1000)
            elif quote is not None:
                sent_at = time.monotonic()
                budget.sent.append(sent_at)
                quote_ready_at[quote.instrument_id, quote.side] = sent_at + QUOTE_UPDATE_INTERVAL
                order_id = submit_quote(exchange, quote)
                feedback.record(order_id, quote)
            else:
                time.sleep(IDLE_INTERVAL)

            now = time.monotonic()
            if now - last_status >= STATUS_INTERVAL:
                feedback.collect(exchange, now)
                last_feedback = now
                positions = exchange.get_positions()
                exposures = portfolio_exposures(pairs, basis, positions, utc_now)
                pnl = exchange.get_pnl()
                run_pnl = pnl - start_pnl if pnl is not None and start_pnl is not None else None
                logger.info("PnL=%s | run PnL (USD)=%s | positions=%s", pnl, run_pnl, {
                    instrument_id: positions[instrument_id] for instrument_id in instruments
                })
                logger.info("Matched execution spread by pair, side and strategy: %s", feedback.summary())
                logger.info("Netted execution spread by pair: %s", feedback.pair_summary())
                if exposures:
                    logger.warning("Still unhedged: %s", exposures)
                last_status = now
    except KeyboardInterrupt:
        pass
    finally:
        try:
            for dual in duals:
                for order_id in exchange.get_outstanding_orders(dual):
                    while not budget.has_room(time.monotonic(), 1):
                        time.sleep(IDLE_INTERVAL)
                    budget.sent.append(time.monotonic())
                    cancel_quote(exchange, dual, order_id)
            feedback.collect(exchange, time.monotonic())
            logger.info("Matched execution spread by pair, side and strategy: %s", feedback.summary())
            logger.info("Netted execution spread by pair: %s", feedback.pair_summary())
            positions = exchange.get_positions()
            logger.info("Stopped | positions=%s", {
                instrument_id: positions[instrument_id] for instrument_id in instruments
            })
            utc_now = datetime.now(timezone.utc) if basis else None
            if portfolio_exposures(pairs, basis, positions, utc_now):
                logger.warning("Stopped with unhedged positions. Check Optibook before restarting.")
        except Exception:
            logger.exception("Could not finish shutdown. Check orders and positions in Optibook.")


def main():
    args = sys.argv[1:]
    usage = f"Usage: python {sys.argv[0]} [--dual-only | --active-only]"
    if args in (["-h"], ["--help"]):
        print(usage)
        return
    if args and args not in (["--dual-only"], ["--active-only"]):
        raise SystemExit(usage)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("client").setLevel("ERROR")
    exchange = Exchange()
    exchange.connect()
    run(exchange, passive_enabled=args != ["--active-only"], basis_enabled=not args)


if __name__ == "__main__":
    main()
