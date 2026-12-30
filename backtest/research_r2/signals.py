"""R2 후보 신호 계산 (PIT 정합, 파라미터 고정).

모든 신호는 신호일 T(포함) 이하의 가격만 사용하며,
거래월 M의 유니버스는 prev_month(M-1) 스냅샷을 사용한다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# 실전 거래비용 (backtest/backtest_engine.py 기준선과 동일)
BUY_SLIPPAGE = 0.002
SELL_SLIPPAGE = 0.002
COMMISSION_RATE = 0.00015   # TRADING_FEE_PERCENT_REAL=0.015 → 0.00015
TAX_RATE = 0.0020           # TRADING_TAX_PERCENT_REAL=0.20 → 0.0020

BUY_MULT = (1 + BUY_SLIPPAGE) * (1 + COMMISSION_RATE)
SELL_MULT = (1 - SELL_SLIPPAGE) * (1 - COMMISSION_RATE - TAX_RATE)

MOMENTUM_SKIP = 21           # 최근 21거래일 제외
MOMENTUM_LOOKBACK = 252      # 12개월
REGIME_MA = 120
TOP_N = 10


def prev_yyyymm(yyyymm: str) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[4:6])
    return f'{y - 1}12' if m == 1 else f'{y}{m - 1:02d}'


def next_yyyymm(yyyymm: str) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[4:6])
    return f'{y + 1}01' if m == 12 else f'{y}{m + 1:02d}'


def build_market_series(price_data: dict[str, pd.DataFrame]) -> tuple[pd.Series, pd.Series]:
    """전 종목 균등가중 일별 로그수익 및 누적 시장 지수 (T 이하만 사용)."""
    wide = pd.DataFrame({code: df['close'] for code, df in price_data.items()})
    wide = wide.sort_index()
    log_ret = np.log(wide / wide.shift(1))
    market_ret = log_ret.mean(axis=1).dropna()
    market_index = np.exp(market_ret.cumsum())
    return market_ret, market_index


def _residual_momentum(
    stock_log_ret: np.ndarray,
    market_log_ret: np.ndarray,
) -> float:
    """12-1 구간의 시장 회귀 잔차 누적합 (절편 포함, PIT)."""
    if len(stock_log_ret) != len(market_log_ret) or len(stock_log_ret) < 30:
        return np.nan
    mx = market_log_ret.mean()
    my = stock_log_ret.mean()
    dx = market_log_ret - mx
    dy = stock_log_ret - my
    denom = float(np.dot(dx, dx))
    if denom <= 1e-12:
        return np.nan
    beta = float(np.dot(dx, dy)) / denom
    return float(np.sum(dy - beta * dx))


def compute_monthly_signals(
    price_data: dict[str, pd.DataFrame],
    monthly_universe_map: dict[str, list[str]],
    availability_map: dict[str, tuple[str, ...]],
    months: list[str],
) -> list[dict]:
    """거래월별 후보 신호·순수익률을 계산한다.

    반환: [{month, signal_date, entry_date, exit_date, risk_on, rows: DataFrame}]
    rows 컬럼: code, csm, rmom, rcs, fwd_net, fwd_gross
    """
    market_ret, market_index = build_market_series(price_data)
    ma120 = market_index.rolling(REGIME_MA, min_periods=REGIME_MA).mean()
    all_dates = market_index.index

    results = []
    for yyyymm in months:
        snap_key = prev_yyyymm(yyyymm)
        snap = monthly_universe_map.get(snap_key)
        if not snap:
            continue
        month_dates = [d for d in all_dates if d[:6] == yyyymm]
        prev_dates = [d for d in all_dates if d[:6] == snap_key]
        next_dates = [d for d in all_dates if d[:6] == next_yyyymm(yyyymm)]
        if not month_dates or not prev_dates or not next_dates:
            continue
        signal_date = prev_dates[-1]
        entry_date = month_dates[0]
        exit_date = next_dates[0]

        risk_on = bool(
            signal_date in ma120.index
            and np.isfinite(ma120.loc[signal_date])
            and market_index.loc[signal_date] > ma120.loc[signal_date]
        )

        rows = []
        for code in snap:
            avail = availability_map.get(code)
            if avail and not (avail[0] <= yyyymm <= avail[1]):
                continue
            df = price_data.get(code)
            if df is None:
                continue
            if signal_date not in df.index or entry_date not in df.index or exit_date not in df.index:
                continue
            if float(df.loc[entry_date, 'volume']) <= 0:
                continue
            hist = df.loc[:signal_date]
            if len(hist) < MOMENTUM_LOOKBACK + 1:
                continue
            closes = hist['close'].to_numpy(dtype=float)
            if not np.all(np.isfinite(closes[-MOMENTUM_LOOKBACK - 1:])) or closes[-1] <= 0:
                continue
            csm = float(closes[-MOMENTUM_SKIP - 1] / closes[-MOMENTUM_LOOKBACK - 1] - 1.0)
            if not np.isfinite(csm):
                continue

            # 12-1 구간(최근 21거래일 제외) 잔차 모멘텀
            win_dates = hist.index[-MOMENTUM_LOOKBACK:-MOMENTUM_SKIP]
            stock_lr = np.diff(np.log(closes[-MOMENTUM_LOOKBACK - 1:-MOMENTUM_SKIP]))
            mkt_lr = market_ret.reindex(win_dates).to_numpy(dtype=float)
            rmom = _residual_momentum(stock_lr, mkt_lr)
            if not np.isfinite(rmom):
                continue

            o_entry = float(df.loc[entry_date, 'open'])
            o_exit = float(df.loc[exit_date, 'open'])
            if o_entry <= 0 or o_exit <= 0:
                continue
            fwd_gross = o_exit / o_entry - 1.0
            fwd_net = (o_exit * SELL_MULT) / (o_entry * BUY_MULT) - 1.0
            rows.append((code, csm, rmom, csm if risk_on else np.nan, fwd_net, fwd_gross))

        if len(rows) < TOP_N:
            continue
        rows_df = pd.DataFrame(
            rows, columns=['code', 'csm', 'rmom', 'rcs', 'fwd_net', 'fwd_gross']
        )
        results.append({
            'month': yyyymm,
            'signal_date': signal_date,
            'entry_date': entry_date,
            'exit_date': exit_date,
            'risk_on': risk_on,
            'n_eligible': len(rows_df),
            'rows': rows_df,
        })
    return results
