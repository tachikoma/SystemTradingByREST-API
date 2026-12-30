"""R2-C: IS 구간 유니버스 구조 및 -1.6485% 월평균 손실 원인 진단.

기존 백테스트/순열 검증을 반복하지 않고, 동일 데이터 계약으로
유니버스·수익률 분포·비용·결측·가격 매핑·시장국면을 진단한다.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.research_r2.signals import (
    BUY_MULT,
    SELL_MULT,
    compute_monthly_signals,
    next_yyyymm,
    prev_yyyymm,
)
from backtest.validation_common import load_all

IS_MONTHS = [f'{y}{m:02d}' for y in range(2016, 2023) for m in range(1, 13)
             if '201602' <= f'{y}{m:02d}' <= '202212']


def dist(x: np.ndarray) -> dict:
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) == 0:
        return {}
    q = np.percentile(x, [1, 5, 25, 50, 75, 95, 99])
    return {
        'n': int(len(x)),
        'mean': round(float(x.mean()), 6),
        'median': round(float(q[3]), 6),
        'std': round(float(x.std()), 6),
        'p01': round(float(q[0]), 6),
        'p05': round(float(q[1]), 6),
        'p25': round(float(q[2]), 6),
        'p75': round(float(q[4]), 6),
        'p95': round(float(q[5]), 6),
        'p99': round(float(q[6]), 6),
        'min': round(float(x.min()), 6),
        'max': round(float(x.max()), 6),
        'neg_ratio': round(float(np.mean(x < 0)), 4),
        'below_m20_ratio': round(float(np.mean(x < -0.20)), 4),
        'tail1_mean': round(float(x[x <= q[0]].mean()), 6),
    }


def main():
    price_data, availability_map, monthly_universe_map, _, _ = load_all('backtest_data')
    monthly = compute_monthly_signals(price_data, monthly_universe_map, availability_map, IS_MONTHS)

    # 1) 월별 유니버스 구성 및 교체율 (prev_month 스냅샷 기준)
    turnover_rows = []
    all_codes = set()
    code_month_count: dict[str, int] = {}
    for rec in monthly:
        m = rec['month']
        snap = set(monthly_universe_map.get(prev_yyyymm(m), []))
        prev_snap = set(monthly_universe_map.get(prev_yyyymm(prev_yyyymm(m)), []))
        all_codes |= snap
        for c in snap:
            code_month_count[c] = code_month_count.get(c, 0) + 1
        inter = len(snap & prev_snap)
        turnover_rows.append({
            'month': m, 'snap_size': len(snap), 'prev_size': len(prev_snap),
            'new': len(snap - prev_snap), 'out': len(prev_snap - snap),
            'turnover': round(len(snap - prev_snap) / max(len(prev_snap), 1), 4),
            'jaccard': round(inter / max(len(snap | prev_snap), 1), 4),
            'n_eligible': rec['n_eligible'],
        })
    tdf = pd.DataFrame(turnover_rows)

    # 2) 전체 종목 vs 월별 유니버스 수익률 분포 (동일 next_open·비용 계약)
    uni_net, uni_gross, all_net, all_gross = [], [], [], []
    uni_monthly_means, all_monthly_means, uni_gross_means = [], [], []
    for rec in monthly:
        r = rec['rows']
        uni_net.append(r['fwd_net'].to_numpy())
        uni_gross.append(r['fwd_gross'].to_numpy())
        uni_monthly_means.append(float(r['fwd_net'].mean()))
        uni_gross_means.append(float(r['fwd_gross'].mean()))
        # 전체 종목: 동일 진입/청산일, 거래량>0, 가용기간 충족, 가격 유효
        vals_n, vals_g = [], []
        for code, df in price_data.items():
            av = availability_map.get(code)
            if av and not (av[0] <= rec['month'] <= av[1]):
                continue
            if rec['entry_date'] not in df.index or rec['exit_date'] not in df.index:
                continue
            if float(df.loc[rec['entry_date'], 'volume']) <= 0:
                continue
            oe = float(df.loc[rec['entry_date'], 'open'])
            ox = float(df.loc[rec['exit_date'], 'open'])
            if oe <= 0 or ox <= 0 or not (np.isfinite(oe) and np.isfinite(ox)):
                continue
            vals_g.append(ox / oe - 1.0)
            vals_n.append((ox * SELL_MULT) / (oe * BUY_MULT) - 1.0)
        all_net.append(np.asarray(vals_n))
        all_gross.append(np.asarray(vals_g))
        all_monthly_means.append(float(np.mean(vals_n)))

    uni_net_arr = np.concatenate(uni_net)
    uni_gross_arr = np.concatenate(uni_gross)
    all_net_arr = np.concatenate(all_net)
    all_gross_arr = np.concatenate(all_gross)

    # 3) 제외 사유 집계 (동일 월별 레코드)
    excl = {'availability': 0, 'missing_date': 0, 'zero_volume': 0,
            'short_history': 0, 'bad_price': 0}
    for rec in monthly:
        m = rec['month']
        snap = monthly_universe_map.get(prev_yyyymm(m), [])
        for code in snap:
            av = availability_map.get(code)
            if av and not (av[0] <= m <= av[1]):
                excl['availability'] += 1
                continue
            df = price_data.get(code)
            if df is None:
                excl['missing_date'] += 1
                continue
            if rec['signal_date'] not in df.index or rec['entry_date'] not in df.index or rec['exit_date'] not in df.index:
                excl['missing_date'] += 1
                continue
            if float(df.loc[rec['entry_date'], 'volume']) <= 0:
                excl['zero_volume'] += 1
                continue
            hist = df.loc[:rec['signal_date']]
            if len(hist) < 253:
                excl['short_history'] += 1
                continue
            oe = float(df.loc[rec['entry_date'], 'open'])
            ox = float(df.loc[rec['exit_date'], 'open'])
            if oe <= 0 or ox <= 0 or not (np.isfinite(oe) and np.isfinite(ox)):
                excl['bad_price'] += 1

    # 4) 전체 데이터 품질 점검 (가격 조정·기업행위·거래정지 이상 가능성)
    zero_vol_cells = 0
    total_cells = 0
    ohlc_violations = 0
    nonpos_prices = 0
    extreme_moves = 0
    flat_days = 0
    for df in price_data.values():
        total_cells += len(df)
        zero_vol_cells += int((df['volume'] <= 0).sum())
        o = df['open'].to_numpy(float)
        h = df['high'].to_numpy(float)
        l = df['low'].to_numpy(float)
        c = df['close'].to_numpy(float)
        nonpos_prices += int(np.sum((o <= 0) | (h <= 0) | (l <= 0) | (c <= 0)))
        ohlc_violations += int(np.sum((h < np.maximum(o, c) - 1e-6) | (l > np.minimum(o, c) + 1e-6)))
        lr = np.diff(np.log(c[c > 0]))
        extreme_moves += int(np.sum(np.abs(lr) > 0.30))
        flat_days += int(np.sum(lr == 0))

    # 5) 시장 국면별 (risk_on/off)
    on_net = np.concatenate([rec['rows']['fwd_net'].to_numpy() for rec in monthly if rec['risk_on']])
    off_net = np.concatenate([rec['rows']['fwd_net'].to_numpy() for rec in monthly if not rec['risk_on']])
    on_months = sum(rec['risk_on'] for rec in monthly)
    off_months = len(monthly) - on_months

    # 6) 비용 분해 및 진입·청산 매핑 검증
    cost_drag = float(np.mean(uni_gross_arr - uni_net_arr))
    mapping_ok = all(
        rec['entry_date'][:6] == rec['month']
        and rec['exit_date'][:6] == next_yyyymm(rec['month'])
        and rec['signal_date'][:6] == prev_yyyymm(rec['month'])
        for rec in monthly
    )

    out = {
        'period': {'is_start': IS_MONTHS[0], 'is_end': IS_MONTHS[-1],
                   'evaluated_months': len(monthly),
                   'warmup_excluded': [m for m in IS_MONTHS if m not in {r['month'] for r in monthly}]},
        'universe': {
            'snap_size_mean': round(float(tdf['snap_size'].mean()), 2),
            'turnover_mean': round(float(tdf['turnover'].mean()), 4),
            'turnover_median': round(float(tdf['turnover'].median()), 4),
            'turnover_max': round(float(tdf['turnover'].max()), 4),
            'jaccard_mean': round(float(tdf['jaccard'].mean()), 4),
            'unique_codes': len(all_codes),
            'months_present_mean': round(float(np.mean(list(code_month_count.values()))), 2),
            'eligible_mean': round(float(tdf['n_eligible'].mean()), 2),
        },
        'distribution': {
            'universe_net': dist(uni_net_arr),
            'universe_gross': dist(uni_gross_arr),
            'all_stocks_net': dist(all_net_arr),
            'all_stocks_gross': dist(all_gross_arr),
        },
        'monthly_mean': {
            'universe_net': round(float(np.mean(uni_monthly_means)), 6),
            'universe_gross': round(float(np.mean(uni_gross_means)), 6),
            'all_stocks_net': round(float(np.mean(all_monthly_means)), 6),
            'cost_drag': round(cost_drag, 6),
            'analytic_random10_net': round(float(np.mean(uni_monthly_means)), 6),
            'saved_random10_net': -0.016485,
        },
        'exclusions': excl,
        'data_quality': {
            'total_cells': total_cells,
            'zero_volume_cells': zero_vol_cells,
            'zero_volume_ratio': round(zero_vol_cells / max(total_cells, 1), 6),
            'ohlc_violations': ohlc_violations,
            'nonpos_prices': nonpos_prices,
            'extreme_daily_moves_gt30pct': extreme_moves,
            'flat_close_days': flat_days,
            'monthly_mapping_ok': mapping_ok,
            'buy_mult': BUY_MULT, 'sell_mult': SELL_MULT,
        },
        'regime': {
            'risk_on_months': on_months, 'risk_off_months': off_months,
            'risk_on_net': dist(on_net), 'risk_off_net': dist(off_net),
        },
        'monthly_turnover': turnover_rows,
    }
    out_path = Path('backtest/reports/20261230_r2_signal_info/universe_diagnostics_is.json')
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')

    print('=== UNIVERSE ===', out['universe'])
    print('=== MONTHLY MEAN ===', out['monthly_mean'])
    print('=== UNIVERSE NET ===', out['distribution']['universe_net'])
    print('=== ALL NET ===', out['distribution']['all_stocks_net'])
    print('=== EXCLUSIONS ===', excl)
    print('=== DATA QUALITY ===', out['data_quality'])
    print('=== REGIME ===', {k: v for k, v in out['regime'].items() if k in ('risk_on_months', 'risk_off_months')},
          'on_mean', out['regime']['risk_on_net'].get('mean'), 'off_mean', out['regime']['risk_off_net'].get('mean'))
    print('saved:', out_path)


if __name__ == '__main__':
    main()
