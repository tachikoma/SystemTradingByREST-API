"""유니버스 원천 검증·API 비재시도 오류 분류·폴백 관측성 회귀 테스트.

12/29 03:02 KST `Universe 생성 실패: '거래량'` 및 `return_code=7` 반복 오류의
오프라인 재현과 수정 검증을 수행한다. 외부 네트워크 호출은 하지 않는다.
"""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from util.time_helper import get_korea_time
import api.Kiwoom as kiwoom_module
import util.make_up_universe as mu
from api.Kiwoom import Kiwoom


def _valid_source_df(n: int = 12) -> pd.DataFrame:
    codes = [f"{1000 + i * 10:06d}" for i in range(n)]  # 보통주(끝자리 0)
    return pd.DataFrame({
        "종목코드": codes,
        "종목명": [f"종목{i}" for i in range(n)],
        "시장구분": ["코스피"] * n,
        "현재가": [50000 + i * 100 for i in range(n)],
        "거래량": [500000 + i * 1000 for i in range(n)],
        "거래대금": [20000 + i * 100 for i in range(n)],
        "시가총액": [100000 + i * 1000 for i in range(n)],
        "등락률": [-1.0 - i * 0.1 for i in range(n)],
        "외국인비율": [10.0 + i * 0.1 for i in range(n)],
        "상장주식수": [1000000 + i for i in range(n)],
    })


def _empty_crawl_df() -> pd.DataFrame:
    """12/29 네이버 크롤링 실패 산출물: 0행 + 시장구분 컬럼만 존재."""
    return pd.DataFrame({"시장구분": pd.Series(dtype="object")})


# --- A. 유니버스 재구성 실패 ('거래량') ---

def test_validate_universe_source_normal_empty_and_missing_columns():
    assert len(mu._validate_universe_source(_valid_source_df(), "정상")) == 12

    with pytest.raises(ValueError, match="비어 있습니다"):
        mu._validate_universe_source(_empty_crawl_df(), "네이버 크롤링")

    partial = _valid_source_df().drop(columns=["거래량"])
    with pytest.raises(ValueError, match="필수 컬럼 누락: 거래량"):
        mu._validate_universe_source(partial, "부분 실패")


def test_filter_and_create_universe_handles_empty_and_missing_column(monkeypatch):
    """KeyError('거래량') 대신 명확한 실패로 기존 유니버스 보존을 유도한다."""
    monkeypatch.setattr(mu, "_load_fdr_etf_symbols", lambda: set())
    monkeypatch.setenv("UNIVERSE_ETF_MODE", "all")

    with pytest.raises(Exception, match="비어 있습니다"):
        mu._filter_and_create_universe(_empty_crawl_df(), universe_output_file=None)

    with pytest.raises(Exception, match="필수 컬럼 누락: 거래량"):
        mu._filter_and_create_universe(
            _valid_source_df().drop(columns=["거래량"]), universe_output_file=None
        )

    # 정상 원천은 그대로 유니버스를 생성한다 (0 대체 없음)
    result = mu._filter_and_create_universe(_valid_source_df(), universe_output_file=None)
    assert len(result) == 12


def test_get_universe_offline_reproduces_1229_and_falls_back_to_cache(monkeypatch, tmp_path):
    """빈 크롤링 결과 발생 시 캐시로 폴백하며 '거래량' KeyError가 발생하지 않는다."""
    monkeypatch.setattr(mu, "DB_DIR", str(tmp_path))
    monkeypatch.setattr(mu, "_load_fdr_etf_symbols", lambda: set())
    monkeypatch.setattr(mu, "execute_crawler", lambda *a, **k: _empty_crawl_df())
    monkeypatch.setenv("SAVE_CANONICAL", "0")
    monkeypatch.setenv("UNIVERSE_ETF_MODE", "all")

    valid_cache = _valid_source_df()
    valid_cache.to_parquet(tmp_path / "all_stocks_kiwoom.parquet")
    monkeypatch.setattr(mu, "check_transaction_closed", lambda: False)

    result = mu.get_universe(kiwoom_client=None, universe_output_file=None)
    assert len(result) == 12
    assert not (tmp_path / "universe.parquet").exists()


def test_get_universe_empty_crawl_without_cache_raises_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(mu, "DB_DIR", str(tmp_path))
    monkeypatch.setattr(mu, "execute_crawler", lambda *a, **k: _empty_crawl_df())
    monkeypatch.setenv("SAVE_CANONICAL", "0")

    with pytest.raises(Exception, match="크롤링 실패이고 사용 가능한 캐시도 없습니다"):
        mu.get_universe(kiwoom_client=None, universe_output_file=None)


