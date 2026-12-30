"""R2 신규 신호 정보력 저비용 사전 검증 (사전 확정 기준 적용).

사용법:
    poetry run python -m backtest.research_r2.run_signal_info_test --phase is
    poetry run python -m backtest.research_r2.run_signal_info_test --phase oos --candidates csm

IS(201602~202212)에서 PASS한 후보만 최종 OOS(202301~202608)를 1회 확인한다.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.research_r2.signals import TOP_N, compute_monthly_signals
from backtest.validation_common import load_all

IS_MONTHS = [f'{y}{m:02d}' for y in range(2016, 2023) for m in range(1, 13)
             if '201602' <= f'{y}{m:02d}' <= '202212']
OOS_MONTHS = [f'{y}{m:02d}' for y in range(2023, 2027) for m in range(1, 13)
              if '202301' <= f'{y}{m:02d}' <= '202608']
CANDIDATES = ('csm', 'rmom', 'rcs')
PERMS = 200
SEED = 20261230


def spearman_ic(a: np.ndarray, b: np.ndarray) -> float:
    """Tie 보정 순위 상관(Spearman IC), scipy 의존성 없음."""
    ra = pd.Series(a).rank().to_numpy(dtype=float)
    rb = pd.Series(b).rank().to_numpy(dtype=float)
    da, db = ra - ra.mean(), rb - rb.mean()
    denom = float(np.sqrt(np.dot(da, da) * np.dot(db, db)))
    return float(np.dot(da, db) / denom) if denom > 0 else float('nan')


def newey_west_t(x: np.ndarray, lag: int = 2) -> float:
    """시계열 평균의 Newey-West(Bartlett) 수정 t-stat."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 5:
        return float('nan')
    d = x - x.mean()
    var = float(np.dot(d, d)) / n
    for k in range(1, min(lag, n - 1) + 1):
        w = 1.0 - k / (lag + 1.0)
        cov = float(np.dot(d[k:], d[:-k])) / n
        var += 2.0 * w * cov
    if var <= 1e-18:
        return float('nan')
    return float(x.mean() / np.sqrt(var / n))


def evaluate(monthly: list[dict], candidate: str, perms: int = PERMS, seed: int = SEED) -> dict:
    rng = np.random.default_rng(seed)
    ics, top_returns, null_means_by_month = [], [], []
    per_month = []

    # 순열 분포를 월별로 동일 RNG로 구성해 후보 간 비교 가능성 확보
    null_matrix = np.zeros((perms, len(monthly)), dtype=float)
    for m_idx, rec in enumerate(monthly):
        rows = rec['rows']
        active = rec['risk_on'] if candidate == 'rcs' else True
        if not active:
            top_returns.append(0.0)
            per_month.append({
                'month': rec['month'], 'signal_date': rec['signal_date'],
                'entry_date': rec['entry_date'], 'exit_date': rec['exit_date'],
                'risk_on': rec['risk_on'], 'n_eligible': len(rows),
                'ic': None, 'top10_net': 0.0,
            })
            continue

        sig = rows[candidate].to_numpy(dtype=float)
        fwd = rows['fwd_net'].to_numpy(dtype=float)
        valid = np.isfinite(sig) & np.isfinite(fwd)
        sig, fwd = sig[valid], fwd[valid]
        if len(sig) < TOP_N:
            top_returns.append(0.0)
            per_month.append({'month': rec['month'], 'ic': None, 'top10_net': 0.0})
            continue

        ic = spearman_ic(sig, fwd)
        ics.append(ic)
        top_idx = np.argsort(-sig)[:TOP_N]
        top_ret = float(fwd[top_idx].mean())
        top_returns.append(top_ret)

        for b in range(perms):
            pick = rng.choice(len(fwd), size=TOP_N, replace=False)
            null_matrix[b, m_idx] = float(fwd[pick].mean())
        per_month.append({
            'month': rec['month'], 'signal_date': rec['signal_date'],
            'entry_date': rec['entry_date'], 'exit_date': rec['exit_date'],
            'risk_on': rec['risk_on'], 'n_eligible': int(len(sig)),
            'ic': round(ic, 5), 'top10_net': round(top_ret, 6),
        })

    obs_mean = float(np.mean(top_returns)) if top_returns else float('nan')
    null_means = null_matrix.mean(axis=1)
    p_value = float((1 + np.sum(null_means >= obs_mean)) / (perms + 1))
    ic_arr = np.asarray(ics, dtype=float)
    ic_mean = float(ic_arr.mean()) if len(ic_arr) else float('nan')
    ic_t = newey_west_t(ic_arr) if len(ic_arr) else float('nan')
    ic_pos_ratio = float(np.mean(ic_arr > 0)) if len(ic_arr) else float('nan')
    compound = float(np.prod(1.0 + np.asarray(top_returns)) - 1.0)

    return {
        'candidate': candidate,
        'months': len(monthly),
        'ic_months': len(ics),
        'ic_mean': round(ic_mean, 5) if np.isfinite(ic_mean) else None,
        'ic_nw_t': round(ic_t, 4) if np.isfinite(ic_t) else None,
        'ic_pos_ratio': round(ic_pos_ratio, 4) if np.isfinite(ic_pos_ratio) else None,
        'top10_mean_monthly_net': round(obs_mean, 6) if np.isfinite(obs_mean) else None,
        'top10_compound_net': round(compound, 6),
        'null_mean_of_means': round(float(null_means.mean()), 6),
        'null_p05': round(float(np.percentile(null_means, 5)), 6),
        'null_p95': round(float(np.percentile(null_means, 95)), 6),
        'perm_p_one_sided': round(p_value, 5),
        'per_month': per_month,
    }


