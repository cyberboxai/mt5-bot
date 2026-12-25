"""v4.3 safety layer: broker interface, execution modes, small-account sizing, kill switch, audit.

Fully offline: every test runs against the FakeMT5 terminal or the module stub installed by
conftest.py. No test can reach a real terminal or account.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import FakeMT5, FixedSource
from mt5bot import bot as botmod
from mt5bot import cli
from mt5bot.broker.base import AccountSnapshot, BrokerError, OrderCheckResult
from mt5bot.broker.mt5 import RC_CLIENT_DISABLES_AT, Mt5Adapter, Mt5Broker
from mt5bot.config import Config
from mt5bot.config_migration import migrate_config_dict
from mt5bot.core import broker as br
from mt5bot.core.broker import OrderRequest
from mt5bot.modes import LIVE_CONFIRM_ENV, LIVE_CONFIRM_PHRASE, evaluate_mode
from mt5bot.risk import (SKIP_MIN_LOT, EquityGuard, SymbolSpec, loss_at_stop, lots_for_risk, plan_trade,
                         size_for_risk, trading_day)

log = logging.getLogger("mt5_bot")

MAGIC = 510001
LIVE_LOGIN = 87654321
LIVE_ENV = {LIVE_CONFIRM_ENV: LIVE_CONFIRM_PHRASE}
LIVE_SETTINGS: dict[str, Any] = {
    "mode": "live", "expected_login": LIVE_LOGIN, "min_balance_usd": 30.0,
    "risk_limits": {"max_daily_loss_pct": 3.0, "max_trades_per_day": 5},
}

# (name, tick_size, tick_value per lot in USD, stop distance in price). Two very different tick values.
EURUSD = ("EURUSD", 0.00001, 1.0, 0.0030)       # 30 pips
USDJPY = ("USDJPY", 0.001, 0.6667, 0.20)        # 20 pips, about 150 JPY per USD


def started(bot: Any) -> Any:
    """Start the bot and consume the first loop, which only records the current bar."""
    bot.startup()
    assert bot.run_once() is None
    return bot


def opening_sends(fake: FakeMT5) -> list[dict]:
    return [r for r in fake.sends if r.get("action") == fake.TRADE_ACTION_DEAL and "position" not in r]


def make_real(fake: FakeMT5, balance: float = 65.0, login: int = LIVE_LOGIN) -> None:
    fake.account.trade_mode = fake.ACCOUNT_TRADE_MODE_REAL
    fake.account.login = login
    fake.account.balance = fake.account.equity = balance


# ----------------------------------------------------------------------- lot sizing


class TestLotSizing:
    @pytest.mark.parametrize("symbol, balance, lots, risk", [
        (EURUSD, 30.0, 0.0, 0.0),        # 1% = 0.30; the minimum lot risks 3.00
        (EURUSD, 50.0, 0.0, 0.0),        # 1% = 0.50
        (EURUSD, 500.0, 0.01, 3.0),      # 5.00 / 300 per lot = 0.0166 -> 0.01
        (EURUSD, 5000.0, 0.16, 48.0),    # 50.00 / 300 = 0.1666 -> 0.16
        (USDJPY, 30.0, 0.0, 0.0),        # 0.30; the minimum lot risks 1.3334
        (USDJPY, 50.0, 0.0, 0.0),
        (USDJPY, 500.0, 0.03, 4.0002),   # 5.00 / 133.34 = 0.0375 -> 0.03
        (USDJPY, 5000.0, 0.37, 49.3358),  # 50.00 / 133.34 = 0.3749 -> 0.37
    ])
    def test_lot_from_risk(self, symbol: tuple, balance: float, lots: float, risk: float) -> None:
        _name, tick_size, tick_value, stop = symbol
        allowed = balance * 1.0 / 100.0
        decision = size_for_risk(allowed, stop, tick_size, tick_value, 0.01, 100.0, 0.01)
        assert decision.lots == lots
        assert decision.risk_money == pytest.approx(risk, abs=1e-9)
        assert decision.risk_money <= allowed + 1e-12
        if lots == 0.0:
            assert decision.skipped and decision.reason.startswith(SKIP_MIN_LOT)

    def test_loss_formula_is_exact_decimal(self) -> None:
        # stop_distance / tick_size * tick_value * lots, without float drift
        assert loss_at_stop(0.0030, 0.00001, 1.0, 0.01) == Decimal("3")
        assert loss_at_stop(0.20, 0.001, 0.6667, 0.37) == Decimal("49.3358")
        with pytest.raises(ValueError):
            loss_at_stop(0.01, 0.0, 1.0, 1.0)

    def test_tick_value_changes_the_lot(self) -> None:
        eur = size_for_risk(50.0, 0.0030, 0.00001, 1.0, 0.01, 100.0, 0.01)
        jpy = size_for_risk(50.0, 0.0030, 0.001, 0.6667, 0.01, 100.0, 0.01)
        assert eur.lots == 0.16 and jpy.lots > eur.lots


class TestMinLotSkip:
    def test_30_usd_with_30_pip_stop_is_skipped(self) -> None:
        decision = size_for_risk(30.0 * 0.01, 0.0030, 0.00001, 1.0, 0.01, 100.0, 0.01)
        assert decision.skipped
        assert decision.reason.startswith("SKIPPED: min_lot_risk_exceeds_limit")
        assert "3.00" in decision.reason and "0.30" in decision.reason   # the numbers are logged
        assert decision.min_lot_risk == pytest.approx(3.0)

    def test_planner_skips_instead_of_rounding_up(self) -> None:
        spec = SymbolSpec("EURUSD", 0.00001, 5, 1.0, 0.00001, 100_000, 0.01, 100.0, 0.01)
        # ATR 0.0015 x 2 = 300 points (30 pips)
        result = plan_trade("BUY", 0.0015, 2.0, 3.0, 1.1001, 10, spec, 30.0, 1.0, 0.0, 0.0)
        assert result.plan is None
        assert result.reason.startswith(SKIP_MIN_LOT)
        assert "would risk 3.00" in result.reason and "allowed 0.30" in result.reason

    def test_max_loss_usd_caps_the_risk_and_the_min_lot(self) -> None:
        spec = SymbolSpec("EURUSD", 0.00001, 5, 1.0, 0.00001, 100_000, 0.01, 100.0, 0.01)
        capped = plan_trade("BUY", 0.0015, 2.0, 3.0, 1.1001, 10, spec, 5000.0, 1.0, 0.0, 0.0, max_risk_money=10.0)
        assert capped.plan is not None and capped.plan.planned_risk <= 10.0 and capped.plan.volume == 0.03
        refused = plan_trade("BUY", 0.0015, 2.0, 3.0, 1.1001, 10, spec, 300.0, 1.0, 0.0, 0.0,
                             min_lot_cap_pct=2.0, max_risk_money=2.0)
        assert refused.plan is None and refused.reason.startswith(SKIP_MIN_LOT)

    def test_bot_logs_skip_and_sends_nothing_on_a_30_usd_account(self, make_bot, fake_mt5: FakeMT5,
                                                                 caplog: pytest.LogCaptureFixture) -> None:
        fake_mt5.account.equity = fake_mt5.account.balance = 30.0
        caplog.set_level(logging.INFO, logger="mt5_bot")
        bot = started(make_bot(source=FixedSource("BUY", 0.0015), risk_per_trade_pct_demo=None,
                               max_total_open_risk_pct=None))
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert "SKIPPED: min_lot_risk_exceeds_limit" in caplog.text
        assert opening_sends(fake_mt5) == [] and fake_mt5.checks == []


class TestRounding:
    @pytest.mark.parametrize("risk, per_lot, step, expected", [
        (5.99, 300.0, 0.01, 0.01),      # 0.01997 -> 0.01, never 0.02
        (8.99, 300.0, 0.01, 0.02),
        (0.3, 1.0, 0.1, 0.3),           # exact on the step, no float artefact (0.3 / 0.1)
        (29.99, 100.0, 0.1, 0.2),
        (1000.0, 1.0, 0.01, 100.0),     # capped at volume_max
    ])
    def test_rounds_down_to_step(self, risk: float, per_lot: float, step: float, expected: float) -> None:
        lots = lots_for_risk(risk, per_lot, 0.01, 100.0, step)
        assert lots == expected
        assert lots * per_lot <= risk + 1e-9

    def test_never_rounds_up_to_the_minimum(self) -> None:
        assert lots_for_risk(2.99, 300.0, 0.01, 100.0, 0.01) == 0.0


# --------------------------------------------------------------------- mode gates


def snapshot(trade_mode: int = br.ACCOUNT_TRADE_MODE_REAL, login: int = LIVE_LOGIN, balance: float = 65.0,
             currency: str = "USD") -> AccountSnapshot:
    return AccountSnapshot(login, "Broker-Live", balance, balance, currency, 500, trade_mode)


class TestModeGate:
    def test_dry_run_never_may_send(self) -> None:
        decision = evaluate_mode("dry_run", snapshot(), LIVE_ENV, LIVE_LOGIN, 30.0)
        assert decision.allowed and not decision.may_send

    def test_live_with_every_condition_may_send(self) -> None:
        decision = evaluate_mode("live", snapshot(), LIVE_ENV, LIVE_LOGIN, 30.0)
        assert decision.allowed and decision.may_send

    @pytest.mark.parametrize("env", [{}, {LIVE_CONFIRM_ENV: "i accept real money risk"},
                                     {LIVE_CONFIRM_ENV: LIVE_CONFIRM_PHRASE + " "}, {LIVE_CONFIRM_ENV: "yes"}])
    def test_live_refuses_without_the_exact_phrase(self, env: dict) -> None:
        decision = evaluate_mode("live", snapshot(), env, LIVE_LOGIN, 30.0)
        assert not decision.may_send and any(LIVE_CONFIRM_ENV in p for p in decision.problems)

    def test_live_refuses_another_login(self) -> None:
        decision = evaluate_mode("live", snapshot(login=11111111), LIVE_ENV, LIVE_LOGIN, 30.0)
        assert not decision.may_send and any("expected_login" in p for p in decision.problems)
        assert "11111111" not in " ".join(decision.problems)    # masked

    def test_live_refuses_a_demo_account(self) -> None:
        decision = evaluate_mode("live", snapshot(br.ACCOUNT_TRADE_MODE_DEMO), LIVE_ENV, LIVE_LOGIN, 30.0)
        assert not decision.may_send and any("not REAL" in p for p in decision.problems)

    def test_live_refuses_a_low_balance_or_other_currency(self) -> None:
        assert not evaluate_mode("live", snapshot(balance=29.99), LIVE_ENV, LIVE_LOGIN, 30.0).may_send
        assert not evaluate_mode("live", snapshot(currency="EUR"), LIVE_ENV, LIVE_LOGIN, 30.0).may_send

    def test_live_lists_every_failure(self) -> None:
        decision = evaluate_mode("live", snapshot(br.ACCOUNT_TRADE_MODE_DEMO, login=1, balance=1.0), {},
                                 LIVE_LOGIN, 30.0)
        assert len(decision.problems) == 4

    def test_demo_refuses_a_real_account(self) -> None:
        assert not evaluate_mode("demo", snapshot(), {}, None, None).allowed
        assert not evaluate_mode("demo", snapshot(br.ACCOUNT_TRADE_MODE_CONTEST), {}, None, None).allowed
        assert evaluate_mode("demo", snapshot(br.ACCOUNT_TRADE_MODE_DEMO), {}, None, None).may_send


class TestModeConfig:
    def test_default_mode_is_dry_run(self) -> None:
        assert Config().mode == "dry_run" and Config().dry_run
        assert Config.load(Path(__file__).resolve().parent.parent / "config.example.json").mode == "dry_run"

    def test_live_needs_explicit_limits(self) -> None:
        with pytest.raises(ValueError, match="expected_login"):
            Config.from_dict({"mode": "live"})
        with pytest.raises(ValueError, match="max_trades_per_day"):
            Config.from_dict({**LIVE_SETTINGS, "risk_limits": {"max_daily_loss_pct": 3.0}})
        assert Config.from_dict(LIVE_SETTINGS).mode == "live"

    def test_old_keys_are_refused_with_guidance(self) -> None:
        with pytest.raises(ValueError, match="use mode"):
            Config.from_dict({"account_mode": "real"})

    @pytest.mark.parametrize("old", [
        {"account_mode": "real", "real_money_confirmed": True, "dry_run": False},
        {"account_mode": "any", "real_money_confirmed": True},
        {"account_mode": "auto"}, {"dry_run": False},
    ])
    def test_migration_never_selects_live(self, old: dict) -> None:
        migrated, notices = migrate_config_dict(old)
        assert migrated["mode"] == "dry_run" and notices
        assert migrated["_legacy_v42"] == old

    def test_command_line_cannot_select_live(self) -> None:
        with pytest.raises(SystemExit):
            cli.parse_args(["--mode", "live"])


class TestModeGatesInTheBot:
    def test_dry_run_never_calls_order_send(self, make_bot, fake_mt5: FakeMT5) -> None:
        bot = started(make_bot(mode="dry_run"))
        assert not bot.broker.sending_armed
        for _ in range(3):
            fake_mt5.advance_bar("EURUSD")
            bot.run_once()
        assert fake_mt5.checks, "the pipeline runs and checks the order"
        assert fake_mt5.sends == []
        rows = (bot.state_dir / "trades.csv").read_text(encoding="utf-8")
        assert "DRY_RUN" in rows and ",dry_run," in rows

    def test_disarmed_adapter_refuses_order_send(self, fake_mt5: FakeMT5) -> None:
        reply = Mt5Adapter(fake_mt5).send(OrderRequest("open", "EURUSD", "BUY", 0.01, 1.1, 1.09, 1.12))
        assert reply.retcode == RC_CLIENT_DISABLES_AT
        assert fake_mt5.sends == [] and fake_mt5.checks == []

    def test_demo_mode_sends_on_a_demo_account(self, make_bot, fake_mt5: FakeMT5) -> None:
        bot = started(make_bot(mode="demo"))
        assert bot.broker.sending_armed
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert len(opening_sends(fake_mt5)) == 1

    def test_demo_mode_refuses_a_real_account(self, make_bot, fake_mt5: FakeMT5) -> None:
        make_real(fake_mt5, balance=10_000.0)
        with pytest.raises(botmod.AccountPolicyError, match="not DEMO"):
            make_bot(mode="demo").startup()

    @pytest.mark.parametrize("env, account", [
        ({}, "real"),                                              # no confirmation
        ({LIVE_CONFIRM_ENV: "I accept real money risk"}, "real"),  # not the exact string
        (LIVE_ENV, "other_login"),
        (LIVE_ENV, "demo"),
    ])
    def test_live_refuses_to_start(self, make_bot, fake_mt5: FakeMT5, env: dict, account: str) -> None:
        if account == "real":
            make_real(fake_mt5)
        elif account == "other_login":
            make_real(fake_mt5, login=11111111)
        else:
            fake_mt5.account.login = LIVE_LOGIN
        bot = make_bot(env=dict(env), **LIVE_SETTINGS)
        with pytest.raises(botmod.AccountPolicyError):
            bot.startup()
        assert not bot.broker.sending_armed
        assert fake_mt5.sends == []

    def test_live_starts_only_with_every_condition(self, make_bot, fake_mt5: FakeMT5) -> None:
        make_real(fake_mt5)
        bot = started(make_bot(env=dict(LIVE_ENV), **LIVE_SETTINGS))
        assert bot.broker.sending_armed and bot.is_real

    def test_live_refusal_exits_non_zero(self, fake_mt5: FakeMT5, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({**LIVE_SETTINGS, "state_root": str(tmp_path / "state"),
                                        "log_file": str(tmp_path / "bot.log"),
                                        "health_file": str(tmp_path / "health.json"),
                                        "kill_switch_file": str(tmp_path / "KILL"), "telegram_enabled": False,
                                        "panel": {"enabled": False}}))
        fake_mt5.account.login = LIVE_LOGIN    # a DEMO account
        monkeypatch.setattr(botmod, "load_terminal_api", lambda: fake_mt5)
        monkeypatch.setenv(LIVE_CONFIRM_ENV, LIVE_CONFIRM_PHRASE)
        try:
            code = cli.main(["--config", str(cfg_path), "--no-claude"])
        finally:
            cli.log.handlers.clear()
            cli.log.propagate = True
        assert code == botmod.EXIT_SAFETY_STOP != 0
        assert fake_mt5.sends == []


# ------------------------------------------------------------------- kill switch


class TestDailyKillSwitch:
    def test_trading_day_is_utc_plus_offset(self) -> None:
        late = 1_767_225_600 - 1800    # 2025-12-31 23:30 UTC
        assert trading_day(late, 0) == "2025-12-31"
        assert trading_day(late, 1) == "2026-01-01"

    def test_trip_and_entry_count_persist_across_restart(self, tmp_path: Path) -> None:
        guard = EquityGuard(tmp_path)
        assert guard.update("2026-01-05", 100.0, 3.0, 20.0) == ["new_day"]
        guard.record_entry()
        guard.record_entry()
        assert guard.update("2026-01-05", 96.9, 3.0, 20.0) == ["daily_limit"]
        restarted = EquityGuard(tmp_path)          # a restart reads risk_state.json
        assert restarted.halted_reason and "next trading day" in restarted.halted_reason
        assert restarted.state.trades_today == 2
        assert restarted.trade_limit_reason(2) is not None and restarted.trade_limit_reason(3) is None
        restarted.update("2026-01-06", 96.9, 3.0, 20.0)
        assert restarted.halted_reason is None and restarted.state.trades_today == 0

    def test_corrupt_counter_refuses_instead_of_resetting(self, tmp_path: Path) -> None:
        (tmp_path / "risk_state.json").write_text(json.dumps({"day": "2026-01-05", "trades_today": "lots"}))
        with pytest.raises(ValueError, match="corrupt"):
            EquityGuard(tmp_path)

    def test_kill_switch_blocks_entries_closes_nothing_and_survives_restart(self, make_bot, make_cfg,
                                                                           fake_mt5: FakeMT5) -> None:
        mine = fake_mt5.add_position("EURUSD", "BUY", magic=MAGIC, sl=1.09, tp=1.12)
        cfg = make_cfg(close_on_opposite=False, risk_limits={"max_daily_loss_pct": 2.0})
        bot = started(make_bot(cfg=cfg, source=FixedSource("SELL")))
        fake_mt5.account.equity = 9_790.0          # -2.1% floating
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert bot.guard.state.daily_halted
        assert fake_mt5.sends == [] and fake_mt5.positions == [mine]   # nothing closed, nothing opened
        bot.close()
        restarted = started(make_bot(cfg=cfg, source=FixedSource("SELL")))
        fake_mt5.advance_bar("EURUSD")
        restarted.run_once()
        assert restarted.guard.state.daily_halted
        assert "next trading day" in (restarted._entry_block_reason() or "")
        assert fake_mt5.sends == []

    def test_max_trades_per_day_blocks_further_entries(self, make_bot, make_cfg, fake_mt5: FakeMT5) -> None:
        cfg = make_cfg(risk_limits={"max_trades_per_day": 1}, close_on_opposite=False)
        bot = started(make_bot(cfg=cfg))
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert len(opening_sends(fake_mt5)) == 1 and bot.guard.state.trades_today == 1
        fake_mt5.positions.clear()                  # closed at the broker
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert len(opening_sends(fake_mt5)) == 1
        assert "max_trades_per_day" in (bot._entry_block_reason() or "")


# ---------------------------------------------------------------------- retcodes


class TestRetcodes:
    @pytest.mark.parametrize("retcode", [10004, 10019, 10018])   # REQUOTE, NO_MONEY, MARKET_CLOSED
    def test_send_rejection_does_not_crash_the_loop(self, make_bot, fake_mt5: FakeMT5, retcode: int,
                                                    caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger="mt5_bot")
        bot = started(make_bot())
        fake_mt5.send_retcodes = [retcode] * 10
        fake_mt5.advance_bar("EURUSD")
        assert bot.run_once() is None
        fake_mt5.advance_bar("EURUSD")
        assert bot.run_once() is None
        assert fake_mt5.positions == []
        assert f"retcode={retcode}" in caplog.text

    @pytest.mark.parametrize("retcode", [10019, 10018])
    def test_failed_check_is_never_sent(self, make_bot, fake_mt5: FakeMT5, retcode: int) -> None:
        bot = started(make_bot())
        fake_mt5.check_retcode = retcode
        fake_mt5.advance_bar("EURUSD")
        assert bot.run_once() is None
        assert fake_mt5.checks and fake_mt5.sends == []


# ------------------------------------------------------------------ Mt5Broker


class TestMt5Broker:
    def broker(self, fake: FakeMT5, **kwargs: Any) -> Mt5Broker:
        b = Mt5Broker(fake, MAGIC, 10, env={}, sleep=lambda s: None, **kwargs)
        b.arm_sending("test")
        return b

    def test_snapshots(self, fake_mt5: FakeMT5) -> None:
        b = self.broker(fake_mt5)
        acc = b.account_info()
        assert (acc.login, acc.currency, acc.trade_mode_name, acc.balance) == (87654321, "USD", "DEMO", 10_000.0)
        spec = b.symbol_info("EURUSD")
        assert (spec.volume_min, spec.volume_step, spec.trade_tick_value, spec.trade_allowed) == (0.01, 0.01, 1.0, True)
        assert spec.filling == br.ORDER_FILLING_IOC

    @pytest.mark.parametrize("flags, expected", [(1, br.ORDER_FILLING_FOK), (2, br.ORDER_FILLING_IOC),
                                                 (3, br.ORDER_FILLING_IOC), (0, br.ORDER_FILLING_RETURN)])
    def test_filling_follows_the_symbol(self, fake_mt5: FakeMT5, flags: int, expected: int) -> None:
        fake_mt5.symbols["EURUSD"].filling_mode = flags
        assert self.broker(fake_mt5).symbol_info("EURUSD").filling == expected

    def test_positions_are_filtered_by_magic(self, fake_mt5: FakeMT5) -> None:
        mine = fake_mt5.add_position("EURUSD", "BUY", MAGIC, sl=1.09, tp=1.12)
        fake_mt5.add_position("EURUSD", "SELL", 42)
        assert [p.ticket for p in self.broker(fake_mt5).positions(MAGIC)] == [mine.ticket]

    def test_check_precedes_every_send_and_sl_tp_travel_with_the_order(self, fake_mt5: FakeMT5) -> None:
        b = self.broker(fake_mt5)
        result = b.send_order(OrderRequest("open", "EURUSD", "BUY", 0.01, 1.1001, 1.0971, 1.1046, 10, MAGIC))
        assert result.ok and result.retcode == 10009
        assert len(fake_mt5.checks) == 1 and fake_mt5.checks[0] == fake_mt5.sends[0]
        assert fake_mt5.sends[0]["sl"] == 1.0971 and fake_mt5.sends[0]["tp"] == 1.1046

    def test_insufficient_margin_is_not_sent(self, fake_mt5: FakeMT5) -> None:
        fake_mt5.order_check = lambda request: SimpleNamespace(  # type: ignore[method-assign]
            retcode=0, comment="Done", margin=50.0, margin_free=-12.0, margin_level=80.0)
        result = self.broker(fake_mt5).send_order(OrderRequest("open", "EURUSD", "BUY", 1.0, 1.1, 1.09, 1.12))
        assert not result.ok and not result.sent and result.retcode == 10019
        assert fake_mt5.sends == []
        assert not OrderCheckResult(0, margin_free=-1.0).ok and OrderCheckResult(0, margin_free=0.0).ok

    def test_close_position_refuses_foreign_positions(self, fake_mt5: FakeMT5) -> None:
        foreign = fake_mt5.add_position("EURUSD", "BUY", 42)
        mine = fake_mt5.add_position("EURUSD", "BUY", MAGIC, volume=0.02)
        b = self.broker(fake_mt5)
        refused = b.close_position(foreign.ticket)
        assert not refused.ok and not refused.sent and fake_mt5.sends == []
        closed = b.close_position(mine.ticket)
        assert closed.ok and fake_mt5.sends[0]["position"] == mine.ticket
        assert fake_mt5.sends[0]["type"] == fake_mt5.ORDER_TYPE_SELL and fake_mt5.positions == [foreign]

    def test_connect_retries_are_bounded_with_backoff(self, fake_mt5: FakeMT5) -> None:
        fake_mt5.init_ok = False
        slept: list[float] = []
        b = Mt5Broker(fake_mt5, MAGIC, 10, env={}, sleep=slept.append, connect_attempts=3, connect_backoff=2.0)
        with pytest.raises(BrokerError, match="3 attempt"):
            b.connect()
        assert len(fake_mt5.init_calls) == 3 and slept == [2.0, 4.0]

    def test_connect_reads_credentials_from_the_environment_only(self, fake_mt5: FakeMT5) -> None:
        env = {"MT5_LOGIN": "87654321", "MT5_PASSWORD": "pw-123456", "MT5_SERVER": "Broker-Demo",
               "MT5_PATH": r"C:\MT5\terminal64.exe"}
        Mt5Broker(fake_mt5, MAGIC, 10, env=env, path=r"C:\other\terminal64.exe", sleep=lambda s: None).connect()
        call = fake_mt5.init_calls[-1]
        assert (call["login"], call["password"], call["server"]) == (87654321, "pw-123456", "Broker-Demo")
        assert call["path"] == r"C:\MT5\terminal64.exe"   # the environment wins over the config


# ---------------------------------------------------------------- credentials


class TestCredentialsNeverLogged:
    def test_no_password_or_full_login_in_any_output(self, make_bot, fake_mt5: FakeMT5,
                                                     caplog: pytest.LogCaptureFixture) -> None:
        secret = "Zq9-very-secret-PW"
        env = {"MT5_LOGIN": "87654321", "MT5_PASSWORD": secret, "MT5_SERVER": "Broker-Demo"}
        caplog.set_level(logging.DEBUG, logger="mt5_bot")
        bot = started(make_bot(env=env))
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        fake_mt5.send_retcodes = [10019]
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        bot.close()
        outputs = [caplog.text]
        outputs += [p.read_text(encoding="utf-8") for p in bot.state_dir.glob("*") if p.suffix in (".jsonl", ".csv")]
        assert len(outputs) >= 3
        for text in outputs:
            assert secret not in text
            assert "87654321" not in text
        assert "***321" in caplog.text

    def test_bad_login_value_is_not_echoed(self, make_bot) -> None:
        with pytest.raises(botmod.StartupError) as err:
            make_bot(env={"MT5_LOGIN": "abc-SECRETISH", "MT5_PASSWORD": "x" * 8, "MT5_SERVER": "s"}).startup()
        assert "SECRETISH" not in str(err.value) and err.value.__cause__ is None


# ------------------------------------------------------------ review follow-ups


class TestReviewFollowUps:
    def test_failed_check_never_blocks_a_close(self, fake_mt5: FakeMT5) -> None:
        mine = fake_mt5.add_position("EURUSD", "BUY", MAGIC, volume=0.02)
        fake_mt5.order_check = lambda request: SimpleNamespace(  # type: ignore[method-assign]
            retcode=0, comment="Done", margin=0.0, margin_free=-50.0, margin_level=40.0)
        b = Mt5Broker(fake_mt5, MAGIC, 10, env={}, sleep=lambda s: None)
        b.arm_sending("test")
        assert b.close_position(mine.ticket).ok          # margin squeeze: the close still goes out
        refused = b.send_order(OrderRequest("open", "EURUSD", "BUY", 0.01, 1.1, 1.09, 1.12))
        assert not refused.ok and not refused.sent      # an opening order is still refused
        assert len(fake_mt5.sends) == 1

    def test_sent_flag_is_explicit(self, fake_mt5: FakeMT5) -> None:
        disarmed = Mt5Broker(fake_mt5, MAGIC, 10, env={}, sleep=lambda s: None)
        assert disarmed.send_order(OrderRequest("open", "EURUSD", "BUY", 0.01, 1.1, 1.09, 1.12)).sent is False

    def test_account_number_is_masked_as_a_whole_number_only(self) -> None:
        from mt5bot.advisor.redact import Redactor
        r = Redactor(env={})
        r.add_account_number(87654321)
        r.add_account_number("1234")                     # too short: would collide with prices
        out = r.redact("login 87654321, ticket 1876543210, price 1.1234, dir Broker_87654321")
        assert out == "login ***321, ticket 1876543210, price 1.1234, dir Broker_***321"

    def test_account_switch_disarms_sending(self, make_bot, fake_mt5: FakeMT5) -> None:
        bot = started(make_bot(mode="demo"))
        assert bot.broker.sending_armed
        fake_mt5.account.login = 11111111
        assert bot.run_once() == botmod.EXIT_SAFETY_STOP
        assert not bot.broker.sending_armed

    def test_trading_day_never_moves_back_one_day(self, tmp_path: Path) -> None:
        guard = EquityGuard(tmp_path)
        guard.update("2026-01-06", 100.0, 3.0, 20.0)     # stored under the old server day
        guard.record_entry()
        assert guard.update("2026-01-06", 96.9, 3.0, 20.0) == ["daily_limit"]
        assert guard.update("2026-01-05", 96.9, 3.0, 20.0) == []   # UTC+1 is still the day before
        assert guard.state.daily_halted and guard.state.trades_today == 1
        assert guard.update("2026-01-07", 96.9, 3.0, 20.0) == ["new_day"]
        assert guard.update("2025-12-01", 96.9, 3.0, 20.0) == ["new_day"]   # a big jump is a real reset

    def test_balance_floor_only_compares_a_usd_account(self, make_bot, fake_mt5: FakeMT5) -> None:
        fake_mt5.account.balance = fake_mt5.account.equity = 20.0
        bot = started(make_bot(min_balance_usd=30.0))
        assert "min_balance_usd" in (bot._entry_block_reason() or "")
        fake_mt5.account.currency = "EUR"
        fake_mt5.advance_bar("EURUSD")
        bot.run_once()
        assert "min_balance_usd" not in (bot._entry_block_reason() or "")


class TestReasonCodes:
    @pytest.mark.parametrize("reason, code", [
        (f"{SKIP_MIN_LOT}: minimum volume 0.01 would risk 3.17 > allowed 0.30 (stop 300 points)",
         "MIN_LOT_EXCEEDS_RISK"),
        ("3 entries today (max_trades_per_day 3); next trading day", "MAX_TRADES_DAY"),
        ("balance 20.00 is below min_balance_usd 30.00", "BALANCE_FLOOR"),
        ("trading halted: daily loss limit: new entries blocked until the next trading day (open positions keep "
         "SL/TP)", "HALTED_DAILY"),
    ])
    def test_new_reasons_keep_their_own_code(self, reason: str, code: str) -> None:
        from mt5bot import funnel
        assert funnel.risk_reason_code(reason) == code

    def test_flow_doctor_cannot_switch_on_the_minimum_lot_exception(self) -> None:
        from mt5bot import funnel
        assert funnel.REASONS["MIN_LOT_EXCEEDS_RISK"][2] is None
