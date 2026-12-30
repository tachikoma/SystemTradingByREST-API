"""섀도우 모드 테스트: SHADOW_MODE=1이면 send_order가 절대 호출되지 않아야 한다.

프로젝트 의존성(numpy/pandas)을 그대로 사용하며 sys.modules 스텁을 주입하지 않는다.
다른 테스트 모듈의 import 환경에 영향을 주지 않아야 한다.
"""

import os
import sys
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from strategy.RSIStrategy import RSIStrategy  # noqa: E402
from util import trade_logger  # noqa: E402


class _FakeILoc:
    def __init__(self, rows):
        self._rows = rows

    def __getitem__(self, key):
        if isinstance(key, slice):
            return _FakeFrame(self._rows[key])
        return self._rows[key]


class _FakeCol:
    def __init__(self, values):
        self._values = values

    @property
    def iloc(self):
        return _FakeILoc(self._values)

    @property
    def values(self):
        return list(self._values)


class _FakeFrame:
    """calculate_rsi 반환 DataFrame 대역. close/RSI 컬럼과 iloc/len만 지원."""

    def __init__(self, rows):
        self._rows = rows

    def __len__(self):
        return len(self._rows)

    def __getitem__(self, col):
        if isinstance(col, str):
            return _FakeCol([r[col] for r in self._rows])
        raise KeyError(col)

    @property
    def iloc(self):
        return _FakeILoc(self._rows)


class FakeKiwoom:
    mock = False
    balance = {}
    order = {}
    universe_realtime_transaction_info = {}

    def send_order(self, *args, **kwargs):
        raise AssertionError("send_order must not be called in shadow mode")


def make_shadow_strategy(**overrides):
    """__init__의 무거운 초기화 없이 섀도우 분기에 필요한 속성만 갖춘 인스턴스 생성."""
    s = RSIStrategy.__new__(RSIStrategy)
    s.kiwoom = FakeKiwoom()
    s.shadow_mode = True
    s.shadow_budget_basis = 10_000_000
    s.pause_new_buys = False
    s.universe_map = {}
    s.universe = {}
    s._last_sell_reason = ""
    s.allow_kiwoom_calls = False
    s.BUY_FEE_RATE = 1 + (0.015 / 100)
    s.SELL_FEE_RATE = 1 + ((0.015 + 0.20) / 100)
    s.RSI_BUY_THRESHOLD = 3
    s.PRICE_DROP_THRESHOLD = -5.0
    s.CASH_RESERVE_RATIO = 0.2
    s.MAX_HOLDINGS = 10
    s.MAX_POSITION_RATIO = 0.20
    s.USE_MA20_FILTER = False
    s.RSI_PERIOD = 2
    s.MA_SHORT = 20
    s.MA_LONG = 60
    s.MA_TREND = 200
    s.MORNING_FALLBACK_GAP_UP_THRESHOLD = 3.0
    s.buy_window_done_today = False
    s.deposit = 10_000_000
    s.mock_trade_blacklist = set()
    s._buy_pause_log_date = None
    s._shadow_signal_date = None
    s._shadow_signal_keys = set()
    s.sent_messages = []
    s._queue_or_send = lambda msg: s.sent_messages.append(msg)  # noqa: E731
    s.resolve_stock_name = lambda code: "테스트종목"  # noqa: E731
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def test_shadow_sell_does_not_call_send_order(monkeypatch):
    s = make_shadow_strategy()
    s.kiwoom.balance = {"005930": {"보유수량": 10, "매매가능수량": 10, "매입가": 70000}}
    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매도호가": 71000, "현재가": 71000}
    }

    def _fail_send_order(*args, **kwargs):
        raise AssertionError("send_order must not be called in shadow mode")

    monkeypatch.setattr(s.kiwoom, "send_order", _fail_send_order)
    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))

    s.order_sell("005930", sell_reason="TEST")

    assert logged and logged[0]["order_no"] == "SHADOW"
    assert logged[0]["action"] == "SELL"
    assert any("SHADOW" in m for m in s.sent_messages)


