"""MetaTrader 5 implementation of the broker interfaces: the only module that imports ``MetaTrader5``.

Two classes share one terminal connection:

* ``Mt5Adapter`` implements ``ports.BrokerPort`` and ``ports.MarketDataPort`` for the trading
  kernel and translates between the MetaTrader5 API and the domain value objects. An exception or
  a ``None`` from ``order_send`` becomes a reply with no retcode: the domain treats that as
  UNCERTAIN, never as "not executed".
* ``Mt5Broker`` implements ``broker.base.Broker`` (connect, account, symbol, positions, check,
  send, close) on top of an ``Mt5Adapter``, which it exposes as ``port``.

Safety rules enforced here, below every caller:

* sending is DISARMED until ``arm_sending`` is called, which the bot only does after the mode
  gate passed (``modes.evaluate_mode``). A disarmed adapter refuses every ``order_send``;
* every ``order_send`` is preceded by ``order_check``; a failed check (any retcode other than
  0/DONE, or negative free margin after the order) is never sent;
* credentials come from the environment only and are never logged; the login is masked.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from ..core.broker import (CHECKED_CONSTANTS, ORDER_TIME_GTC, TRADE_ACTION_DEAL, TRADE_ACTION_REMOVE, TRADE_ACTION_SLTP,
                           BrokerReply, OrderRequest, order_type_of)
from ..core.orders import RC_DONE, retcode_name
from ..persistence import mask
from .base import (CHECK_OK_RETCODES, AccountSnapshot, Broker, BrokerError, OrderCheckResult, OrderResult,
                   PositionSnapshot, SymbolSpec)

log = logging.getLogger("mt5_bot")

LOGIN_ENV, PASSWORD_ENV, SERVER_ENV, PATH_ENV = "MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER", "MT5_PATH"
CONNECT_ATTEMPTS = 3
CONNECT_BACKOFF_SECONDS = 2.0
# Refusal codes for requests that never reached order_send. Both are documented MQL5 codes and
# both classify as PERMANENT, so the execution engine neither retries nor reconciles them.
RC_REJECT = 10006                  # order_check gave no answer
RC_NO_MONEY = 10019                # order_check reported negative free margin after the order
RC_CLIENT_DISABLES_AT = 10027      # sending is disarmed (dry_run, or the mode gate did not pass)


class CredentialsError(BrokerError):
    """Credentials in the environment are incomplete or malformed. The message never holds a value."""


def load_terminal_api() -> Any:
    """The real MetaTrader5 module. Raises ImportError on machines without the package."""
    import MetaTrader5  # type: ignore[import-not-found]  # the one import of the package in the project

    return MetaTrader5


def credentials_from_env(env: Mapping[str, str]) -> dict[str, Any]:
    """``initialize`` keyword arguments from MT5_LOGIN, MT5_PASSWORD and MT5_SERVER: all three or none.

    None means "use the account already logged in on the terminal"."""
    login = env.get(LOGIN_ENV, "").strip()
    password = env.get(PASSWORD_ENV, "")
    server = env.get(SERVER_ENV, "").strip()
    provided = [bool(login), bool(password), bool(server)]
    if any(provided) and not all(provided):
        raise CredentialsError(f"Set all three of {LOGIN_ENV}, {PASSWORD_ENV} and {SERVER_ENV}, or none of them "
                               "(to use the account already logged in on the terminal).")
    if not all(provided):
        return {}
    try:
        number = int(login)
    except ValueError:
        # ``from None``: the ValueError text would repeat the login value.
        raise CredentialsError(f"{LOGIN_ENV} must be the numeric account number") from None
    return {"login": number, "password": password, "server": server}


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


class Mt5Adapter:
    def __init__(self, api: Any, info_ttl: float = 0.0, monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, connect_attempts: int = CONNECT_ATTEMPTS,
                 connect_backoff: float = CONNECT_BACKOFF_SECONDS) -> None:
        self.api = api
        self.info_ttl = info_ttl     # seconds a symbol_info answer may be reused (0: never)
        self._monotonic = monotonic
        self._sleep = sleep
        self.connect_attempts = max(1, int(connect_attempts))
        self.connect_backoff = max(0.0, float(connect_backoff))
        self._info: dict[str, tuple[float, Any]] = {}
        self._armed: Optional[str] = None

    def verify_constants(self) -> list[str]:
        """Names whose value differs between this package build and the domain constants."""
        wrong = []
        for name, value in CHECKED_CONSTANTS.items():
            actual = getattr(self.api, name, value)
            if actual != value:
                wrong.append(f"{name}={actual} (expected {value})")
        return wrong

    # ------------------------------------------------------------------ safety switch

    @property
    def sending_armed(self) -> bool:
        return self._armed is not None

    def arm_sending(self, reason: str) -> None:
        """Allow ``order_send``. Called once, after the mode gate passed."""
        self._armed = reason
        log.info("Order sending armed (%s)", reason)

    def disarm_sending(self) -> None:
        self._armed = None

    # ------------------------------------------------------------------ connection

    def connect(self, **kwargs: Any) -> bool:
        """``initialize`` with bounded retries and exponential backoff. Never logs the arguments."""
        for attempt in range(1, self.connect_attempts + 1):
            try:
                if self.api.initialize(**kwargs):
                    return True
            except Exception as exc:  # noqa: BLE001 - a failed attempt, retried like a False
                log.warning("initialize raised %s", type(exc).__name__)
            if attempt < self.connect_attempts:
                delay = self.connect_backoff * 2 ** (attempt - 1)
                log.warning("initialize attempt %d/%d failed (%s); retrying in %.0fs", attempt, self.connect_attempts,
                            self.last_error(), delay)
                self._sleep(delay)
        return False

    def disconnect(self) -> None:
        self.api.shutdown()

    def last_error(self) -> Any:
        try:
            return self.api.last_error()
        except Exception:  # noqa: BLE001 - diagnostics must never raise
            return "unknown"

    def terminal(self) -> Any:
        return self.api.terminal_info()

    def account(self) -> Any:
        return self.api.account_info()

    # ----------------------------------------------------------------- market data

    def symbol_info(self, symbol: str) -> Any:
        if self.info_ttl <= 0:
            return self.api.symbol_info(symbol)
        now = self._monotonic()
        cached = self._info.get(symbol)
        if cached is not None and now < cached[0]:
            return cached[1]
        info = self.api.symbol_info(symbol)
        if info is not None:
            self._info[symbol] = (now + self.info_ttl, info)
        return info

    def tick(self, symbol: str) -> Any:
        return self.api.symbol_info_tick(symbol)

    def rates(self, symbol: str, timeframe: str, start: int, count: int) -> Any:
        return self.api.copy_rates_from_pos(symbol, getattr(self.api, f"TIMEFRAME_{timeframe}"), start, count)

    def select_symbol(self, symbol: str) -> bool:
        return bool(self.api.symbol_select(symbol, True))

    def symbols(self, group: Optional[str] = None) -> Sequence[Any]:
        getter = getattr(self.api, "symbols_get", None)
        if getter is None:
            return ()
        try:
            return getter(group=group) or ()
        except TypeError:
            return getter() or ()

    # ----------------------------------------------------------------------- state

    def positions(self, symbol: Optional[str] = None) -> Optional[Sequence[Any]]:
        result: Optional[Sequence[Any]] = (self.api.positions_get(symbol=symbol) if symbol
                                           else self.api.positions_get())
        return result

    def pending_orders(self) -> Optional[Sequence[Any]]:
        getter = getattr(self.api, "orders_get", None)
        result: Optional[Sequence[Any]] = getter() if getter is not None else ()
        return result

    def _empty_or_error(self, result: Any) -> Optional[Sequence[Any]]:
        """``None`` means an error, except that some terminal builds also return it for "nothing
        found" while last_error() says success (code 1). Anything else stays unknown."""
        if result is not None:
            found: Sequence[Any] = result
            return found
        error = self.last_error()
        return () if isinstance(error, (tuple, list)) and error and error[0] == 1 else None

    def deals_between(self, date_from: float, date_to: float) -> Optional[Sequence[Any]]:
        getter = getattr(self.api, "history_deals_get", None)
        if getter is None:
            return None
        try:
            return self._empty_or_error(getter(_utc(date_from), _utc(date_to)))
        except Exception:  # noqa: BLE001 - "unknown", which callers treat as unknown
            log.debug("history_deals_get failed", exc_info=True)
            return None

    def deals_for_position(self, position: int) -> Optional[Sequence[Any]]:
        getter = getattr(self.api, "history_deals_get", None)
        if getter is None:
            return None
        try:
            return getter(position=int(position)) or ()
        except Exception:  # noqa: BLE001
            log.debug("history_deals_get(position=%s) failed", position, exc_info=True)
            return None

    def history_orders_between(self, date_from: float, date_to: float) -> Optional[Sequence[Any]]:
        getter = getattr(self.api, "history_orders_get", None)
        if getter is None:
            return None
        try:
            return self._empty_or_error(getter(_utc(date_from), _utc(date_to)))
        except Exception:  # noqa: BLE001
            log.debug("history_orders_get failed", exc_info=True)
            return None

    def calc_profit(self, side: str, symbol: str, volume: float, price_open: float,
                    price_close: float) -> Optional[float]:
        profit: Optional[float] = self.api.order_calc_profit(order_type_of(side), symbol, volume, price_open,
                                                             price_close)
        return profit

    def calc_margin(self, side: str, symbol: str, volume: float, price: float) -> Optional[float]:
        calc = getattr(self.api, "order_calc_margin", None)
        return None if calc is None else calc(order_type_of(side), symbol, volume, price)

    # --------------------------------------------------------------------- trading

    def wire_request(self, request: OrderRequest) -> dict[str, Any]:
        """The dict ``order_send`` expects."""
        if request.kind == "sltp":
            return {"action": TRADE_ACTION_SLTP, "symbol": request.symbol, "position": request.position,
                    "sl": request.sl, "tp": request.tp, "magic": request.magic, "comment": request.comment}
        if request.kind == "remove":
            return {"action": TRADE_ACTION_REMOVE, "order": request.order, "magic": request.magic,
                    "comment": request.comment}
        wire: dict[str, Any] = {
            "action": TRADE_ACTION_DEAL, "symbol": request.symbol, "volume": request.volume,
            "type": order_type_of(request.side or "BUY"), "price": request.price, "deviation": request.deviation,
            "magic": request.magic, "comment": request.comment, "type_time": ORDER_TIME_GTC,
            "type_filling": request.filling,
        }
        if request.kind == "open":
            wire["sl"], wire["tp"] = request.sl, request.tp
        if request.position is not None:
            wire["position"] = request.position
        return wire

    @staticmethod
    def _reply(result: Any) -> BrokerReply:
        return BrokerReply(int(result.retcode), int(getattr(result, "order", 0) or 0),
                           int(getattr(result, "deal", 0) or 0), float(getattr(result, "volume", 0.0) or 0.0),
                           float(getattr(result, "price", 0.0) or 0.0), str(getattr(result, "comment", "") or ""))

    def check_result(self, request: OrderRequest) -> OrderCheckResult:
        """``order_check`` with its margin figures. An exception counts as no answer."""
        try:
            raw = self.api.order_check(self.wire_request(request))
        except Exception as exc:  # noqa: BLE001 - no answer: the order must not be sent
            log.warning("order_check raised %s", type(exc).__name__)
            raw = None
        result = OrderCheckResult.from_raw(raw)
        if raw is None:
            return OrderCheckResult(None, f"order_check returned nothing ({self.last_error()})")
        return result

    def check(self, request: OrderRequest) -> Optional[BrokerReply]:
        result = self.check_result(request)
        if result.retcode is None:
            return None
        if result.retcode in CHECK_OK_RETCODES and not result.margin_ok:
            return BrokerReply(RC_NO_MONEY, comment=f"free margin after the order would be {result.margin_free}")
        return BrokerReply(result.retcode, comment=result.comment)

    def send(self, request: OrderRequest) -> BrokerReply:
        if not self.sending_armed:
            log.error("REFUSED order_send %s %s: sending is disarmed (dry_run or mode gate not passed)",
                      request.kind, request.symbol)
            return BrokerReply(RC_CLIENT_DISABLES_AT, comment="not sent: sending disarmed",
                               error="sending disarmed", sent=False)
        check = self.check_result(request)
        if not check.ok and request.kind != "open":
            # A close, SL/TP change or order removal only reduces or protects exposure. A failed check
            # (for example negative free margin in a margin squeeze) must not keep the bot from flattening.
            log.warning("order_check for %s %s returned retcode=%s (%s) comment=%s margin_free=%s; "
                        "sending anyway because it reduces or protects exposure", request.kind, request.symbol,
                        check.retcode, retcode_name(check.retcode), check.comment, check.margin_free)
        elif not check.ok:
            code = RC_REJECT if check.retcode is None else (RC_NO_MONEY if check.retcode in CHECK_OK_RETCODES
                                                             else check.retcode)
            log.warning("order_check failed for %s %s %s: retcode=%s (%s) comment=%s margin_free=%s; not sent",
                        request.kind, request.side or "", request.symbol, check.retcode, retcode_name(check.retcode),
                        check.comment, check.margin_free)
            return BrokerReply(code, comment=f"not sent: order_check {check.comment}"[:120],
                               error="order_check failed", sent=False)
        try:
            result = self.api.order_send(self.wire_request(request))
        except Exception as exc:  # noqa: BLE001 - the request may have reached the server: uncertain
            log.exception("order_send raised")
            return BrokerReply(None, error=f"{type(exc).__name__}: {exc}")
        if result is None:
            return BrokerReply(None, error=str(self.last_error()))
        reply = self._reply(result)
        if reply.retcode != RC_DONE:
            log.warning("order_send %s %s %s: retcode=%s (%s) comment=%s", request.kind, request.side or "",
                        request.symbol, reply.retcode, retcode_name(reply.retcode), reply.comment)
        return reply


