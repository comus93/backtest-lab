"""Isolated Momentum Trend factorial strategy.

This module is research-only and deliberately does not touch the existing
``r01`` strategy or any archived run.  It exposes one strategy whose decision
calendar is selected by ``rule``:

``M``
    First active close of each calendar month.
``W``
    First active close of each Monday-start week (``W-SUN`` period).  When
    Monday is a holiday the first later trading close of that week decides.
``D``
    Every active close after the initial close.
``B03`` / ``B05`` / ``B10``
    Every close whose absolute return since the previous decision is at least
    3%, 5% or 10%.  These are event-driven; there is no calendar constraint.

At the first active close the target is set to 60% and the strategy buys the
difference toward that weight.  Thereafter each decision samples the simple
close-to-close return ``r`` since the previous decision:

``k = k_up if r >= 0 else k_down``
``target = clip(previous_target + k * r, 0, 1)``

The previous target, not the drifted actual weight, is updated.  The reference
close is reset on *every* decision, including decisions at the 0%/100% clip
boundaries where the resulting order is empty.  This allows a later reversal
to be measured from the latest decision rather than from an older reference.

Initial sentinel
----------------
``decisions[0]`` has ``prior_ref_close = None`` because no prior reference
exists.  That initial row keeps numeric audit columns numeric:
``sampled_return = 0.0``, ``applied_k = 0.0``, ``previous_target = 0.6`` and
``new_target = 0.6``.  This also matches the legacy monthly strategy, which
logged its first sampled return as zero.

Orders use the pre-trade NAV and the decision close::

    target_quantity = new_target * pretrade_nav / close
    delta = target_quantity - held_quantity

``Runtime`` remains responsible for fills, fees and cash constraints.
"""
from __future__ import annotations

import pandas as pd

from backtest_lab.core import Order, StrategyContext

INITIAL_TARGET = 0.6
BAND_TOLERANCE = 1e-12

_RULE_BANDS = {"B03": 0.03, "B05": 0.05, "B10": 0.10}
_RULES = frozenset({"M", "W", "D", *_RULE_BANDS})


class FactorialStrategy:
    """Momentum Trend with a calendar or band decision rule.

    Parameters
    ----------
    symbol:
        Price column used for the momentum sample and the traded asset.
    rule:
        One of ``M``, ``W``, ``D``, ``B03``, ``B05``, ``B10``.
    k_up:
        Return multiplier applied when the sampled return is non-negative.
    k_down:
        Return multiplier applied when the sampled return is negative.
    """

    def __init__(self, symbol: str, rule: str, k_up: float, k_down: float) -> None:
        normalized = str(rule).upper()
        if normalized not in _RULES:
            raise ValueError(
                f"Unsupported factorial rule {rule!r}; expected one of "
                f"{', '.join(sorted(_RULES))}."
            )
        self.symbol = symbol
        self.rule = normalized
        self.k_up = float(k_up)
        self.k_down = float(k_down)
        self.target = INITIAL_TARGET
        self.decisions: list[dict] = []
        self._reference_close: float | None = None
        self._period = None
        self._started = False

    def on_step(self, context: StrategyContext) -> list[Order]:
        timestamp = pd.Timestamp(context.timestamp)
        price = float(context.prices[self.symbol])
        period = self._period_key(timestamp)

        if not self._is_decision(period, price):
            return []

        nav = context.portfolio.value(context.prices)
        quantity = context.portfolio.quantity(self.symbol)
        pretrade_weight = quantity * price / nav if nav else 0.0
        previous_target = self.target

        if self._reference_close is None:
            sampled_return = 0.0
            applied_k = 0.0
            new_target = INITIAL_TARGET
            trigger_type = "initial"
        else:
            sampled_return = price / self._reference_close - 1.0
            applied_k = self.k_up if sampled_return >= 0.0 else self.k_down
            new_target = min(1.0, max(0.0, previous_target + applied_k * sampled_return))
            trigger_type = self._trigger_type()

        self.decisions.append(
            {
                "date": timestamp,
                "prior_ref_close": self._reference_close,
                "close": price,
                "sampled_return": sampled_return,
                "applied_k": applied_k,
                "previous_target": previous_target,
                "new_target": new_target,
                "pretrade_weight": pretrade_weight,
                "trigger_type": trigger_type,
            }
        )

        # Reset on every decision, even if the target is already clipped or the
        # resulting delta is too small to trade.
        self._reference_close = price
        self._period = period
        self._started = True
        self.target = new_target

        target_quantity = new_target * nav / price
        delta = target_quantity - quantity
        if abs(delta) <= 1e-9:
            return []
        side = "buy" if delta > 0 else "sell"
        return [Order(self.symbol, side, abs(delta))]

    def _period_key(self, timestamp: pd.Timestamp):
        if self.rule == "M":
            return timestamp.to_period("M")
        if self.rule == "W":
            return timestamp.to_period("W-SUN")
        return None

    def _is_decision(self, period, price: float) -> bool:
        if not self._started:
            return True
        if self.rule == "D":
            return True
        if self.rule in ("M", "W"):
            return period != self._period
        band = _RULE_BANDS[self.rule]
        assert self._reference_close is not None
        sampled_return = price / self._reference_close - 1.0
        return abs(sampled_return) >= band - BAND_TOLERANCE

    def _trigger_type(self) -> str:
        if self.rule == "M":
            return "monthly"
        if self.rule == "W":
            return "weekly"
        if self.rule == "D":
            return "daily"
        return "band"