def test_shadow_buy_does_not_call_send_order(monkeypatch):
    import util.time_helper as time_helper

    s = make_shadow_strategy()
    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매수호가": 70000, "현재가": 70000}
    }
    s.universe = {
        "005930": {
            "code_name": "테스트종목",
            "close_count": 250,
            "ma_latest": {"ma20": 100.0, "ma60": 100.0, "ma200": 80.0},
        }
    }

    # RSI(2)=2, 2거래일간 -6% 급락, 종가 > MA200 → 매수 신호 조건 충족
    df = _FakeFrame(
        [
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 94.0, "RSI(2)": 2.0},
        ]
    )
    monkeypatch.setattr(s, "calculate_rsi", lambda code: (df, 94.0))
    monkeypatch.setattr(time_helper, "is_buy_window_open", lambda: True)
    monkeypatch.setattr(time_helper, "is_morning_buy_fallback_window", lambda: False)

    def _fail_send_order(*args, **kwargs):
        raise AssertionError("send_order must not be called in shadow mode")

    monkeypatch.setattr(s.kiwoom, "send_order", _fail_send_order)
    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))

    result = s.check_buy_signal_and_order("005930")

    assert result is True
    assert logged and logged[0]["order_no"] == "SHADOW"
    assert logged[0]["action"] == "BUY"
    # 섀도우 매수는 예수금을 차감하지 않는다
    assert s.deposit == 10_000_000
    assert any("SHADOW" in m for m in s.sent_messages)


def test_shadow_flag_env_parsing(monkeypatch):
    monkeypatch.setenv("SHADOW_MODE", "1")
    monkeypatch.delenv("DRY_RUN", raising=False)
    flag = os.getenv("SHADOW_MODE", os.getenv("DRY_RUN", "0"))
    assert str(flag).lower() in ("1", "true", "yes")

    monkeypatch.setenv("SHADOW_MODE", "0")
    monkeypatch.setenv("DRY_RUN", "yes")
    flag = os.getenv("SHADOW_MODE", os.getenv("DRY_RUN", "0"))
    # SHADOW_MODE가 우선하므로 0 → 비활성
    assert str(flag).lower() not in ("1", "true", "yes")


def _make_sell_ready_strategy(monkeypatch):
    s = make_shadow_strategy()
    s.kiwoom.balance = {"005930": {"보유수량": 10, "매매가능수량": 10, "매입가": 70000}}
    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매도호가": 71000, "현재가": 71000}
    }
    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))
    return s, logged


def test_shadow_sell_records_only_once_per_day(monkeypatch):
    s, logged = _make_sell_ready_strategy(monkeypatch)

    s.order_sell("005930", sell_reason="TEST")
    s.order_sell("005930", sell_reason="TEST")
    s.order_sell("005930", sell_reason="TEST")

    assert len(logged) == 1
    assert len(s.sent_messages) == 1


def test_shadow_buy_records_only_once_per_day(monkeypatch):
    import util.time_helper as time_helper

    s = make_shadow_strategy()
    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매수호가": 70000, "현재가": 70000}
    }
    s.universe = {
        "005930": {
            "code_name": "테스트종목",
            "close_count": 250,
            "ma_latest": {"ma20": 100.0, "ma60": 100.0, "ma200": 80.0},
        }
    }
    df = _FakeFrame(
        [
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 94.0, "RSI(2)": 2.0},
        ]
    )
    monkeypatch.setattr(s, "calculate_rsi", lambda code: (df, 94.0))
    monkeypatch.setattr(time_helper, "is_buy_window_open", lambda: True)
    monkeypatch.setattr(time_helper, "is_morning_buy_fallback_window", lambda: False)
    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))

    assert s.check_buy_signal_and_order("005930") is True
    assert s.check_buy_signal_and_order("005930") is True
    assert s.check_buy_signal_and_order("005930") is True

    assert len(logged) == 1
    assert len(s.sent_messages) == 1


