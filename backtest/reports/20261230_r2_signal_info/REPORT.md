# R2-A/B 보고 — 기존 연구 재사용 및 신규 신호 정보력 사전 검증

- 브랜치/HEAD: `research/mac-r1` @ `d4a1556` (R1 증거·산출물 보존, 기준선 재실행 없음)
- 데이터: `data/backtest_data.db` + `cache/backtest_data_price_data.parquet` (2,962종목, 20160104~20260909, 250종목/월 스냅샷)
- 환경 기술 부채 해결: `poetry.lock`은 Poetry **2.4.3** 생성분(content-hash `1205e5ee…`), 로컬 CLI는 2.2.1로 알고리즘 불일치. Poetry CLI만 2.4.3으로 복구 → `poetry check --lock` = `All set!`, `poetry install --with backtest` = **0 updates / 0 removals**. lock·pyproject·의존성 버전 무변경.

## 1. 기존 프로젝트 연구 성과 재사용 비교표

| 프로젝트 / 브랜치 | 검증된 가설·피처 | 탈락 전략 및 원인 | 유니버스·레짐 | PIT·비용·검증 방식 | SysTr 재사용 판단 |
|---|---|---|---|---|---|
| `omr-research` (OMR 계열) | 5일 -10% 과반등 + MA200 + 일별 breadth 게이트, next_open, 5일/회복 매도 (WATCH 100: +40.09%, MDD -18.80%, PF 1.288) | 월말 ADV top-n **룩어헤드 확인**(CAGR 13.94%→-0.85%); 전체 3,218종목 breadth ON **-49.2%**; PIT 606 ON 비용이 총이익의 **172%**; WFA 4/7 음수, block bootstrap P(>0)=0.584 | PIT 3,340종목(상장폐지 포함)으로 breadth 분모 산출, WATCH 100은 현재 유니버스 백캐스트(선택편향) | 일별 가변 분모, 거래량 0 체결 차단, 신호 캐시 파라미터 계약, 비용 분리(수수료+세금+슬리피지 0.001), WFA+블록부트스트랩 | **검증 방법론만 재사용**(거래량 0 가드, 비용 분리, 순열/부트스트랩). 신호·파라미터·WATCH 유니버스는 미재사용 |
| `kr-quant-engine` | ETF 로테이션: `0.55·z(ret_60)+0.45·z(ret_120)` + KOSPI MA120/기울기20 게이팅, 정적 16 ETF (CAGR 24.27%, MDD -35.79%, Sharpe 1.089) | 자동 573 ETF **CAGR 12.2% / MDD -42.8%**로 정적 열위; 멀티인덱스(QQQ) OOS 열위; 목표비중 리밸런싱·트레일링 스톱·하드캡·소프트 추세보너스 모두 OOS 열위 | 정적 16 ETF + 1,370 PIT ETF 스냅샷(침해 0건), 60일 후행 유동성 10억원, 상장 60일 | PIT 멤버십 최우선 필터, 후행 윈도우, state-based WF, factorial ablation, strategy freeze SHA-256, 수수료/스프레드/슬리피지 분리 | **필터 체인·레짐 게이팅·freeze/검증 설계 재사용**. ETF 전용 신호·파라미터는 개별종목에 미이식 |
| SysTr `feature/strategy-research` (`5019147`) | `prev_month` 스냅샷 정렬이 룩어헤드 제거의 핵심(`same_month` 대비 ~40%p 왜곡) | `vb` **SIGNAL_NO_INFO**(-58.6%/년), `vb_daily`·`trend_follow` **NEGATIVE_INFO**, `value` pykrx 의존 보류 | 2,962종목, 월 상위 250, `prev_month`, 36개월 IS→12개월 OS 8윈도우 | `validation_common.load_all()`, `run_wfa_validation`, `run_parameter_stability`, `run_monte_carlo` MC-A/B/C/D(`_buy_patch` 순열), 수수료 0.015%+세금 0.20%+슬리피지 0.2% | **검증 인프라·데이터 로더·비용 상수 직접 재사용**. RSI(2) 계열 신호 전면 제외 |
| SysTr `research/mac-r1` (`d4a1556`) | 기준선 정확 재현(5,634,231원, 1,458건, MDD -71.52897%, Sharpe -0.020405) | RSI(2) **SIGNAL_NO_INFO** 유지 | 동일 | WFA/파라미터/MC-D, 실전 비용 | 기준선·R1 증거 보존, 반복 실행 없음 |

