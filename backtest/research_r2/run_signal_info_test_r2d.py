"""R2-D 신규 후보(LVOL/DSR) IS 정보력 사전 검증.

사용법: poetry run python -m backtest.research_r2.run_signal_info_test_r2d --phase is
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from backtest.research_r2.run_signal_info_test import (
    IS_MONTHS,
    PERMS,
    SEED,
    evaluate,
)
from backtest.research_r2.signals import TOP_N, compute_monthly_signals
from backtest.research_r2.signals_r2d import add_r2d_signals
from backtest.validation_common import load_all

CANDIDATES = ('lvol', 'dsr')


def top10_turnover(monthly: list[dict], candidate: str) -> float:
    prev = None
    ratios = []
    for rec in monthly:
        rows = rec['rows']
        active = rec['risk_on'] if candidate == 'rcs' else True
        if not active:
            continue
        cur = set(rows.nlargest(TOP_N, candidate)['code'])
        if prev is not None:
            ratios.append(len(cur - prev) / TOP_N)
        prev = cur
    return float(np.mean(ratios)) if ratios else float('nan')


def gate_is_r2d(m: dict) -> bool:
    return (
        m['ic_mean'] is not None and m['ic_mean'] >= 0.02
        and m['ic_nw_t'] is not None and m['ic_nw_t'] >= 2.0
        and m['ic_pos_ratio'] is not None and m['ic_pos_ratio'] >= 0.60
        and m['gross_excess_vs_random'] is not None and m['gross_excess_vs_random'] > 0
        and m['top10_mean_monthly_net'] is not None and m['top10_mean_monthly_net'] > 0
        and m['perm_p_one_sided'] < 0.01   # Bonferroni 0.05/5
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--phase', choices=['is'], default='is')
    parser.add_argument('--perms', type=int, default=PERMS)
    parser.add_argument('--out-dir', default='backtest/reports/20261230_r2_signal_info')
    args = parser.parse_args()

    price_data, availability_map, monthly_universe_map, _, _ = load_all('backtest_data')
    monthly = compute_monthly_signals(price_data, monthly_universe_map, availability_map, IS_MONTHS)
    add_r2d_signals(monthly, price_data)
    print(f'phase={args.phase} months={monthly[0]["month"]}~{monthly[-1]["month"]} evaluated={len(monthly)}')

    # 무작위10 비용 전 기대값(모집단 평균, 순열 재실행 없음)
    null_gross = float(np.mean([rec['rows']['fwd_gross'].mean() for rec in monthly]))

    out = {
        'phase': args.phase,
        'start_month': monthly[0]['month'],
        'end_month': monthly[-1]['month'],
        'perms': args.perms,
        'seed': SEED,
        'null_gross_analytic': round(null_gross, 6),
        'gate': 'IS PASS: IC>=0.02, NWt>=2.0, IC>0>=60%, gross_excess>0, net>0, perm_p<0.01 (Bonferroni 0.05/5)',
        'results': {},
    }
    for cand in CANDIDATES:
        m = evaluate(monthly, cand, perms=args.perms)
        top_gross = float(np.mean([
            rec['rows'].nlargest(TOP_N, cand)['fwd_gross'].mean() for rec in monthly
        ]))
        m['top10_mean_monthly_gross'] = round(top_gross, 6)
        m['gross_excess_vs_random'] = round(top_gross - null_gross, 6)
        m['top10_turnover'] = round(top10_turnover(monthly, cand), 4)
        m['gate_pass'] = gate_is_r2d(m)
        out['results'][cand] = m
        print(
            f"{cand:5s} IC={m['ic_mean']} t={m['ic_nw_t']} pos={m['ic_pos_ratio']} "
            f"gross_excess={m['gross_excess_vs_random']} net={m['top10_mean_monthly_net']} "
            f"p={m['perm_p_one_sided']} turnover={m['top10_turnover']} PASS={m['gate_pass']}"
        )

    out_path = Path(args.out_dir) / 'signal_info_r2d_is.json'
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print('saved:', out_path)


if __name__ == '__main__':
    main()