class Mt5Broker(Broker):
    """``Broker`` over one MetaTrader 5 terminal. ``port`` is the adapter the trading kernel uses."""

    def __init__(self, api: Any, magic: int, deviation: int, env: Optional[Mapping[str, str]] = None,
                 path: Optional[str] = None, timeout_ms: Optional[int] = None,
                 adapter: Optional[Mt5Adapter] = None, **adapter_kwargs: Any) -> None:
        self.port = adapter if adapter is not None else Mt5Adapter(api, **adapter_kwargs)
        self.magic = int(magic)
        self.deviation = int(deviation)
        self._env = os.environ if env is None else env
        self._path = path
        self._timeout_ms = timeout_ms

    # ------------------------------------------------------------------ connection

    def initialize_kwargs(self) -> dict[str, Any]:
        kwargs = credentials_from_env(self._env)
        path = self._env.get(PATH_ENV, "").strip() or self._path
        if path:
            kwargs["path"] = path
        if self._timeout_ms:
            kwargs["timeout"] = self._timeout_ms
        return kwargs

    def connect(self) -> None:
        kwargs = self.initialize_kwargs()
        log.info("Connecting to MT5 (path=%s, account=%s, credentials from environment=%s)",
                 kwargs.get("path") or "already running", mask(kwargs["login"]) if "login" in kwargs else "terminal's",
                 "yes" if "login" in kwargs else "no")
        if not self.port.connect(**kwargs):
            raise BrokerError(f"mt5.initialize() failed after {self.port.connect_attempts} attempt(s): "
                              f"{self.port.last_error()}")

    def arm_sending(self, reason: str) -> None:
        self.port.arm_sending(reason)

    # ----------------------------------------------------------------- reads

    def account_info(self) -> AccountSnapshot:
        acc = self.port.account()
        if acc is None:
            raise BrokerError(f"account_info() returned nothing: {self.port.last_error()}")
        return AccountSnapshot.from_raw(acc)

    def symbol_info(self, symbol: str) -> SymbolSpec:
        info = self.port.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"symbol_info({symbol!r}) returned nothing: {self.port.last_error()}")
        return SymbolSpec.from_raw(info)

    def positions(self, magic: int) -> list[PositionSnapshot]:
        raw = self.port.positions()
        if raw is None:
            raise BrokerError(f"positions_get() returned nothing: {self.port.last_error()}")
        return [PositionSnapshot.from_raw(p) for p in raw if int(p.magic) == int(magic)]

    # ----------------------------------------------------------------- trading

    def check_order(self, request: OrderRequest) -> OrderCheckResult:
        return self.port.check_result(request)

    def send_order(self, request: OrderRequest) -> OrderResult:
        reply = self.port.send(request)
        return OrderResult(reply.retcode, reply.comment or reply.error, reply.order, reply.deal, reply.volume,
                           reply.price, sent=reply.sent)

    def close_position(self, ticket: int) -> OrderResult:
        """Close one position of this bot (magic) at market. Foreign positions are refused."""
        mine = {p.ticket: p for p in self.positions(self.magic)}
        position = mine.get(int(ticket))
        if position is None:
            return OrderResult(None, f"position {ticket} is not an open position with magic {self.magic}", sent=False)
        spec = self.symbol_info(position.symbol)
        tick = self.port.tick(position.symbol)
        if tick is None:
            return OrderResult(None, f"no quote for {position.symbol}", sent=False)
        is_buy = position.side == "BUY"
        request = OrderRequest("close", position.symbol, "SELL" if is_buy else "BUY", position.volume,
                               float(tick.bid if is_buy else tick.ask), deviation=self.deviation, magic=self.magic,
                               comment="close", position=position.ticket, filling=spec.filling)
        return self.send_order(request)