### 중복 연구 제외 대상
- RSI(2) 및 `vb`/`vb_daily`/`trend_follow` 재검증, 파라미터 재최적화 (이미 NO_INFO/NEGATIVE_INFO)
- OMR 5일 -10% 반전 + breadth 게이트 및 WATCH 100 백캐스트 (선택편향·비용 초과로 탈락)
- kr-quant-engine ETF 60/120 모멘텀·MA120/기울기20·정적 16 ETF 조합 (ETF 도메인, 이미 검증 완료)
- 월말 ADV top-n 유니버스, `same_month` 스냅샷, 트레일링 스톱/하드캡/목표비중 리밸런싱 (룩어헤드·OOS 열위)
- FDR 폴백(`c72e53b`), 데이터 재수집, Quantum2 변경

## 2. 신규 후보 및 선정 근거 (최대 3개)

세 프로젝트 모두 **개별 주식 횡단면 모멘텀 / 시장베타 제거 잔차 모멘텀은 미검증**임을 확인. RSI(2)·OMR은 단기 반전 계열로 정보력 부재가 이미 확정되어, 방향이 다른 중기 횡단면 계열 3개를 선정했다.

| 후보 | 경제적 가설 | 기존 전략과 차별점 | 데이터·PIT 정합 | 신호 시점 → 체결 시점 | 저비용 정보력 검증 |
|---|---|---|---|---|---|
| **CSM** (12-1 횡단면 모멘텀) | 중기 정보 확산 지연(underreaction)에 따른 수익 지속성 | RSI(2)/OMR의 단기 반전과 반대 방향; kr-quant-engine의 시계열 ETF z-score와 달리 개별종목 횡단면 순위 | `close[T-21]/close[T-252]-1`, T 이하 종가만 사용, M-1 스냅샷 | T=M-1 마지막 거래일 → M 첫 거래일 `next_open`, 1개월 보유 후 M+1 첫 거래일 `next_open` | 월별 Spearman IC + NW t + 상위10 순수익 vs 무작위10 순열(200회) |
| **RMOM** (잔차 모멘텀) | 시장 공통 충격을 제거한 개별종목 특유 추세가 지속되며 시장 하락 노출이 낮음 | CSM과 달리 시장 베타 회귀 잔차; 어느 프로젝트에서도 미검증 | 동일 12-1 구간 231일 로그수익을 전종목 균등가중 시장수익(T 이하)에 회귀, 잔차 누적합 | 동일 | 동일 |
| **RCS** (레짐 조건부 CSM) | 추세장에서만 횡단면 모멘텀의 위험조정 정보가 유효 | kr-quant-engine의 MA120 게이팅을 개별종목 CSM에 이식해 독립 검증 | 시장 균등가중 지수 > 120일 MA(T 기준), risk-off 시 현금 | 동일 | 동일(단, risk-on 월만 IC 산출, portfolio는 risk-off 월 0 수익) |

- 공통 제약: 기존 250종목/월, `prev_month`, `next_open`, 실전 비용(왕복 ≈ 0.63%), 거래량 0 진입일 제외, 가용기간 체크.
- 다중검정·과최적화 방지: **파라미터 그리드 없음**(12-1/231일, TOP10, MA120 모두 사전 고정), 후보 3개·단일 IS 게이트, Bonferroni 관점에서 α=0.05/3≈0.0167보다 보수적이지 않은 단일 사전 기준을 사용하되 **최종 OOS는 IS 통과 후보에만 1회**, 실패 시 정밀 WFA/MC/최적화 승격 금지.

## 3. 사전 확정 검증 기준 (`PREREGISTRATION.md`, 결과 계산 전 작성)

