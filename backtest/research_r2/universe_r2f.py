"""R2-F 유니버스 후보(U1/U2) 구성 — PIT 유동성 기반, 파라미터 고정."""

from __future__ import annotations

import numpy as np
import pandas as pd

from backtest.research_r2.signals import (
    BUY_MULT,
    SELL_MULT,
    build_market_series,
    next_yyyymm,
    prev_yyyymm,
)

U1_MIN_ADV20 = 100_000_000.0   # 1억원/일 (고정, 수익률 무관)
U2_ENTER_RANK = 250
U2_EXIT_RANK = 400
MIN_HISTORY = 253


def build_adv20(price_data: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
    """신호일 T 이하 20거래일 평균 거래대금(close*volume) 시계열."""
    out = {}
    for code, df in price_data.items():
        tv = df['close'].astype(float) * df['volume'].astype(float)
        out[code] = tv.rolling(20, min_periods=20).mean()
    return out


def _r2d_scores(closes: np.ndarray) -> tuple[float, float]:
    lr60 = np.diff(np.log(closes[-61:]))
    lr120 = np.diff(np.log(closes[-121:]))
    return (-float(np.std(lr60, ddof=1)),
            -float(np.sqrt(np.mean(np.minimum(lr120, 0.0) ** 2))))


def make_universe_records(
    price_data: dict[str, pd.DataFrame],
    availability_map: dict[str, tuple[str, ...]],
    months: list[str],
    adv20: dict[str, pd.Series],
    market_index: pd.Series,
    ma120: pd.Series,
    universe_id: str,
) -> list[dict]:
    """U1 또는 U2의 월별 적격 종목·신호·순수익 레코드 생성."""
    all_dates = market_index.index
    prev_set: set[str] = set()
    records = []

    for yyyymm in months:
        snap_key = prev_yyyymm(yyyymm)
        prev_dates = [d for d in all_dates if d[:6] == snap_key]
        month_dates = [d for d in all_dates if d[:6] == yyyymm]
        next_dates = [d for d in all_dates if d[:6] == next_yyyymm(yyyymm)]
        if not prev_dates or not month_dates or not next_dates:
            continue
        signal_date, entry_date, exit_date = prev_dates[-1], month_dates[0], next_dates[0]
        risk_on = bool(
            signal_date in ma120.index
            and np.isfinite(ma120.loc[signal_date])
            and market_index.loc[signal_date] > ma120.loc[signal_date]
        )

        # T 시점 ADV20 및 순위(모두 T 이하 데이터)
        adv_at_t = {}
        for code, s in adv20.items():
            if signal_date in s.index:
                v = float(s.loc[signal_date])
                if np.isfinite(v) and v > 0:
                    adv_at_t[code] = v
        ranked = sorted(adv_at_t, key=lambda c: -adv_at_t[c])
        rank = {c: i + 1 for i, c in enumerate(ranked)}

        if universe_id == 'u1':
            members = [c for c in ranked if adv_at_t[c] >= U1_MIN_ADV20]
        elif universe_id == 'u2':
            keep = [c for c in prev_set if rank.get(c, 10**9) <= U2_EXIT_RANK]
            members = list(keep)
            for c in ranked:
                if len(members) >= U2_ENTER_RANK:
                    break
                if c not in members:
                    members.append(c)
            prev_set = set(members)
        else:
            raise ValueError(universe_id)

        rows = []
        for code in members:
            av = availability_map.get(code)
            if av and not (av[0] <= yyyymm <= av[1]):
                continue
            df = price_data.get(code)
            if df is None or signal_date not in df.index or entry_date not in df.index or exit_date not in df.index:
                continue
            if float(df.loc[entry_date, 'volume']) <= 0:
                continue
            hist = df.loc[:signal_date]
            if len(hist) < MIN_HISTORY:
                continue
            closes = hist['close'].to_numpy(dtype=float)
            if not np.all(np.isfinite(closes[-MIN_HISTORY:])) or closes[-1] <= 0:
                continue
            oe, ox = float(df.loc[entry_date, 'open']), float(df.loc[exit_date, 'open'])
            if oe <= 0 or ox <= 0 or not (np.isfinite(oe) and np.isfinite(ox)):
                continue
            lvol, dsr = _r2d_scores(closes)
            rows.append((code, lvol, dsr, ox / oe - 1.0, (ox * SELL_MULT) / (oe * BUY_MULT) - 1.0))

        if len(rows) < 10:
            continue
        records.append({
            'month': yyyymm, 'signal_date': signal_date,
            'entry_date': entry_date, 'exit_date': exit_date,
            'risk_on': risk_on, 'universe_size': len(members),
            'rows': pd.DataFrame(rows, columns=['code', 'lvol', 'dsr', 'fwd_gross', 'fwd_net']),
        })
    return records


def structural_metrics(records: list[dict]) -> dict:
    """유니버스 구조 지표 (월별 교체율·동일가중 수익·좌측꼬리·국면별)."""
    turns, gross_means, net_means, risk_on, risk_off = [], [], [], [], []
    all_net, all_gross = [], []
    prev = None
    for rec in records:
        codes = set(rec['rows']['code'])
        if prev is not None:
            turns.append(len(codes - prev) / max(len(prev), 1))
        prev = codes
        g = rec['rows']['fwd_gross'].to_numpy()
        n = rec['rows']['fwd_net'].to_numpy()
        all_gross.append(g)
        all_net.append(n)
        gross_means.append(float(g.mean()))
        net_means.append(float(n.mean()))
        (risk_on if rec['risk_on'] else risk_off).append(float(n.mean()))
    net_arr = np.concatenate(all_net)
    return {
        'months': len(records),
        'size_mean': round(float(np.mean([r.get('universe_size', len(r['rows'])) for r in records])), 2),
        'eligible_mean': round(float(np.mean([len(r['rows']) for r in records])), 2),
        'turnover_mean': round(float(np.mean(turns)), 4),
        'ew_gross_monthly': round(float(np.mean(gross_means)), 6),
        'ew_net_monthly': round(float(np.mean(net_means)), 6),
        'ew_net_std': round(float(np.std(net_means, ddof=1)), 6),
        'stock_net_p01': round(float(np.percentile(net_arr, 1)), 6),
        'stock_net_below_m20': round(float(np.mean(net_arr < -0.20)), 4),
        'stock_net_neg_ratio': round(float(np.mean(net_arr < 0)), 4),
        'risk_on_mean': round(float(np.mean(risk_on)), 6) if risk_on else None,
        'risk_off_mean': round(float(np.mean(risk_off)), 6) if risk_off else None,
    }