def test_shadow_dedupe_resets_on_new_day(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import strategy.RSIStrategy as rsi_module

    s = make_shadow_strategy()
    assert s._shadow_should_record("005930", "BUY") is True
    assert s._shadow_should_record("005930", "BUY") is False

    # 날짜가 바뀌면 같은 종목/액션이라도 다시 기록 대상이 된다
    monkeypatch.setattr(
        rsi_module,
        "get_korea_time",
        lambda: datetime(2030, 1, 1, 10, 0, tzinfo=ZoneInfo("Asia/Seoul")),
    )
    assert s._shadow_should_record("005930", "BUY") is True
    assert s._shadow_should_record("005930", "BUY") is False


def test_load_shadow_keys_reads_only_today(monkeypatch, tmp_path):
    from util.time_helper import get_korea_time

    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    today = get_korea_time().strftime("%Y-%m-%d")

    trade_logger.log_trade(
        mode="real", action="BUY", code="005930", name="테스트종목",
        price=70000, quantity=1, order_no="SHADOW",
    )
    trade_logger.log_trade(
        mode="real", action="SELL", code="005930", name="테스트종목",
        price=71000, quantity=1, order_no="SHADOW",
    )
    # 실주문 이력은 섀도우 키로 취급하지 않는다
    trade_logger.log_trade(
        mode="real", action="BUY", code="000660", name="실주문종목",
        price=100000, quantity=1, order_no="12345",
    )

    assert trade_logger.load_shadow_keys(today) == {("005930", "BUY"), ("005930", "SELL")}
    assert trade_logger.load_shadow_keys("1999-01-01") == set()


def test_send_order_killswitch_blocks_without_http(monkeypatch):
    """전역 킬스위치: 어떤 경로에서 호출하든 섀도우 모드면 HTTP 요청이 없어야 한다."""
    import api.Kiwoom as kiwoom_module

    monkeypatch.setenv("SHADOW_MODE", "1")
    monkeypatch.delenv("DRY_RUN", raising=False)

    client = kiwoom_module.Kiwoom.__new__(kiwoom_module.Kiwoom)
    client.mock = False
    client.order = {}
    called = []
    monkeypatch.setattr(
        client, "_request", lambda *a, **k: (called.append(1), ({}, None))[1]
    )

    result = client.send_order("rq", "1001", 0, "005930", 1, 70000, "00")

    assert result["success"] is False
    assert result["shadow_blocked"] is True
    assert result["error_code"] == "SHADOW_MODE"
    assert called == []


def test_send_order_passes_through_when_shadow_disabled(monkeypatch):
    import api.Kiwoom as kiwoom_module

    monkeypatch.delenv("SHADOW_MODE", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)

    client = kiwoom_module.Kiwoom.__new__(kiwoom_module.Kiwoom)
    client.mock = False
    client.order = {}
    called = []
    monkeypatch.setattr(
        client,
        "_request",
        lambda *a, **k: (called.append(1), ({"ord_no": "12345"}, None))[1],
    )

    result = client.send_order("rq", "1001", 0, "005930", 1, 70000, "00")

    assert called == [1]
    assert result["success"] is True
    assert result["order_no"] == "12345"


def _setup_valid_buy_signal(s, monkeypatch, bid: int = 70_000):
    """유효한 매수 신호(RSI<3, 2일 -6%, close>MA200)를 구성한다."""
    import util.time_helper as time_helper

    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매수호가": bid, "현재가": bid}
    }
    s.universe = {
        "005930": {
            "code_name": "테스트종목",
            "close_count": 250,
            "ma_latest": {"ma20": 100.0, "ma60": 100.0, "ma200": 80.0},
        }
    }
    df = _FakeFrame(
        [
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 100.0, "RSI(2)": 50.0},
            {"close": 94.0, "RSI(2)": 2.0},
        ]
    )
    monkeypatch.setattr(s, "calculate_rsi", lambda code: (df, 94.0))
    monkeypatch.setattr(time_helper, "is_buy_window_open", lambda: True)
    monkeypatch.setattr(time_helper, "is_morning_buy_fallback_window", lambda: False)


def test_shadow_buy_with_zero_real_deposit_records_signal(monkeypatch):
    """실계좌 예수금 0원에서도 가상 기준 자본으로 수량 산정 후 SHADOW 신호를 기록한다."""
    s = make_shadow_strategy(deposit=0, shadow_budget_basis=10_000_000)
    _setup_valid_buy_signal(s, monkeypatch, bid=70_000)

    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))

    assert s.check_buy_signal_and_order("005930") is True
    assert len(logged) == 1
    # budget = 10M * 0.8 / 10 = 800k, cap = 10M * 0.20 = 2M → min=800k → 11주
    assert logged[0]["order_no"] == "SHADOW"
    assert logged[0]["action"] == "BUY"
    assert logged[0]["quantity"] == 11
    assert logged[0]["price"] == 70_000
    # 실계좌 예수금은 불변
    assert s.deposit == 0
    assert any("SHADOW 매수 신호 (주문 미전송)" in m for m in s.sent_messages)