- IS: `201602~202212`, 최종 OOS: `202301~202608` (M+1 `next_open` 확보를 위해 202609 제외)
- IS PASS: `IC_mean ≥ 0.02` **AND** `NW t(lag2) ≥ 2.0` **AND** `IC>0 월 ≥ 60%` **AND** `상위10 월평균 순수익 > 0` **AND** `순열 일측 p < 0.05`
- OOS PASS(1회): `IC_mean > 0` **AND** `상위10 월평균 순수익 > 0` **AND** `순열 일측 p < 0.05`

## 4. MVP 구현 및 IS 검증 결과 (71개월, 201602~202212)

구현: `backtest/research_r2/signals.py`, `backtest/research_r2/run_signal_info_test.py` (`validation_common.load_all()` 재사용, 신규 외부 의존성 없음)

| 후보 | IC 평균 | NW t | IC>0 비율 | 상위10 월평균 순수익 | 무작위10 평균 | 순열 p | IS 판정 |
|---|---:|---:|---:|---:|---:|---:|:---:|
| CSM | -0.01889 | -1.0147 | 47.89% | -3.2156% | -1.6485% | 1.00000 | **FAIL** |
| RMOM | +0.02215 | +2.9076 | 59.15% | -1.7307% | -1.6485% | 0.51741 | **FAIL** |
| RCS | -0.05699 | -1.8318 | 30.77% (26개월) | -0.9087% | -0.3125% | 0.89552 | **FAIL** |

- RMOM은 IC 평균 +0.0222, NW t=2.91로 약한 통계적 양수 신호를 보였으나, `IC>0 비율 59.15% < 60%`, 상위10 순수익 -1.73%/월(무작위 -1.65%와 차이 없음, p=0.517)로 **경제적 정보력 미확인**.
- CSM·RCS는 IC 자체가 음수로 방향 가설이 기각됨. RCS의 risk-on 비율은 26/71개월(36.6%).
- PIT 정합 점검: 신호일 20170228 → 진입 20170302 → 청산 20170403, 비용차 `fwd_gross - fwd_net = 0.006299`(≈0.63%), 회귀 윈도우 231=231일, CSM/RMOM 상관 -0.0514.

### 후보별 PASS/FAIL 및 정밀 검증 진입 여부
| 후보 | IS | 최종 OOS | 정밀 WFA·MC·파라미터 최적화 승격 |
|---|---|---|---|
| CSM | FAIL | 미실행(사전 규칙) | **불가** |
| RMOM | FAIL | 미실행(사전 규칙) | **불가** |
| RCS | FAIL | 미실행(사전 규칙) | **불가** |

사전 확정 규칙에 따라 **최종 OOS 구간은 1회도 탐색하지 않았고**, 정밀 WFA·Monte Carlo·파라미터 최적화로 승격하지 않았습니다.

## 5. 실행 시간 및 최대 RSS

| 실행 | 시간(real) | 최대 RSS |
|---|---:|---:|
| IS 정보력 검증 (3후보, 200 순열) | 4.99 s | 2,254,962,688 B (≈2.10 GiB) |
| PIT 정합 점검 (2회) | ≈2.0 s each | ≈2.2 GiB |

## 6. 변경 파일, Git 상태 및 잔여 과제

- 신규 파일(미커밋, `research/mac-r1` @ `d4a1556`):
  - `backtest/research_r2/__init__.py`
  - `backtest/research_r2/signals.py`
  - `backtest/research_r2/run_signal_info_test.py`
  - `backtest/reports/20261230_r2_signal_info/PREREGISTRATION.md`
  - `backtest/reports/20261230_r2_signal_info/signal_info_is.json`
  - `backtest/reports/20261230_r2_signal_info/REPORT.md`
- 기존 R1 증거(`backtest/evidence/r1_baseline_quantum2/`)·기준선 산출물·`poetry.lock`·`pyproject.toml` 무변경. Push/PR 없음.
- 잔여 과제: RSI(2)·12-1 횡단면/잔차 모멘텀·레짐 조건부 모멘텀 계열은 정보력 미확인으로 종결. 후속 연구(R3)는 **거래비용 0.63%를 상회하는 새로운 신호 패밀리**(예: 저회전 이벤트/펀더멘털·수급 기반, 또는 비용 구조 자체의 개선)를 사전 기준 확정 후 별도 검증해야 함. 최종 OOS(202301~202608)는 아직 미사용 상태로 보존됨.
