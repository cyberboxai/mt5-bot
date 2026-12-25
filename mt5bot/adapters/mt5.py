"""Compatibility import path. The MetaTrader 5 code lives in ``mt5bot.broker.mt5``."""

from __future__ import annotations

from ..broker.mt5 import Mt5Adapter, load_terminal_api

__all__ = ["Mt5Adapter", "load_terminal_api"]