def test_resolve_shadow_capital_precedence_and_fail_safe(monkeypatch):
    from strategy.RSIStrategy import _resolve_shadow_capital

    monkeypatch.setenv("INITIAL_CAPITAL", "10000000")
    monkeypatch.delenv("SHADOW_INITIAL_CAPITAL", raising=False)
    assert _resolve_shadow_capital() == 10_000_000

    monkeypatch.setenv("SHADOW_INITIAL_CAPITAL", "5000000")
    assert _resolve_shadow_capital() == 5_000_000

    for bad in ("", "abc", "0", "-100", "nan", "inf"):
        monkeypatch.setenv("SHADOW_INITIAL_CAPITAL", bad)
        monkeypatch.setenv("INITIAL_CAPITAL", bad)
        with pytest.raises(ValueError):
            _resolve_shadow_capital()

    monkeypatch.delenv("SHADOW_INITIAL_CAPITAL", raising=False)
    monkeypatch.delenv("INITIAL_CAPITAL", raising=False)
    with pytest.raises(ValueError):
        _resolve_shadow_capital()


def test_shadow_runtime_protection_cannot_be_disabled(monkeypatch):
    import api.Kiwoom as kiwoom_module
    from util.env_reloader import _is_sensitive_key

    assert _is_sensitive_key("SHADOW_MODE") is True
    assert _is_sensitive_key("DRY_RUN") is True

    s = make_shadow_strategy()
    s.apply_env_updates({"SHADOW_MODE": ("1", "0")})
    s.apply_sensitive_updates({"SHADOW_MODE": ("1", "0")})
    assert s.shadow_mode is True

    # 프로세스 단위 킬스위치: os.environ이 바뀌어도 send_order는 차단된다
    monkeypatch.setattr(kiwoom_module, "_SHADOW_PROCESS_LOCK", False)
    kiwoom_module.enable_shadow_process_lock()
    monkeypatch.setenv("SHADOW_MODE", "0")
    monkeypatch.delenv("DRY_RUN", raising=False)
    assert kiwoom_module._shadow_mode_enabled() is True

    client = kiwoom_module.Kiwoom.__new__(kiwoom_module.Kiwoom)
    client.mock = False
    client.order = {}
    called = []
    monkeypatch.setattr(client, "_request", lambda *a, **k: (called.append(1), ({}, None))[1])
    result = client.send_order("rq", "1001", 0, "005930", 1, 70_000, "00")
    assert result["shadow_blocked"] is True
    assert called == []


def test_non_shadow_buy_path_unchanged(monkeypatch):
    """비Shadow 경로는 기존과 동일하게 실주문을 전송하고 예수금을 차감한다."""
    s = make_shadow_strategy(
        shadow_mode=False,
        shadow_budget_basis=None, deposit=10_000_000,
    )
    _setup_valid_buy_signal(s, monkeypatch, bid=70_000)

    calls = []
    monkeypatch.setattr(
        s.kiwoom, "send_order",
        lambda *args: (calls.append(args), {"success": True, "order_no": "ORD123"})[1],
    )
    logged = []
    monkeypatch.setattr(trade_logger, "log_trade", lambda **kw: logged.append(kw))

    s.check_buy_signal_and_order("005930")
    assert len(calls) == 1
    assert calls[0][0] == "send_buy_order"
    assert calls[0][4] == 11
    assert calls[0][5] == 70_000
    assert logged[0]["order_no"] == "ORD123"
    import math

    assert s.deposit == 10_000_000 - math.floor(70_000 * 11 * s.BUY_FEE_RATE)


