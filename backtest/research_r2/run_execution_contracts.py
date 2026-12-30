"""R2-E 실행 계약 비교 (E1/E2/E3, IS 71개월, 사전 확정 기준).

사용법:
    poetry run python -m backtest.research_r2.run_execution_contracts --contracts e1
    poetry run python -m backtest.research_r2.run_execution_contracts --contracts e1,e2,e3
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from backtest.research_r2.portfolio_sim import build_lookup, simulate
from backtest.research_r2.run_signal_info_test import IS_MONTHS
from backtest.research_r2.signals import compute_monthly_signals
from backtest.research_r2.signals_r2d import add_r2d_signals
from backtest.validation_common import load_all

SEED = 20261230
BONFERRONI_P = 0.05 / 8   # 기존 5 후보 + E1/E2/E3
CANDIDATES = ('lvol', 'dsr')


def summarize(sim: dict) -> dict:
    r = np.asarray(sim['monthly_returns'], dtype=float)
    on = np.asarray([d['ret'] for d in sim['detail'] if d['risk_on']], dtype=float)
    off = np.asarray([d['ret'] for d in sim['detail'] if not d['risk_on']], dtype=float)
    return {
        'cagr': round(sim['cagr'], 6),
        'cumulative_net': round(sim['cumulative_net'], 6),
        'mdd': round(sim['mdd'], 6),
        'sharpe': round(sim['sharpe'], 4),
        'mean_monthly': round(sim['mean_monthly'], 6),
        'turnover_notional': round(sim['turnover_notional'], 4),
        'avg_holding_days': round(sim['avg_holding_days'], 2),
        'trade_count': sim['trade_count'],
        'total_cost_ratio': round(sim['total_cost_ratio'], 4),
        'forced_exits': sim['forced_exits'],
        'forced_blocked': sim['forced_blocked'],
        'forced_exit_ratio': round(sim['forced_exit_ratio'], 4),
        'avg_positions': round(sim['avg_positions'], 2),
        'risk_on_mean_monthly': round(float(on.mean()), 6) if len(on) else None,
        'risk_off_mean_monthly': round(float(off.mean()), 6) if len(off) else None,
        'monthly_returns': [round(float(x), 6) for x in r],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--contracts', default='e1')
    parser.add_argument('--candidates', default=','.join(CANDIDATES))
    parser.add_argument('--perms', type=int, default=200)
    parser.add_argument('--out-dir', default='backtest/reports/20261230_r2_signal_info')
    args = parser.parse_args()

    contracts = [c.strip() for c in args.contracts.split(',')]
    candidates = [c.strip() for c in args.candidates.split(',')]

    price_data, availability_map, monthly_universe_map, _, _ = load_all('backtest_data')
    monthly = compute_monthly_signals(price_data, monthly_universe_map, availability_map, IS_MONTHS)
    add_r2d_signals(monthly, price_data)
    lookup = build_lookup(monthly, price_data)
    print(f'IS months={monthly[0]["month"]}~{monthly[-1]["month"]} n={len(monthly)} lookup={len(lookup)}')

    out = {
        'phase': 'is', 'start_month': monthly[0]['month'], 'end_month': monthly[-1]['month'],
        'perms': args.perms, 'seed': SEED, 'bonferroni_p': BONFERRONI_P,
        'gate': 'cum_net>0 AND gross_excess>0 AND net_excess_perm_p<0.00625',
        'results': {},
    }
    for contract in contracts:
        out['results'][contract] = {}
        for cand in candidates:
            s_net = simulate(monthly, price_data, cand, contract, lookup=lookup)
            s_gross = simulate(monthly, price_data, cand, contract, zero_cost=True, lookup=lookup)
            rng = np.random.default_rng(SEED)
            rand_net, rand_gross = [], []
            for _ in range(args.perms):
                rand_net.append(simulate(monthly, price_data, cand, contract, rng=rng, lookup=lookup)['mean_monthly'])
                rand_gross.append(simulate(monthly, price_data, cand, contract, zero_cost=True, rng=rng, lookup=lookup)['mean_monthly'])
            rand_net = np.asarray(rand_net)
            rand_gross = np.asarray(rand_gross)
            p_net = float((1 + np.sum(rand_net >= s_net['mean_monthly'])) / (args.perms + 1))
            p_gross = float((1 + np.sum(rand_gross >= s_gross['mean_monthly'])) / (args.perms + 1))
            gross_excess = s_gross['mean_monthly'] - float(rand_gross.mean())
            net_excess = s_net['mean_monthly'] - float(rand_net.mean())
            rec = summarize(s_net)
            rec.update({
                'candidate': cand, 'contract': contract,
                'gross_mean_monthly': round(s_gross['mean_monthly'], 6),
                'gross_cumulative': round(float(np.prod(1 + np.asarray(s_gross['monthly_returns'])) - 1), 6),
                'random_net_mean_monthly': round(float(rand_net.mean()), 6),
                'random_gross_mean_monthly': round(float(rand_gross.mean()), 6),
                'gross_excess_vs_random': round(gross_excess, 6),
                'net_excess_vs_random': round(net_excess, 6),
                'perm_p_net': round(p_net, 5),
                'perm_p_gross': round(p_gross, 5),
                'gate_pass': bool(s_net['cumulative_net'] > 0 and gross_excess > 0 and p_net < BONFERRONI_P),
            })
            out['results'][contract][cand] = rec
            print(
                f"{contract} {cand:5s} cum={rec['cumulative_net']:.4f} cagr={rec['cagr']:.4f} "
                f"mdd={rec['mdd']:.4f} sharpe={rec['sharpe']:.3f} gross_exc={gross_excess:.5f} "
                f"net_exc={net_excess:.5f} p={p_net:.5f} turn={rec['turnover_notional']:.3f} "
                f"trades={rec['trade_count']} cost={rec['total_cost_ratio']:.4f} "
                f"forced={rec['forced_exit_ratio']:.3f} PASS={rec['gate_pass']}"
            )

    out_path = Path(args.out_dir) / 'execution_contracts_is.json'
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print('saved:', out_path)


if __name__ == '__main__':
    main()
