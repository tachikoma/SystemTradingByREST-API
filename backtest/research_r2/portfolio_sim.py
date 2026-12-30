"""R2-E 연속 보유 포트폴리오 시뮬레이터 (E1/E2/E3, PIT·next_open·실전비용).

신호 파라미터·유니버스는 동결, 실행 계약만 변경한다.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backtest.research_r2.signals import BUY_MULT, SELL_MULT, TOP_N

EXIT_BUFFER_RANK = 15   # E2 고정 가설


def _tradable(df: pd.DataFrame, date: str, lookup: dict | None = None, code: str = '') -> tuple[bool, float]:
    if lookup is not None:
        return lookup.get((code, date), (False, float('nan')))
    if df is None or date not in df.index:
        return False, float('nan')
    o = float(df.loc[date, 'open'])
    v = float(df.loc[date, 'volume'])
    return (np.isfinite(o) and o > 0 and v > 0), o


def build_lookup(monthly: list[dict], price_data: dict[str, pd.DataFrame]) -> dict:
    """시뮬레이션에 필요한 (code, date) → (tradable, open) O(1) 조회 테이블."""
    codes = set()
    dates = set()
    for rec in monthly:
        codes.update(rec['rows']['code'])
        dates.add(rec['entry_date'])
        dates.add(rec['exit_date'])
    lookup = {}
    for code in codes:
        df = price_data.get(code)
        if df is None:
            continue
        sub = df[df.index.isin(dates)]
        for d, row in sub.iterrows():
            o = float(row['open'])
            v = float(row['volume'])
            lookup[(code, d)] = (bool(np.isfinite(o) and o > 0 and v > 0), o)
    return lookup


def _select_target(
    eligible: pd.DataFrame,
    candidate: str,
    contract: str,
    holdings: dict,
    month: str,
    rng: np.random.Generator | None = None,
) -> list[str]:
    """계약별 목표 종목(최대 TOP_N) 선정."""
    if rng is not None:
        if contract == 'e1':
            # E1 무작위 대조군: 전체 순위 정렬 없이 적격군에서 상위10 직접 추출
            return [str(c) for c in rng.choice(eligible['code'].to_numpy(), size=TOP_N, replace=False)]
        scores = rng.random(len(eligible))
    else:
        scores = eligible[candidate].to_numpy(dtype=float)
    order = np.argsort(-scores)
    ranked = [str(eligible['code'].iloc[i]) for i in order]
    rank = {c: i + 1 for i, c in enumerate(ranked)}

    if contract == 'e1':
        return ranked[:TOP_N]
    if contract == 'e2':
        # 상위10 진입 / 상위15 이탈
        keep = [c for c in holdings if rank.get(c, 9999) <= EXIT_BUFFER_RANK]
        keep = keep[:TOP_N]
        for c in ranked[:TOP_N]:
            if len(keep) >= TOP_N:
                break
            if c not in keep:
                keep.append(c)
        return keep[:TOP_N]
    if contract == 'e3':
        # 분기 첫 달에만 E1 목표 재선정, 그 외 달은 보유 유지
        if month[4:6] not in ('01', '04', '07', '10'):
            return list(holdings.keys())[:TOP_N]
        return ranked[:TOP_N]
    raise ValueError(f'unknown contract: {contract}')


def simulate(
    monthly: list[dict],
    price_data: dict[str, pd.DataFrame],
    candidate: str,
    contract: str = 'e1',
    zero_cost: bool = False,
    rng: np.random.Generator | None = None,
    lookup: dict | None = None,
) -> dict:
    """연속 보유 포트폴리오를 시뮬레이션한다.

    zero_cost=True는 동일 계약의 비용 전(gross) 수익률을 구하기 위한 것.
    """
    buy_mult = 1.0 if zero_cost else BUY_MULT
    sell_mult = 1.0 if zero_cost else SELL_MULT

    equity = 1.0
    cash = 1.0
    holdings: dict[str, dict] = {}   # code -> {qty, last_price, buy_date}
    monthly_returns, monthly_gross_returns = [], []
    trade_count = 0
    buy_notional, sell_notional, total_cost = 0.0, 0.0, 0.0
    forced_exits, forced_blocked, held_position_months = 0, 0, 0
    holding_days_closed = []
    detail = []

    for idx, rec in enumerate(monthly):
        entry_date = rec['entry_date']
        exit_date = rec['exit_date']
        start_equity = equity
        eligible = rec['rows']
        elig_set = set(eligible['code'])
        month = rec['month']
        exits_this_month = 0

        # 1) 강제 이탈(유니버스/가용성/적격 이탈) 처리
        for code in list(holdings.keys()):
            pos = holdings[code]
            ok, o = _tradable(None, entry_date, lookup, code)
            if code in elig_set:
                continue
            if ok:
                proceeds = pos['qty'] * o * sell_mult
                cash += proceeds
                total_cost += pos['qty'] * o * (1.0 - sell_mult)
                sell_notional += pos['qty'] * o
                trade_count += 1
                exits_this_month += 1
                forced_exits += 1
                holding_days_closed.append(
                    (pd.to_datetime(entry_date, format='%Y%m%d')
                     - pd.to_datetime(pos['buy_date'], format='%Y%m%d')).days
                )
                del holdings[code]
            else:
                forced_blocked += 1
                pos['last_price'] = pos.get('last_price', np.nan)

        # 2) 목표 선정
        target = _select_target(eligible, candidate, contract, holdings, month, rng)

        # 3) 자의적 매도(목표 이탈)
        for code in list(holdings.keys()):
            if code in target:
                continue
            pos = holdings[code]
            ok, o = _tradable(None, entry_date, lookup, code)
            if ok:
                cash += pos['qty'] * o * sell_mult
                total_cost += pos['qty'] * o * (1.0 - sell_mult)
                sell_notional += pos['qty'] * o
                trade_count += 1
                exits_this_month += 1
                holding_days_closed.append(
                    (pd.to_datetime(entry_date, format='%Y%m%d')
                     - pd.to_datetime(pos['buy_date'], format='%Y%m%d')).days
                )
                del holdings[code]
            else:
                forced_blocked += 1

        # 4) 신규 매수(잔류 종목은 재매수 없음, 비중 재조정 없음)
        mark_at_entry = cash + sum(
            pos['qty'] * (_tradable(None, entry_date, lookup, c)[1]
                          if _tradable(None, entry_date, lookup, c)[0]
                          else pos.get('last_price', 0.0))
            for c, pos in holdings.items()
        )
        for code in target:
            if code in holdings:
                continue
            ok, o = _tradable(None, entry_date, lookup, code)
            if not ok:
                continue
            budget = min(mark_at_entry / TOP_N, cash)
            if budget <= 0:
                continue
            qty = budget / (o * buy_mult)
            cash -= budget
            holdings[code] = {'qty': qty, 'last_price': o, 'buy_date': entry_date}
            total_cost += qty * o * (buy_mult - 1.0)
            buy_notional += qty * o
            trade_count += 1

        held_position_months += len(holdings) + exits_this_month

        # 5) 월말 평가 (exit_date = 다음 달 첫 거래일 open)
        end_value = cash
        for code, pos in holdings.items():
            ok, o = _tradable(None, exit_date, lookup, code)
            px = o if ok else pos.get('last_price', 0.0)
            pos['last_price'] = px
            end_value += pos['qty'] * px
        equity = end_value
        monthly_returns.append(equity / start_equity - 1.0)
        detail.append({
            'month': month, 'risk_on': rec['risk_on'],
            'ret': monthly_returns[-1], 'equity': equity,
            'n_holdings': len(holdings), 'trades': trade_count,
        })

    r = np.asarray(monthly_returns, dtype=float)
    n = len(r)
    cum = float(np.prod(1.0 + r) - 1.0)
    cagr = float((1.0 + cum) ** (12.0 / n) - 1.0) if cum > -1 else -1.0
    eq_curve = np.concatenate([[1.0], np.cumprod(1.0 + r)])
    mdd = float(np.min(eq_curve / np.maximum.accumulate(eq_curve) - 1.0))
    sharpe = float(r.mean() / r.std(ddof=1) * np.sqrt(12)) if r.std(ddof=1) > 0 else float('nan')
    one_way_turnover = float((buy_notional + sell_notional) / (2.0 * n))
    return {
        'cagr': cagr, 'cumulative_net': cum, 'mdd': mdd, 'sharpe': sharpe,
        'mean_monthly': float(r.mean()), 'turnover_notional': one_way_turnover,
        'avg_holding_days': float(np.mean(holding_days_closed)) if holding_days_closed else float('nan'),
        'trade_count': trade_count, 'total_cost_ratio': total_cost,
        'forced_exits': forced_exits, 'forced_blocked': forced_blocked,
        'forced_exit_ratio': forced_exits / max(held_position_months, 1),
        'avg_positions': float(np.mean([d['n_holdings'] for d in detail])),
        'monthly_returns': monthly_returns, 'detail': detail,
    }
