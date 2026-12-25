"""Audit trail: one JSON line per trading event, and one CSV row per trade.

``audit.jsonl`` (rotating) records every signal, sizing decision, skip reason, order check, order
request, broker answer, fill price and position change. ``trades.csv`` holds one row per trade
event with the columns in ``TRADE_COLUMNS``. Both live in the account's state folder and both pass
through the secret redactor; neither ever holds a password, a token or a full account number.

Auditing must never break trading: every write failure is logged and swallowed.
"""

from __future__ import annotations

import csv
import json
import logging
import logging.handlers
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .advisor.redact import REDACTOR

log = logging.getLogger("mt5_bot")

AUDIT_FILE = "audit.jsonl"
TRADES_FILE = "trades.csv"
AUDIT_MAX_BYTES = 5 * 1024 * 1024
AUDIT_BACKUP_COUNT = 10
TRADE_COLUMNS = ("timestamp_utc", "symbol", "side", "lots", "entry", "sl", "tp", "risk_usd", "mode", "ticket",
                 "result")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class AuditTrail:
    def __init__(self, folder: Path, mode: str, clock: Callable[[], float] = time.time) -> None:
        self.folder = Path(folder)
        self.mode = mode
        self._clock = clock
        self.folder.mkdir(parents=True, exist_ok=True)
        # A private (unregistered) logger: two bots in one process never share handlers.
        self._logger = logging.Logger("mt5_bot.audit", logging.INFO)
        self._handler = logging.handlers.RotatingFileHandler(self.folder / AUDIT_FILE, maxBytes=AUDIT_MAX_BYTES,
                                                             backupCount=AUDIT_BACKUP_COUNT, encoding="utf-8")
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(self._handler)
        self.trades_path = self.folder / TRADES_FILE

    def event(self, kind: str, **fields: Any) -> None:
        """One JSON line: ``{"ts", "event", "mode", ...fields}``."""
        try:
            entry = {"ts": _iso(self._clock()), "event": kind, "mode": self.mode, **fields}
            self._logger.info(REDACTOR.redact(json.dumps(entry, ensure_ascii=False, default=str)))
        except Exception:  # noqa: BLE001 - auditing never stops trading
            log.debug("audit event %s not written", kind, exc_info=True)

    def trade(self, symbol: str, side: Optional[str], lots: float, entry: Optional[float], sl: Optional[float],
              tp: Optional[float], risk_usd: Optional[float], ticket: Optional[int], result: str) -> None:
        """Append one row to trades.csv (header on first write)."""
        row = {"timestamp_utc": _iso(self._clock()), "symbol": symbol, "side": side or "", "lots": lots,
               "entry": "" if entry is None else entry, "sl": "" if sl is None else sl,
               "tp": "" if tp is None else tp, "risk_usd": "" if risk_usd is None else round(float(risk_usd), 2),
               "mode": self.mode, "ticket": "" if ticket is None else ticket, "result": REDACTOR.redact(result)}
        try:
            new = not self.trades_path.exists()
            with open(self.trades_path, "a", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=TRADE_COLUMNS)
                if new:
                    writer.writeheader()
                writer.writerow(row)
        except OSError:
            log.exception("trades.csv row not written")
        self.event("trade", **row)

    def close(self) -> None:
        self._handler.close()
        self._logger.removeHandler(self._handler)