def test_log_trade_returns_success_flag(monkeypatch, tmp_path):
    """CSV 기록 성공/실패를 호출자가 bool로 확인할 수 있다."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    ok = trade_logger.log_trade(
        mode="real", action="BUY", code="005930", name="테스트종목",
        price=70000, quantity=1, order_no="SHADOW",
    )
    assert ok is True
    assert (tmp_path / "trade_history.csv").exists()

    def _broken_path():
        raise OSError("disk full")

    monkeypatch.setattr(trade_logger, "_get_csv_path", _broken_path)
    assert trade_logger.log_trade(
        mode="real", action="BUY", code="000660", name="실패종목",
        price=100000, quantity=1, order_no="SHADOW",
    ) is False


def test_shadow_buy_retries_after_csv_failure_then_dedupes(monkeypatch, tmp_path):
    """CSV 실패 시 키를 확정하지 않고, 성공 후에만 1회 기록/중복 억제한다."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    s = make_shadow_strategy(deposit=0, shadow_budget_basis=10_000_000)
    _setup_valid_buy_signal(s, monkeypatch, bid=70_000)

    real_log_trade = trade_logger.log_trade
    calls = {"n": 0}

    def _flaky_log_trade(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return real_log_trade(**kw)

    monkeypatch.setattr(trade_logger, "log_trade", _flaky_log_trade)

    assert s.check_buy_signal_and_order("005930") is False
    assert calls["n"] == 1
    assert not (tmp_path / "trade_history.csv").exists()
    assert s._shadow_is_recorded("005930", "BUY") is False
    assert s.sent_messages == []

    assert s.check_buy_signal_and_order("005930") is True
    assert calls["n"] == 2
    assert s._shadow_is_recorded("005930", "BUY") is True
    assert len(s.sent_messages) == 1
    rows = (tmp_path / "trade_history.csv").read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(rows) == 2  # 헤더 + 1행

    # 성공 이후에는 중복 억제
    assert s.check_buy_signal_and_order("005930") is True
    assert calls["n"] == 2
    assert len(s.sent_messages) == 1
    assert len((tmp_path / "trade_history.csv").read_text(encoding="utf-8-sig").strip().splitlines()) == 2


def test_shadow_notification_failure_keeps_csv_record(monkeypatch, tmp_path):
    """알림 전송이 실패해도 CSV 기록과 중복 억제 키는 유지된다."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    s = make_shadow_strategy(deposit=0, shadow_budget_basis=10_000_000)
    _setup_valid_buy_signal(s, monkeypatch, bid=70_000)

    def _fail_notify(msg):
        raise RuntimeError("telegram down")

    s._queue_or_send = _fail_notify

    assert s.check_buy_signal_and_order("005930") is True
    rows = (tmp_path / "trade_history.csv").read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(rows) == 2
    assert rows[1].endswith(",SHADOW")
    assert s._shadow_is_recorded("005930", "BUY") is True


def test_shadow_sell_retries_after_csv_failure(monkeypatch, tmp_path):
    """매도 Shadow도 CSV 성공 후에만 키를 확정한다."""
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    s = make_shadow_strategy()
    s.kiwoom.balance = {"005930": {"보유수량": 10, "매매가능수량": 10, "매입가": 70000}}
    s.kiwoom.universe_realtime_transaction_info = {
        "005930": {"(최우선)매도호가": 71000, "현재가": 71000}
    }
    real_log_trade = trade_logger.log_trade
    calls = {"n": 0}

    def _flaky_log_trade(**kw):
        calls["n"] += 1
        return False if calls["n"] == 1 else real_log_trade(**kw)

    monkeypatch.setattr(trade_logger, "log_trade", _flaky_log_trade)

    s.order_sell("005930", sell_reason="TEST")
    assert calls["n"] == 1
    assert not (tmp_path / "trade_history.csv").exists()
    assert s._shadow_is_recorded("005930", "SELL") is False
    assert s.sent_messages == []

    s.order_sell("005930", sell_reason="TEST")
    assert calls["n"] == 2
    assert s._shadow_is_recorded("005930", "SELL") is True
    assert len(s.sent_messages) == 1

    s.order_sell("005930", sell_reason="TEST")
    assert calls["n"] == 2
    assert len((tmp_path / "trade_history.csv").read_text(encoding="utf-8-sig").strip().splitlines()) == 2


def test_shadow_concurrent_calls_record_once(monkeypatch, tmp_path):
    """동시 호출에서도 CSV는 1행만 기록된다."""
    import threading

    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    s = make_shadow_strategy(deposit=0, shadow_budget_basis=10_000_000)
    _setup_valid_buy_signal(s, monkeypatch, bid=70_000)

    threads = [threading.Thread(target=s.check_buy_signal_and_order, args=("005930",)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = (tmp_path / "trade_history.csv").read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(rows) == 2
    assert len(s.sent_messages) == 1