def test_try_load_cache_skips_missing_column_and_uses_next(monkeypatch, tmp_path):
    """필수 컬럼이 누락된 캐시를 0/NaN으로 보완하지 않고 다음 캐시를 사용한다."""
    _valid_source_df().drop(columns=["거래량"]).to_parquet(tmp_path / "all_stocks_kiwoom.parquet")
    _valid_source_df().to_parquet(tmp_path / "all_stocks_naver.parquet")
    monkeypatch.setattr(mu, "DB_DIR", str(tmp_path))
    monkeypatch.setenv("SAVE_CANONICAL", "0")

    loaded = mu._try_load_cache()
    assert loaded is not None
    assert "거래량" in loaded.columns
    assert len(loaded) == 12


def test_execute_crawler_does_not_save_empty_result(monkeypatch, tmp_path):
    """빈/희소 크롤 결과로 기존 네이버 캐시를 덮어쓰지 않는다."""
    monkeypatch.setattr(mu, "DB_DIR", str(tmp_path))
    existing = tmp_path / "all_stocks_naver.parquet"
    _valid_source_df().to_parquet(existing)
    before_mtime = existing.stat().st_mtime

    class _DummyResponse:
        text = "<html></html>"

    monkeypatch.setattr(mu.requests, "get", lambda *a, **k: _DummyResponse())
    monkeypatch.setattr(mu, "crawler", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(mu, "CODES", [0, 10])

    result = mu.execute_crawler("all_stocks_naver.parquet")
    assert len(result) == 0
    assert existing.stat().st_mtime == before_mtime


# --- B. return_code=7 분류 및 단기 억제 ---

def _client_without_init(monkeypatch):
    client = Kiwoom.__new__(Kiwoom)
    client.mock = False
    client.order = {}
    calls = []

    def _fake_request(path, api_id, params, method="POST", extra_headers=None):
        calls.append((api_id, params.get("stk_cd")))
        return ({}, {})

    monkeypatch.setattr(client, "_request", _fake_request)
    return client, calls


def _service_err_1631():
    return {"return_msg": "서비스를 처리하는 중에 오류가 발생했습니다[1631]", "return_code": 7}


def test_get_stock_info_code7_single_warning_and_short_suppression(monkeypatch, caplog):
    client, calls = _client_without_init(monkeypatch)
    responses = [_service_err_1631()]
    monkeypatch.setattr(client, "_request", lambda *a, **k: (calls.append(1), (responses[0], {}))[1])

    with caplog.at_level(logging.WARNING, logger="kiwoom"):
        assert client.get_stock_info("035900") is None
        assert client.get_stock_info("035900") is None

    assert calls == [1]  # 두 번째 호출은 HTTP 없이 억제
    assert _service_err_1631()["return_code"] == 7
    assert "ERROR" not in [r.levelname for r in caplog.records]
    assert any("일시 억제" in r.message for r in caplog.records)
    assert client._soft_error_suppressed("ka10001", "035900") is True

    # TTL 만료 후에는 재조회 허용(영구 제외 아님)
    future = get_korea_time() + timedelta(seconds=kiwoom_module.SOFT_ERROR_TTL_SEC + 1)
    monkeypatch.setattr(kiwoom_module, "get_korea_time", lambda: future)
    assert client._soft_error_suppressed("ka10001", "035900") is False


def test_get_stock_info_empty_data_is_non_retryable(monkeypatch):
    client, calls = _client_without_init(monkeypatch)
    blank = {"stk_cd": "", "trde_qty": "", "cur_prc": ""}
    monkeypatch.setattr(client, "_request", lambda *a, **k: (calls.append(1), (blank, {}))[1])

    assert client.get_stock_info("120110") is None
    assert client.get_stock_info("120110") is None
    assert len(calls) == 1
    assert client._soft_error_suppressed("ka10001", "120110") is True


def test_get_master_code_name_code7_suppressed_without_error_log(monkeypatch, caplog):
    client, calls = _client_without_init(monkeypatch)
    monkeypatch.setattr(client, "_request", lambda *a, **k: (calls.append(1), (_service_err_1631(), {}))[1])

    with caplog.at_level(logging.WARNING, logger="kiwoom"):
        assert client.get_master_code_name("058470") is None
        assert client.get_master_code_name("058470") is None

    assert len(calls) == 1
    assert "ERROR" not in [r.levelname for r in caplog.records]
    assert client._soft_error_suppressed("ka10100", "058470") is True


def test_rate_limit_and_transient_errors_remain_retryable(monkeypatch):
    client, calls = _client_without_init(monkeypatch)
    limit = {"return_code": 5, "return_msg": kiwoom_module.RATE_LIMIT_MSG}
    monkeypatch.setattr(client, "_request", lambda *a, **k: (calls.append(1), (limit, {}))[1])
    monkeypatch.setattr(kiwoom_module.time, "sleep", lambda *a: None)

    assert client.get_stock_info("005930", max_retries=3) is None
    assert len(calls) == 3
    assert client._soft_error_suppressed("ka10001", "005930") is False

    # 네트워크/예상치 못한 응답은 단기 억제 캐시에 들어가지 않는다
    calls.clear()
    monkeypatch.setattr(client, "_request", lambda *a, **k: (calls.append(1), (None, {}))[1])
    assert client.get_stock_info("005930", max_retries=2) is None
    assert len(calls) == 1  # 예상치 못한 응답은 즉시 중단(기존 동작 유지)
    assert client._soft_error_suppressed("ka10001", "005930") is False


def test_error_classifier_distinguishes_rate_limit_and_service_error():
    assert kiwoom_module._is_rate_limit_response(
        {"return_code": 5, "return_msg": kiwoom_module.RATE_LIMIT_MSG}
    ) is True
    assert kiwoom_module._is_service_error_response(_service_err_1631()) is True
    assert kiwoom_module._is_service_error_response(
        {"return_msg": "서비스를 처리하는 중에 오류가 발생했습니다[1632]", "return_code": 7}
    ) is True
    assert kiwoom_module._is_service_error_response({"return_code": 5, "return_msg": "rate"}) is False
    assert kiwoom_module._is_service_error_response({"return_code": 3, "return_msg": "Token이 유효하지 않습니다"}) is False


# --- C. 최신성·폴백 관측성 ---

def _fake_strategy(monkeypatch):
    from strategy.RSIStrategy import RSIStrategy

    s = RSIStrategy.__new__(RSIStrategy)
    s.strategy_name = "RSIStrategy"
    s.kiwoom = type("K", (), {
        "mock": False, "balance": {}, "order": {},
        "send_order": lambda *a, **k: (_ for _ in ()).throw(AssertionError("send_order must not be called")),
    })()
    s.universe = {}
    s.universe_map = {}
    s.mock_trade_blacklist = set()
    s.last_universe_update = datetime(2026, 11, 8, 12, 45, tzinfo=ZoneInfo("Asia/Seoul"))
    s.last_universe_attempt = None
    s.last_universe_error = None
    s.universe_fallback_active = False
    s.REALTIME_MAX_CODES = 100
    s.POLLING_MAX_CODES = 150
    s.sent_messages = []
    s._queue_or_send = lambda msg, **kw: s.sent_messages.append(msg)
    monkeypatch.setattr("strategy.RSIStrategy.get_korea_time", lambda: datetime(2026, 12, 29, 3, 2, tzinfo=ZoneInfo("Asia/Seoul")))
    return s


def test_universe_fallback_is_not_reported_as_success(monkeypatch, tmp_path, caplog):
    s = _fake_strategy(monkeypatch)
    monkeypatch.setattr("strategy.RSIStrategy.check_table_exist", lambda *a: True)
    monkeypatch.setattr("strategy.RSIStrategy.get_universe", lambda **kw: (_ for _ in ()).throw(ValueError("네이버 크롤링 필수 컬럼 누락: 거래량")))
    monkeypatch.setattr("strategy.RSIStrategy.execute_sql", lambda *a: [(0, "005930", "삼성전자", "20261108")])
    monkeypatch.setattr(mu, "DB_DIR", str(tmp_path))
    (tmp_path / "all_stocks_kiwoom.parquet").write_bytes(b"dummy")

    with caplog.at_level(logging.INFO, logger="strategy.RSIStrategy"):
        s.check_and_get_universe(force_update=True)

    assert s.universe_fallback_active is True
    assert "거래량" in (s.last_universe_error or "")
    assert s.last_universe_update == datetime(2026, 11, 8, 12, 45, tzinfo=ZoneInfo("Asia/Seoul"))
    assert any("Universe 상태(" in r.message and "캐시 폴백=True" in r.message for r in caplog.records)
    assert any("기존 캐시 폴백 유지" in m for m in s.sent_messages)
    assert not any(m.startswith("✅") for m in s.sent_messages)


def test_update_universe_with_holdings_skips_liquidation_on_fallback(monkeypatch):
    s = _fake_strategy(monkeypatch)
    s.universe = {"005930": {"code_name": "삼성전자"}}
    s.kiwoom.balance = {"000660": {"보유수량": 1, "매매가능수량": 1, "매입가": 100000}}

    def _fail_rebuild(force_update=False):
        s.universe_fallback_active = True
        s.last_universe_error = "네이버 크롤링 결과가 비어 있습니다"

    monkeypatch.setattr(s, "check_and_get_universe", _fail_rebuild)
    calls = []
    monkeypatch.setattr(s.kiwoom, "send_order", lambda *a, **k: calls.append(a))

    s.update_universe_with_holdings()
    assert calls == []