def gate_is(m: dict) -> bool:
    return (
        m['ic_mean'] is not None
        and m['ic_mean'] >= 0.02
        and m['ic_nw_t'] is not None
        and m['ic_nw_t'] >= 2.0
        and m['ic_pos_ratio'] is not None
        and m['ic_pos_ratio'] >= 0.60
        and m['top10_mean_monthly_net'] is not None
        and m['top10_mean_monthly_net'] > 0
        and m['perm_p_one_sided'] < 0.05
    )


def gate_oos(m: dict) -> bool:
    return (
        m['ic_mean'] is not None
        and m['ic_mean'] > 0
        and m['top10_mean_monthly_net'] is not None
        and m['top10_mean_monthly_net'] > 0
        and m['perm_p_one_sided'] < 0.05
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--phase', choices=['is', 'oos'], required=True)
    parser.add_argument('--candidates', default=','.join(CANDIDATES))
    parser.add_argument('--perms', type=int, default=PERMS)
    parser.add_argument('--out-dir', default='backtest/reports/20261230_r2_signal_info')
    args = parser.parse_args()

    months = IS_MONTHS if args.phase == 'is' else OOS_MONTHS
    candidates = [c.strip() for c in args.candidates.split(',') if c.strip()]

    price_data, availability_map, monthly_universe_map, _, _ = load_all('backtest_data')
    monthly = compute_monthly_signals(price_data, monthly_universe_map, availability_map, months)
    print(f'phase={args.phase} months={months[0]}~{months[-1]} evaluated={len(monthly)}')

    out = {
        'phase': args.phase,
        'start_month': months[0],
        'end_month': months[-1],
        'perms': args.perms,
        'seed': SEED,
        'cost': {'buy_slippage': 0.002, 'sell_slippage': 0.002,
                 'commission_rate': 0.00015, 'tax_rate': 0.0020},
        'universe': 'prev_month top250, next_open 1-month hold, top10 equal weight',
        'results': {},
    }
    for cand in candidates:
        m = evaluate(monthly, cand, perms=args.perms)
        m['gate_pass'] = gate_is(m) if args.phase == 'is' else gate_oos(m)
        out['results'][cand] = m
        print(
            f"{cand:5s} IC={m['ic_mean']} t={m['ic_nw_t']} pos={m['ic_pos_ratio']} "
            f"top10={m['top10_mean_monthly_net']} null={m['null_mean_of_means']} "
            f"p={m['perm_p_one_sided']} PASS={m['gate_pass']}"
        )

    out_path = Path(args.out_dir) / f'signal_info_{args.phase}.json'
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'saved: {out_path}')


if __name__ == '__main__':
    main()
