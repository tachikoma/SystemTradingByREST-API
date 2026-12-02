# F14 주문 재시도 안전성 — 수용 기준 ↔ 구현 ↔ 테스트 대조

대상 브랜치: `fix/order-retry-safety` (Draft PR #7). 합성 값·로컬 mock 서버만 사용하며 실제 주문·실전 모드는 없다.
테스트 파일: `tests/test_order_retry_safety.py` (함수명으로 참조).

> 출처 주의: 최초 F14 수용 기준 원문은 이 저장소에 없다. 아래 기준은 (1) 1·2차 커밋 메시지, (2) 2차 delta 지시문,
> (3) 기존 테스트가 검증하던 계약에서 복원한 것이다. 원문과 대조가 필요하면 이 표의 "기준" 열을 기준으로 검토할 것.

## A. 전송 안전 (1차)
| 기준 | 구현 | 테스트 |
|---|---|---|
| 주문 POST 는 재시도·redirect 없이 정확히 1회 | `_build_order_session` (Retry total=0), `_request` `allow_redirects=False`, 8005 재인증 후에도 재전송 안 함 | `test_order_session_has_no_retry_and_is_separate`, `test_order_api_ids_use_order_session_only`, `test_token_invalid_8005_never_resends`, `test_uncertain_modes_single_send_and_latch[*]` |
| 응답 불명(5xx/타임아웃/리셋/3xx/본문없음/429/return_code=5/코드누락) = UNCERTAIN | `classify_order_outcome` | `test_classify[*]` |
| 확정은 HTTP 200 + 명시적 return_code=0 + 유효 ord_no 만 | 동일 | `test_classify[*]`, `test_success_path` |
| 불확실 상태에서 반복 호출 시 HTTP 0건 | `begin_intent` latch 검사 후 전송 안 함 | `test_repeated_calls_while_uncertain_send_zero_http` |
| 해제 경로 없음 | `clear_uncertain`·승인 경로 제거 | `test_no_clear_uncertain_surface_anywhere`, `test_no_message_can_release_latch` |

## B. 원장 내구성·fail-closed (1·2차)
| 기준 | 구현 | 테스트 |
|---|---|---|
| fsync(파일+디렉터리) 성공 후에만 전송 | `_append_locked` | `test_fsync_failure_blocks_send_and_poisons`, `test_dir_fsync_failure_blocks_send`, `test_ledger_write_failure_blocks_send` |
| 부분 기록 되돌림, 불가 시 sticky 차단 | `_append_locked` ftruncate / `_poisoned` | `test_short_write_*`, `test_zero_length_write_is_failure`, `test_e2e_disk_full_after_bind_is_rolled_back_and_sends_nothing` |
| 손상(해석불가·schema·전이·개행)은 전체 차단 | `_load_locked`/`_apply_strict` | `test_corrupt_ledger_blocks_all_orders_after_restart[*]` (의미 계층; 체크섬은 유효하게 재봉인해 독립 검증) |
| 프로세스 간 직렬화 | `flock` + 재조회 후 차단 검사 | `test_multi_process_concurrent_orders_single_post`, `test_e2e_multi_process_concurrent_after_key_rotation_single_post`, `test_flock_timeout_fails_closed` |
| 크래시 후 재기동 시 INTENT 잔류 = UNCERTAIN | 다른 boot 의 INTENT → UNCERTAIN 간주 | `test_crash_after_intent_before_response`, `test_restart_preserves_latch_and_sends_nothing`, `test_e2e_crash_after_send_then_restart_with_rotated_key_same_account` |
| 브로커 접수 성공·로컬 확정 기록 실패를 구분, 차단 유지 | `send_order` 의 `mark_confirmed` 반환값 처리, `ledger_confirm_failed`·알림 | `test_broker_accepted_but_local_confirm_write_failed_is_distinguished_and_blocks` |

## C. 2차 delta — P1
| 기준 | 구현 | 테스트 |
|---|---|---|
| **P1-1** 원장 identity 가 API 키와 독립 (모드+계좌) | 원장 파일은 모드별(`order_intents.<mode>.jsonl`), BIND 레코드(account_id/credential_id = HMAC(host salt)) | `test_kiwoom_ledger_is_per_mode_not_per_key`, `test_mode_files_isolated_and_mode_mismatch_blocks` |
| `util/host_salt.py` 수명·부재 fail-closed | 원장이 있는데 salt 없음/형식·권한 불량 → 차단, 재생성 금지, HEADER `salt_id` 로 교체 탐지 | `test_host_salt_*`, `test_replaced_salt_is_detected_by_header_salt_id` |
| 키 교체해도 UNCERTAIN 유지, 추가 POST 0건 | 계좌 동일 확인 시 같은 원장·BIND 추가 | `test_key_rotation_same_account_keeps_uncertain_and_zero_post`, `test_e2e_crash_after_send_then_restart_with_rotated_key_same_account` |
| 계좌 identity 미확보 + unresolved 시 새 credential 주문 차단(보수 경로) | `_binding_decision` → `LedgerIdentityError` → `ORDER_BLOCKED_IDENTITY` | `test_key_rotation_unknown_account_with_unresolved_blocks_everything`, `test_key_rotation_other_account_with_unresolved_blocks`, `test_rotated_key_after_crash_restart_keeps_blocking` |
| 다른 계좌의 증거로 오확정 금지 | `reconcile` 이 `check_binding` 실패 시 INCONCLUSIVE | `test_reconcile_refuses_evidence_when_account_unverified` |
| 기존(v1/타 identity) 원장 미확정 유실·우회 금지 | `_foreign_blockers`: 같은 디렉터리의 다른 원장에 미종결/해석불가가 있으면 전체 차단, 파일은 수정하지 않음 | `test_legacy_or_foreign_unresolved_ledger_blocks_new_ledger_without_loss`, `test_legacy_terminal_only_and_other_mode_do_not_block` |
| **P1-2** seq·체크섬 생성·검증 | 레코드마다 `seq`(연속) + `ck`(HMAC 체인), 재생 시 검증 | `test_records_carry_contiguous_seq_and_chained_ck`, `test_content_tamper_missing_or_reordered_records_block_everything[*]`, `test_seq_layer_detects_gap_even_when_checksums_are_valid[*]`, `test_tamper_detected_while_running` |
| 온전한 파일 전체 롤백은 검출한다고 주장하지 않음 | 모듈 docstring·host_salt 에 한계 명시 | `test_limits_documented_tail_truncation_and_full_rollback_are_not_detected` |
| **P1-3** 증거 조회 완전성 확인 후에만 자동 종결 | `get_executions_for_code(status=)` 완전성 플래그 + 미체결 `order_sync_ok`; 하나라도 불완전하면(같은 종목 peer 포함) INCONCLUSIVE | `test_single_open_candidate_with_failed_execution_query_is_inconclusive`, `test_single_execution_candidate_with_failed_open_order_query_is_inconclusive`, `test_second_candidate_hidden_by_failed_query_cannot_close_latch`, `test_get_executions_for_code_completeness_flag`, `test_reconcile_inconclusive_when_query_failed` |

## D. 2차 delta — P2 (L5 규칙 등)
| 기준 | 구현 | 테스트 |
|---|---|---|
| 시각창 -2/+120초 | `ORDER_MATCH_SKEW_SEC=2`, `ORDER_MATCH_WINDOW_SEC=120`, 날짜 필수 | `test_l5_time_window_boundaries[*]` |
| 주문 구분 정확 일치 | `_side_label_matches` (부호·공백 제거 후 `매수/현금매수`·`매도/현금매도` 완전 일치) | `test_l5_side_label_must_match_exactly_open_orders[*]`, `test_reconcile_execution_mismatch_keeps_latch[*]` |
| 지정가 체결은 원 주문가격 기준 | 체결 행 `주문단가`(ord_uv) 와 정확 비교, 체결단가 미사용 | `test_l5_limit_execution_uses_original_order_price_not_fill_price`, `test_reconcile_unique_execution_confirms_even_with_different_fill_price` |
| 필드 부족 시 자동 종결 금지 | 주문번호·구분·수량·가격·시각·날짜 중 하나라도 없으면 불일치 | `test_l5_limit_execution_without_order_price_field_is_never_auto_closed`, `test_l5_missing_open_order_fields_never_auto_close[*]` |
| 수동주문 동일 조건 | 창 밖/다른 구분 → 유지, 창 안 동일 조건 2건 → AMBIGUOUS | `test_manual_order_same_conditions_but_outside_window_or_other_side_keeps_latch`, `test_manual_order_identical_in_window_next_to_bot_order_is_ambiguous` |
| redirect 301/302/303/307/308 × origin 변형/downgrade/loop/없음 | 따라가지 않음, 3xx 는 body/headers 를 반환·로그하지 않음 | `test_redirect_matrix_single_post_no_follow_no_raw_logging[*]` (35 케이스, Location/body/headers 원문이 로그·반환값·알림·원장에 없음을 검증) |
| 잔고 변동만으로 확정 금지 | 잔고 증감은 증거로 쓰지 않음 | `test_balance_change_alone_never_confirms`, `test_e2e_manual_balance_change_does_not_confirm_after_key_rotation` |
| 복수 후보 | 후보 복수/공유 = AMBIGUOUS | `test_reconcile_multiple_candidates_keeps_latch`, `test_reconcile_candidate_shared_by_two_intents_is_ambiguous` |

## E. 알려진 한계 (잔여 리스크)
1. **계좌번호 조회 API(`ka00001`) 응답 필드(`acctNo`)는 가정이다.** 이 저장소의 docs 에 명세가 없고 실서버로 검증하지 않았다. 조회가 안 되면
   보수 경로(키 교체 + 미종결 시 전체 차단)로 동작하므로 안전 방향으로 실패하지만, 키 교체 후 미종결이 있으면 계좌를 확인할 수 있을 때까지 주문이 막힌다.
2. **수동 주문이 봇 주문과 모든 비교 필드(종목·구분·수량·원 주문가격·-2/+120초 창)가 같고 후보가 그 하나뿐이면 구분할 수 없다.** 채널 구분(`comm_ord_tp` 통신구분)
   같은 추가 증거는 값 목록이 확인되지 않아 사용하지 않았다.
3. 체결내역(kt00007) 응답에 주문일자 필드가 없어, 체결일자는 요청한 `ord_dt` 필터를 신뢰한다.
4. 꼬리 절단과 원장+salt 디렉터리 전체 롤백은 탐지하지 못한다 (테스트로 한계를 명시).
5. 구 v1 원장이 미종결 상태로 남아 있으면 새 원장 주문은 계속 차단된다. 해제 경로가 없으므로 구 원장을 처리하는 절차는 별도 합의가 필요하다.
6. 기존 `get_executions_for_code` 의 페이징 루프는 첫 페이지 뒤 항상 한 번 더 조회하는 기존 동작이 있다 (중복 행은 주문번호로 합쳐짐). 동작은 바꾸지 않았다.
