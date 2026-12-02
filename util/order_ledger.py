"""주문 의도 원장 (order intent ledger).

주문 POST 직전에 fsync 로 영속 기록(JSONL append-only)하여, 응답 유실·타임아웃·크래시로
"브로커에 주문이 접수됐는지 알 수 없는" 상태를 재시작 이후에도 보존한다.

상태 전이 (이벤트 로그의 마지막 이벤트가 현재 상태):
    INTENT ──► CONFIRMED  (주문번호 수신, 또는 브로커 대조에서 발견)
           ├─► REJECTED   (브로커의 명시적 거절 / 전송되지 않음 확정)
           ├─► UNCERTAIN  (5xx·타임아웃·리셋·본문없음·파싱불가·예외·3xx, 또는 이전 기동의 INTENT 잔류)
           └─► CLEARED    (운영자가 /clear_uncertain 으로 명시 해제)
    UNCERTAIN ──► CONFIRMED | CLEARED

INTENT / UNCERTAIN 상태의 종목은 "latch" 되어 매수·매도 모두 차단된다.
latch 는 매 기동 시 원장 재생(replay)으로 재구성되므로 크래시 이후에도 유지된다.

원장에는 인증정보(토큰/키)를 기록하지 않는다.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from util.logging_config import get_logger
from util.time_helper import get_korea_time

logger = get_logger(__name__)

INTENT = 'INTENT'
CONFIRMED = 'CONFIRMED'
REJECTED = 'REJECTED'
UNCERTAIN = 'UNCERTAIN'
CLEARED = 'CLEARED'

LATCH_STATES = frozenset({INTENT, UNCERTAIN})
TERMINAL_STATES = frozenset({CONFIRMED, REJECTED, CLEARED})

DEFAULT_FILENAME = 'order_intents.jsonl'
_MSG_MAX = 200


class LedgerWriteError(RuntimeError):
    """원장에 영속 기록하지 못함 (이 경우 주문을 전송해서는 안 된다)."""


def default_ledger_dir() -> Path:
    env = os.environ.get('ORDER_LEDGER_DIR')
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / 'run'


def normalize_code(code) -> str:
    return str(code or '').strip().lstrip('A')


class OrderLedger:
    def __init__(self, directory=None, filename: str = DEFAULT_FILENAME, boot_id: Optional[str] = None):
        self.dir = Path(directory) if directory else default_ledger_dir()
        self.path = self.dir / filename
        self.boot_id = boot_id or uuid.uuid4().hex[:12]
        self._lock = threading.RLock()
        self._intents: Dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------------ io
    def _open_append(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        return fd

    def _append(self, record: dict) -> None:
        """한 줄을 append 하고 fsync 까지 끝낸 뒤 반환. 실패 시 LedgerWriteError."""
        line = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        try:
            fd = self._open_append()
            try:
                # 이전 기록이 개행 없이 끊겨 있으면(크래시 중 부분 기록) 새 레코드가 붙지 않도록 개행 보정
                if self._needs_leading_newline():
                    line = b'\n' + line
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
            self._fsync_dir()
        except OSError as e:
            raise LedgerWriteError(f'주문 원장 기록 실패: {e}') from e

    def _needs_leading_newline(self) -> bool:
        try:
            size = self.path.stat().st_size
            if size == 0:
                return False
            with open(self.path, 'rb') as f:
                f.seek(-1, os.SEEK_END)
                return f.read(1) != b'\n'
        except OSError:
            return False

    def _fsync_dir(self) -> None:
        try:
            dfd = os.open(str(self.dir), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass  # 디렉터리 fsync 는 best-effort

    # --------------------------------------------------------------- replay
    def _load(self) -> None:
        with self._lock:
            self._intents = {}
            if self.path.exists():
                with open(self.path, 'rb') as f:
                    for n, raw in enumerate(f, 1):
                        try:
                            rec = json.loads(raw.decode('utf-8'))
                            self._apply(rec)
                        except Exception:
                            # 크래시로 끊긴 마지막 줄 등. INTENT 가 끊겼다면 POST 는 시작 전이므로 안전.
                            logger.warning('주문 원장 %d번째 줄을 해석할 수 없어 건너뜁니다', n)
            # 이전 기동에서 INTENT 로 남은 주문 = POST 전/중 사망 → UNCERTAIN 취급
            for iid, it in list(self._intents.items()):
                if it['state'] == INTENT and it.get('boot_id') != self.boot_id:
                    self._transition(iid, UNCERTAIN, reason='RECOVERED_INTENT_AFTER_RESTART', persist_required=False)

    def _apply(self, rec: dict) -> None:
        ev = rec.get('event')
        iid = rec.get('intent_id')
        if not iid or ev not in (INTENT, CONFIRMED, REJECTED, UNCERTAIN, CLEARED):
            return
        if ev == INTENT:
            it = {k: rec.get(k) for k in ('intent_id', 'boot_id', 'ts', 'code', 'side', 'qty', 'price',
                                           'classification', 'prior_qty', 'api_id')}
            it['state'] = INTENT
            it['history'] = [(ev, rec.get('ts'))]
            self._intents[iid] = it
            return
        it = self._intents.get(iid)
        if it is None:
            return
        it['state'] = ev
        it['history'].append((ev, rec.get('ts')))
        for k in ('order_no', 'reason', 'source', 'return_code', 'return_msg', 'by', 'note'):
            if k in rec:
                it[k] = rec[k]

    def _transition(self, iid: str, state: str, persist_required: bool = True, **fields) -> bool:
        """상태 전이를 기록. persist_required=False 면 기록 실패 시에도 메모리 상태는 갱신(보수적 latch 유지용)."""
        rec = {'v': 1, 'event': state, 'intent_id': iid, 'ts': get_korea_time().isoformat(), **fields}
        try:
            self._append(rec)
        except LedgerWriteError as e:
            logger.error('%s (intent=%s, state=%s)', e, iid, state)
            if persist_required:
                return False
        self._apply(rec)
        return True

    # ------------------------------------------------------------------ api
    def begin_intent(self, code, side: str, qty, price, classification: str,
                     prior_qty: Optional[int], api_id: str):
        """POST 직전 호출. (intent_id, None) 또는 (None, blocking_intent) 를 반환.

        종목이 latch 중이면 기록 없이 (None, 차단 원인 intent) 를 반환한다.
        기록 실패 시 LedgerWriteError — 호출자는 주문을 전송하면 안 된다.
        """
        code = normalize_code(code)
        with self._lock:
            blocker = self._blocking(code)
            if blocker:
                return None, dict(blocker)
            iid = uuid.uuid4().hex[:12]
            rec = {'v': 1, 'event': INTENT, 'intent_id': iid, 'boot_id': self.boot_id,
                   'ts': get_korea_time().isoformat(), 'code': code, 'side': side,
                   'qty': int(qty), 'price': price, 'classification': classification,
                   'prior_qty': prior_qty, 'api_id': api_id}
            self._append(rec)   # fsync 완료 후에만 반환 → 이후에 POST
            self._apply(rec)
            return iid, None

    def _blocking(self, code: str) -> Optional[dict]:
        for it in self._intents.values():
            if it['code'] == code and it['state'] in LATCH_STATES:
                return it
        return None

    def blocking_intent(self, code) -> Optional[dict]:
        with self._lock:
            b = self._blocking(normalize_code(code))
            return dict(b) if b else None

    def mark_confirmed(self, iid: str, order_no: str = '', source: str = 'broker') -> bool:
        with self._lock:
            it = self._intents.get(iid)
            if not it or it['state'] not in LATCH_STATES:
                return False
            return self._transition(iid, CONFIRMED, order_no=order_no, source=source)

    def mark_rejected(self, iid: str, return_code=None, return_msg: str = '', reason: str = '') -> bool:
        with self._lock:
            it = self._intents.get(iid)
            if not it or it['state'] != INTENT:
                return False
            return self._transition(iid, REJECTED, return_code=str(return_code),
                                    return_msg=(return_msg or '')[:_MSG_MAX], reason=reason)

    def mark_uncertain(self, iid: str, reason: str) -> bool:
        with self._lock:
            it = self._intents.get(iid)
            if not it or it['state'] != INTENT:
                return False
            # 기록 실패여도 메모리 상태는 INTENT 로 남아 latch 유지 → persist_required=False 로 UNCERTAIN 반영
            return self._transition(iid, UNCERTAIN, persist_required=False, reason=reason)

    def clear(self, iid: str, by: str = '', note: str = '') -> bool:
        """운영자 명시 해제. latch 상태가 아니면 False."""
        with self._lock:
            it = self._intents.get(iid)
            if not it or it['state'] not in LATCH_STATES:
                return False
            return self._transition(iid, CLEARED, by=str(by), note=note[:_MSG_MAX])

    def get(self, iid: str) -> Optional[dict]:
        with self._lock:
            it = self._intents.get(iid)
            return dict(it) if it else None

    def latched(self) -> List[dict]:
        with self._lock:
            return [dict(i) for i in self._intents.values() if i['state'] in LATCH_STATES]

    def claimed_order_nos(self) -> set:
        """이미 다른 intent 에 귀속된 주문번호 (중복 귀속 방지)."""
        with self._lock:
            return {i.get('order_no') for i in self._intents.values()
                    if i['state'] == CONFIRMED and i.get('order_no')}
