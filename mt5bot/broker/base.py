"""Broker-agnostic trading interface and its data transfer types.

``Broker`` is the narrow, safety-oriented interface the start-up gates and operator tools use:
connect, read the account and a symbol, list this bot's positions, check, send and close. The
trading kernel keeps using the richer ``ports.BrokerPort`` (history, margin, reconciliation);
``mt5bot.broker.mt5.Mt5Broker`` implements both over the same MetaTrader5 connection.

Nothing here imports ``MetaTrader5``. Raw broker objects are read by attribute name only, so the
simulator, the shadow broker and the test fakes convert with the same code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

from ..core import broker as br
from ..core.broker import OrderRequest

# Success codes. ``order_check`` answers 0 when the request would be accepted (MqlTradeCheckResult);
# ``order_send`` answers TRADE_RETCODE_DONE (10009) when the deal executed.
CHECK_OK_RETCODES = frozenset({0, 10009})
SEND_OK_RETCODE = 10009

TRADE_MODE_NAMES = {br.ACCOUNT_TRADE_MODE_DEMO: "DEMO", br.ACCOUNT_TRADE_MODE_CONTEST: "CONTEST",
                    br.ACCOUNT_TRADE_MODE_REAL: "REAL"}


class BrokerError(RuntimeError):
    """The broker could not be reached or answered nothing usable. Never carries credentials."""


def _num(obj: Any, name: str, default: float = 0.0) -> float:
    value = getattr(obj, name, default)
    return float(value) if value is not None else default


@dataclass(frozen=True)
class AccountSnapshot:
    login: int
    server: str
    balance: float
    equity: float
    currency: str
    leverage: int
    trade_mode: int

    @property
    def trade_mode_name(self) -> str:
        return TRADE_MODE_NAMES.get(self.trade_mode, f"UNKNOWN_{self.trade_mode}")

    @property
    def is_demo(self) -> bool:
        return self.trade_mode == br.ACCOUNT_TRADE_MODE_DEMO

    @property
    def is_real(self) -> bool:
        return self.trade_mode == br.ACCOUNT_TRADE_MODE_REAL

    @classmethod
    def from_raw(cls, acc: Any) -> "AccountSnapshot":
        return cls(login=int(acc.login), server=str(getattr(acc, "server", "") or ""),
                   balance=_num(acc, "balance"), equity=_num(acc, "equity"),
                   currency=str(getattr(acc, "currency", "") or ""), leverage=int(getattr(acc, "leverage", 0) or 0),
                   trade_mode=int(getattr(acc, "trade_mode", -1)))


@dataclass(frozen=True)
class SymbolSpec:
    """What sizing and order building need about one symbol, as the broker reports it.

    Distinct from ``risk.SymbolSpec``, which adds the cost-model fields the kernel uses."""

    name: str
    volume_min: float
    volume_max: float
    volume_step: float
    trade_tick_size: float
    trade_tick_value: float
    point: float
    digits: int
    filling_modes: int          # bit flags of symbol_info.filling_mode (1 = FOK, 2 = IOC)
    trade_allowed: bool

    @classmethod
    def from_raw(cls, info: Any) -> "SymbolSpec":
        mode = int(getattr(info, "trade_mode", br.SYMBOL_TRADE_MODE_FULL))
        return cls(name=str(info.name), volume_min=_num(info, "volume_min"), volume_max=_num(info, "volume_max"),
                   volume_step=_num(info, "volume_step"),
                   trade_tick_size=_num(info, "trade_tick_size") or _num(info, "point"),
                   trade_tick_value=_num(info, "trade_tick_value"), point=_num(info, "point"),
                   digits=int(getattr(info, "digits", 0) or 0),
                   filling_modes=int(getattr(info, "filling_mode", 0) or 0),
                   trade_allowed=mode == br.SYMBOL_TRADE_MODE_FULL)

    @property
    def filling(self) -> int:
        """The order filling type to use: one the symbol supports (IOC, then FOK, else RETURN)."""
        return br.select_filling(self.filling_modes)


@dataclass(frozen=True)
class PositionSnapshot:
    ticket: int
    symbol: str
    side: br.Side
    volume: float
    price_open: float
    sl: float
    tp: float
    magic: int

    @classmethod
    def from_raw(cls, p: Any) -> "PositionSnapshot":
        return cls(int(p.ticket), str(p.symbol), br.side_of_position(int(p.type)), float(p.volume),
                   float(p.price_open), float(p.sl or 0.0), float(p.tp or 0.0), int(p.magic))


@dataclass(frozen=True)
class OrderCheckResult:
    retcode: Optional[int]
    comment: str = ""
    margin: Optional[float] = None
    margin_free: Optional[float] = None
    margin_level: Optional[float] = None

    @property
    def margin_ok(self) -> bool:
        """``margin_free`` is the free margin left after the order: below zero it cannot be held."""
        return self.margin_free is None or self.margin_free >= 0

    @property
    def ok(self) -> bool:
        return self.retcode in CHECK_OK_RETCODES and self.margin_ok

    @classmethod
    def from_raw(cls, result: Any) -> "OrderCheckResult":
        if result is None:
            return cls(None, "order_check returned nothing")

        def opt(name: str) -> Optional[float]:
            value = getattr(result, name, None)
            return None if value is None else float(value)

        return cls(int(result.retcode), str(getattr(result, "comment", "") or ""), opt("margin"), opt("margin_free"),
                   opt("margin_level"))


@dataclass(frozen=True)
class OrderResult:
    retcode: Optional[int]
    comment: str = ""
    order: int = 0
    deal: int = 0
    volume: float = 0.0
    price: float = 0.0
    sent: bool = True           # False: refused before order_send (gate, check, unknown position)

    @property
    def ok(self) -> bool:
        return self.retcode == SEND_OK_RETCODE


class Broker(ABC):
    """Connection to one trading account. Implementations never log credentials."""

    @abstractmethod
    def connect(self) -> None:
        """Connect with bounded retries. Raises ``BrokerError`` when every attempt failed."""

    @abstractmethod
    def account_info(self) -> AccountSnapshot: ...

    @abstractmethod
    def symbol_info(self, symbol: str) -> SymbolSpec: ...

    @abstractmethod
    def positions(self, magic: int) -> list[PositionSnapshot]:
        """Open positions carrying ``magic``. Positions of other EAs or manual trades are never returned."""

    @abstractmethod
    def check_order(self, request: OrderRequest) -> OrderCheckResult: ...

    @abstractmethod
    def send_order(self, request: OrderRequest) -> OrderResult:
        """Check, then send. A failed check never reaches the broker."""

    @abstractmethod
    def close_position(self, ticket: int) -> OrderResult: ...
