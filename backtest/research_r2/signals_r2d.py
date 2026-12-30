"""R2-D 후보 신호 (LVOL / DSR) — R2-A/B 코드 무변경 확장."""

from __future__ import annotations

import numpy as np

LVOL_WINDOW = 60
DSR_WINDOW = 120


def add_r2d_signals(monthly: list[dict], price_data: dict) -> None:
    """기존 monthly 레코드의 rows에 lvol, dsr 컬럼을 추가한다(제자리).

    두 신호 모두 신호일 T(포함) 이하 종가로 계산한다.
    """
    for rec in monthly:
        rows = rec['rows']
        lvol, dsr = [], []
        for code in rows['code']:
            df = price_data[code]
            closes = df.loc[:rec['signal_date']]['close'].to_numpy(dtype=float)
            lr60 = np.diff(np.log(closes[-(LVOL_WINDOW + 1):]))
            lr120 = np.diff(np.log(closes[-(DSR_WINDOW + 1):]))
            lvol.append(-float(np.std(lr60, ddof=1)))
            dsr.append(-float(np.sqrt(np.mean(np.minimum(lr120, 0.0) ** 2))))
        rows['lvol'] = lvol
        rows['dsr'] = dsr
