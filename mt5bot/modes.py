"""Execution modes and the gate that decides whether orders may be sent.

``dry_run`` (the default): the whole pipeline runs, sizes and order checks are computed and the
intended orders are logged; ``order_send`` is never called.
``demo``: orders are sent only when ``account_info().trade_mode`` is DEMO.
``live``: orders are sent only when ALL of these hold, checked at start-up:

1. ``mode`` is ``live`` in the config FILE (no command-line flag can select live);
2. the environment variable ``TRADING_LIVE_CONFIRM`` is exactly ``I ACCEPT REAL MONEY RISK``;
3. ``account_info().login`` equals ``expected_login`` from the config;
4. ``account_info().trade_mode`` is REAL;
5. ``balance >= min_balance_usd`` from the config (and the account currency is USD, since the
   threshold is in USD; a different currency is refused rather than guessed).

Any failure refuses to trade, lists every reason, and the bot exits non-zero. There is no
fallback to another mode.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

from .broker.base import AccountSnapshot
from .persistence import mask

MODES = ("dry_run", "demo", "live")
DEFAULT_MODE = "dry_run"
LIVE_CONFIRM_ENV = "TRADING_LIVE_CONFIRM"
LIVE_CONFIRM_PHRASE = "I ACCEPT REAL MONEY RISK"
MIN_BALANCE_CURRENCY = "USD"


@dataclass(frozen=True)
class ModeDecision:
    mode: str
    may_send: bool
    problems: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return not self.problems


def evaluate_mode(mode: str, account: AccountSnapshot, env: Mapping[str, str],
                  expected_login: Optional[int] = None, min_balance_usd: Optional[float] = None) -> ModeDecision:
    """Whether the bot may run in ``mode`` on ``account``, and whether it may send orders."""
    if mode == "dry_run":
        return ModeDecision(mode, may_send=False)
    if mode == "demo":
        if not account.is_demo:
            return ModeDecision(mode, False, (f"mode is demo but the logged-in account {mask(account.login)} is "
                                              f"{account.trade_mode_name}, not DEMO",))
        return ModeDecision(mode, may_send=True)
    if mode != "live":
        return ModeDecision(mode, False, (f"unknown mode {mode!r}; valid: {', '.join(MODES)}",))
    problems: list[str] = []
    if env.get(LIVE_CONFIRM_ENV) != LIVE_CONFIRM_PHRASE:
        problems.append(f"environment variable {LIVE_CONFIRM_ENV} is not set to the exact confirmation phrase")
    if expected_login is None:
        problems.append("expected_login is not set in the config")
    elif int(account.login) != int(expected_login):
        problems.append(f"logged-in account {mask(account.login)} is not expected_login {mask(expected_login)}")
    if not account.is_real:
        problems.append(f"account {mask(account.login)} is {account.trade_mode_name}, not REAL")
    if min_balance_usd is None:
        problems.append("min_balance_usd is not set in the config")
    elif account.currency.upper() != MIN_BALANCE_CURRENCY:
        problems.append(f"account currency is {account.currency or '?'}, but min_balance_usd is in USD")
    elif account.balance < float(min_balance_usd):
        problems.append(f"balance {account.balance:.2f} {account.currency} is below min_balance_usd "
                        f"{float(min_balance_usd):.2f}")
    return ModeDecision(mode, may_send=not problems, problems=tuple(problems))


def refusal_text(decision: ModeDecision) -> str:
    lines = [f"Trading refused in mode {decision.mode}. Nothing was sent. Reasons:"]
    lines.extend(f"  - {p}" for p in decision.problems)
    return "\n".join(lines)
