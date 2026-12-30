"""R2-F 유니버스 구조 비교 및 동결 E1 계약 포트폴리오 검증.

사용법:
    poetry run python -m backtest.research_r2.run_universe_hypotheses --phase structure
    poetry run python -m backtest.research_r2.run_universe_hypotheses --phase portfolio --universes u1,u2
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from backtest.research_r2.portfolio_sim import build_lookup, simulate
from backtest.research_r2.run_execution_contracts import summarize
from backtest.research_r2.run_signal_info_test import IS_MONTHS
from backtest.research_r2.signals import build_market_series, compute_monthly_signals
from backtest.research_r2.universe_r2f import (
    U1_MIN_ADV20,
    U2_ENTER_RANK,
    U2_EXIT_RANK,
    build_adv20,
    make_universe_records,
    structural_metrics,
)
from backtest.validation_common import load_all

SEED = 20261230
PERMS = 500
BONFERRONI_P = 0.05 / 15   # 누적 15개 IS 가설


def load_records(price_data, availability_map, monthly_universe_map, adv20, market_index, ma120, uid):
    if uid == 'u0':
        return compute_monthly_signals(price_data, monthly_universe_map, availability_map, IS_MONTHS)
    return make_universe_records(price_data, availability_map, IS_MONTHS, adv20, market_index, ma120, uid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--phase', choices=['structure', 'portfolio'], required=True)
    parser.add_argument('--universes', default='u0,u1,u2')
    parser.add_argument('--perms', type=int, default=PERMS)
    parser.add_argument('--out-dir', default='backtest/reports/20261230_r2_signal_info')
    args = parser.parse_args()

    price_data, availability_map, monthly_universe_map, _, _ = load_all('backtest_data')
    market_ret, market_index = build_market_series(price_data)
    ma120 = market_index.rolling(120, min_periods=120).mean()
    adv20 = build_adv20(price_data) if args.phase == 'structure' or any(u != 'u0' for u in args.universes.split(',')) else {}

    uids = [u.strip() for u in args.universes.split(',')]
    records = {u: load_records(price_data, availability_map, monthly_universe_map, adv20, market_index, ma120, u) for u in uids}
    print('months', IS_MONTHS[0], '~', IS_MONTHS[-1], {u: len(v) for u, v in records.items()})

    if args.phase == 'structure':
        out = {
            'phase': 'structure', 'start_month': IS_MONTHS[0], 'end_month': IS_MONTHS[-1],
            'u1_min_adv20': U1_MIN_ADV20, 'u2_enter_rank': U2_ENTER_RANK, 'u2_exit_rank': U2_EXIT_RANK,
            'metrics': {u: structural_metrics(recs) for u, recs in records.items()},
        }
        u0 = out['metrics'].get('u0')
        for u in ('u1', 'u2'):
            if u in out['metrics'] and u0:
                m = out['metrics'][u]
                out['metrics'][u]['structural_gate_pass'] = bool(
                    m['turnover_mean'] < u0['turnover_mean']
                    and m['ew_gross_monthly'] > u0['ew_gross_monthly']
                    and m['stock_net_below_m20'] <= u0['stock_net_below_m20']
                    and m['stock_net_p01'] >= u0['stock_net_p01']
                )
        for u, m in out['metrics'].items():
            print(u, m)
        p = Path(args.out_dir) / 'universe_structure_is.json'
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
        print('saved:', p)
        return

    # portfolio phase: E1 단일 동결 계약, 500회 순열
    out = {
        'phase': 'portfolio', 'contract': 'e1', 'perms': args.perms, 'seed': SEED,
        'bonferroni_p': BONFERRONI_P, 'results': {},
    }
    for uid in uids:
        recs = records[uid]
        lookup = build_lookup(recs, price_data)
        out['results'][uid] = {}
        for cand in ('lvol', 'dsr'):
            s_net = simulate(recs, price_data, cand, 'e1', lookup=lookup)
            s_gross = simulate(recs, price_data, cand, 'e1', zero_cost=True, lookup=lookup)
            rng = np.random.default_rng(SEED)
            rand_net, rand_gross = [], []
            for _ in range(args.perms):
                rand_net.append(simulate(recs, price_data, cand, 'e1', rng=rng, lookup=lookup)['mean_monthly'])
                rand_gross.append(simulate(recs, price_data, cand, 'e1', zero_cost=True, rng=rng, lookup=lookup)['mean_monthly'])
            rand_net, rand_gross = np.asarray(rand_net), np.asarray(rand_gross)
            p_net = float((1 + np.sum(rand_net >= s_net['mean_monthly'])) / (args.perms + 1))
            gross_exc = s_gross['mean_monthly'] - float(rand_gross.mean())
            net_exc = s_net['mean_monthly'] - float(rand_net.mean())
            rec = summarize(s_net)
            rec.update({
                'universe': uid, 'candidate': cand,
                'gross_mean_monthly': round(s_gross['mean_monthly'], 6),
                'gross_excess_vs_random': round(gross_exc, 6),
                'net_excess_vs_random': round(net_exc, 6),
                'perm_p_net': round(p_net, 5),
                'gate_pass': bool(
                    s_net['cumulative_net'] > 0 and gross_exc > 0
                    and p_net < BONFERRONI_P and s_net['mdd'] >= -0.30 and s_net['sharpe'] > 0.3
                ),
            })
            out['results'][uid][cand] = rec
            print(
                f"{uid} {cand:5s} cum={rec['cumulative_net']:.4f} cagr={rec['cagr']:.4f} "
                f"mdd={rec['mdd']:.4f} sharpe={rec['sharpe']:.3f} gross_exc={gross_exc:.5f} "
                f"net_exc={net_exc:.5f} p={p_net:.5f} turn={rec['turnover_notional']:.3f} "
                f"trades={rec['trade_count']} forced={rec['forced_exit_ratio']:.3f} PASS={rec['gate_pass']}"
            )
    p = Path(args.out_dir) / 'universe_portfolio_is.json'
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print('saved:', p)


if __name__ == '__main__':
    main()
