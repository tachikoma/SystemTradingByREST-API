"""주문 의도 원장 (order intent ledger).

주문 POST 직전에 fsync 로 영속 기록(JSONL append-only)하여, 응답 유실·타임아웃·크래시로
"브로커에 주문이 접수됐는지 알 수 없는" 상태를 재시작 이후에도 보존한다.

상태 전이 (이벤트 로그의 마지막 이벤트가 현재 상태):
    INTENT ──► CONFIRMED  (유효 주문번호 수신, 또는 브로커 주문 내역에서 유일·명확한 증거 확보)
           ├─► REJECTED   (브로커의 명시적 거절 확정)
           └─► UNCERTAIN  (결과를 알 수 없음)
    UNCERTAIN ──► CONFIRMED  (브로커 주문 내역의 유일·명확한 증거가 있을 때만)

INTENT / UNCERTAIN 상태의 종목은 "latch" 되어 매수·매도 모두 차단된다. latch 를 해제하는
수동 경로(CLEARED 등)는 존재하지 않는다 (권한·주문 대조 계약 확정 후 별도 구현).
다른 boot 의 INTENT 잔류(= 이전 기동/다른 프로세스의 POST 전·중)는 읽을 때 UNCERTAIN 으로 간주한다.

안전 계약 (fail-closed):
  * 전체 bytes 쓰기 + 파일 fsync + 디렉터리 fsync 가 모두 성공해야만 begin_intent 가 반환한다.
  * 원장 파일 전체를 엄격하게 재생한다. 해석 불가 줄·알 수 없는 schema/이벤트·불법 전이·
    개행 없는 끝줄·계좌/모드 identity 불일치가 하나라도 있으면 원장 전체가 "손상" 상태가 되어
    모든 종목의 신규 주문이 차단된다 (손상 레코드를 무시하고 진행하지 않는다).
  * 프로세스 간 flock 아래에서 [최신 원장 재조회 → 차단 검사 → INTENT 기록·fsync] 를 원자적으로 수행한다.
  * 원장 파일 첫 레코드(HEADER)에 계좌·모드 identity 를 묶는다. identity 가 다르면 손상과 동일하게 차단한다.

원장에는 인증정보(토큰/키)를 기록하지 않는다 (identity 는 단방향 해시 지문).
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

from util.logging_config import get_logger
from util.time_helper import get_korea_time

logger = get_logger(__name__)

SCHEMA_VERSION = 1

HEADER = 'HEADER'
INTENT = 'INTENT'
CONFIRMED = 'CONFIRMED'
REJECTED = 'REJECTED'
UNCERTAIN = 'UNCERTAIN'

LATCH_STATES = frozenset({INTENT, UNCERTAIN})
TERMINAL_STATES = frozenset({CONFIRMED, REJECTED})
_KNOWN_EVENTS = frozenset({HEADER, INTENT, CONFIRMED, REJECTED, UNCERTAIN})
# 허용되는 전이 (raw 상태 기준)
_ALLOWED = {
    INTENT: frozenset({CONFIRMED, REJECTED, UNCERTAIN}),
    UNCERTAIN: frozenset({CONFIRMED}),
}

DEFAULT_FILENAME = 'order_intents.jsonl'
LOCK_TIMEOUT_SEC = 10.0
_MSG_MAX = 200
CORRUPT_BLOCKER_ID = 'LEDGER_CORRUPT'


class LedgerWriteError(RuntimeError):
    """원장에 영속 기록하지 못함 (이 경우 주문을 전송해서는 안 된다)."""


class LedgerCorruptError(LedgerWriteError):
    """원장이 손상/불일치 상태 → 모든 주문 차단."""


def default_ledger_dir() -> Path:
    env = os.environ.get('ORDER_LEDGER_DIR')
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / 'run'


def normalize_code(code) -> str:
    return str(code or '').strip().lstrip('A')


def make_identity(mode: str, appkey: str) -> str:
    """계좌·모드 identity. appkey 는 단방향 해시 지문으로만 남긴다 (키 자체는 기록하지 않음)."""
    fp = hashlib.sha256(('kiwoom-order-ledger|' + str(appkey or '')).encode('utf-8')).hexdigest()[:16]
    return f'{mode}:{fp}'


def _slug(identity: str) -> str:
    return ''.join(ch if ch.isalnum() else '_' for ch in identity)


class OrderLedger:
    def __init__(self, directory=None, filename: Optional[str] = None, boot_id: Optional[str] = None,
                 identity: Optional[str] = None):
        self.dir = Path(directory) if directory else default_ledger_dir()
        self.identity = str(identity) if identity else 'unbound'
        if filename is None:
            filename = DEFAULT_FILENAME if not identity else f'order_intents.{_slug(self.identity)}.jsonl'
        self.path = self.dir / filename
        self.lock_path = self.dir / (filename + '.lock')
        self.boot_id = boot_id or uuid.uuid4().hex[:12]
        self._lock = threading.RLock()
        self._intents: Dict[str, dict] = {}
        self._corrupt: Optional[str] = None     # 파일 재생 결과 손상 사유
        self._poisoned: Optional[str] = None    # 이 프로세스의 쓰기 실패로 상태를 믿을 수 없음 (sticky)
        try:
            with self._flocked(exclusive=False):
                self._load_locked()
        except LedgerWriteError as e:
            self._corrupt = str(e)
            logger.error('주문 원장 초기 로드 실패 → 주문 차단: %s', e)

    # --------------------------------------------------------------- state
    @property
    def corrupt_reason(self) -> Optional[str]:
        return self._corrupt or self._poisoned

    def _fail_if_unusable(self):
        reason = self._poisoned or self._corrupt
        if reason:
            raise LedgerCorruptError(f'주문 원장 사용 불가(주문 차단): {reason}')

    # ---------------------------------------------------------------- lock
    @contextmanager
    def _flocked(self, exclusive: bool):
        """스레드 RLock + 프로세스 간 flock. 별도 fd 를 쓰므로 같은 프로세스의 다른 객체와도 직렬화된다."""
        with self._lock:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as e:
                raise LedgerWriteError(f'주문 원장 잠금 파일을 열 수 없음: {e}') from e
            try:
                op = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
                deadline = time.monotonic() + LOCK_TIMEOUT_SEC
                while True:
                    try:
                        fcntl.flock(fd, op)
                        break
                    except OSError as e:
                        if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                            raise LedgerWriteError(f'주문 원장 flock 실패: {e}') from e
                        if time.monotonic() >= deadline:
                            raise LedgerWriteError('주문 원장 flock 대기 시간 초과') from e
                        time.sleep(0.01)
                yield
            finally:
                try:
                    os.close(fd)     # close 가 flock 해제
                except OSError:
                    pass

    # ------------------------------------------------------------------ io
    def _append_locked(self, records: List[dict]) -> None:
        """레코드들을 한 번에 append → 전체 bytes 쓰기 완료 → fsync → dir fsync. 하나라도 실패하면 예외.

        flock(exclusive) 을 보유한 상태에서만 호출한다.
        """
        data = b''.join((json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                        for r in records)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        except OSError as e:
            raise LedgerWriteError(f'주문 원장 기록 실패(open): {e}') from e
        try:
            try:
                pre_size = os.fstat(fd).st_size
            except OSError as e:
                raise LedgerWriteError(f'주문 원장 기록 실패(fstat): {e}') from e
            written = 0
            try:
                while written < len(data):
                    n = os.write(fd, data[written:])
                    if not n or n < 0:
                        raise OSError(errno.EIO, 'zero-length write')
                    written += n
            except OSError as e:
                # 일부만 기록됐다면 되돌린다. 되돌리지 못하면 파일에 반쪽 레코드가 남으므로 이후 모든 주문 차단.
                if written > 0:
                    try:
                        os.ftruncate(fd, pre_size)
                        os.fsync(fd)
                    except OSError as e2:
                        self._poisoned = f'원장 부분 기록 복구 실패: {e2}'
                raise LedgerWriteError(f'주문 원장 기록 실패(write {written}/{len(data)}B): {e}') from e
            try:
                os.fsync(fd)
            except OSError as e:
                self._poisoned = f'원장 fsync 실패: {e}'
                raise LedgerWriteError(f'주문 원장 기록 실패(fsync): {e}') from e
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            dfd = os.open(str(self.dir), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as e:
            self._poisoned = f'원장 디렉터리 fsync 실패: {e}'
            raise LedgerWriteError(f'주문 원장 기록 실패(dir fsync): {e}') from e

    # --------------------------------------------------------------- replay
    def _load_locked(self) -> None:
        """파일 전체를 엄격 재생. 어떤 이상이든 _corrupt 를 세팅하고 상태를 비운다 (무시하고 진행하지 않음)."""
        self._intents = {}
        self._corrupt = None
        try:
            raw = self.path.read_bytes() if self.path.exists() else b''
        except OSError as e:
            self._corrupt = f'원장 읽기 실패: {e}'
            return
        if not raw:
            return
        if not raw.endswith(b'\n'):
            self._corrupt = '원장 끝줄이 개행으로 끝나지 않음(부분 기록/손상)'
            return
        intents: Dict[str, dict] = {}
        header_seen = False
        for n, line in enumerate(raw.split(b'\n')[:-1], 1):
            try:
                rec = json.loads(line.decode('utf-8'))
                if not isinstance(rec, dict):
                    raise ValueError('record is not an object')
                if (n == 1) != (rec.get('event') == HEADER):
                    raise ValueError('HEADER 는 첫 레코드에 정확히 한 번만 있어야 함')
                header_seen = header_seen or n == 1
                self._apply_strict(rec, intents)
            except Exception as e:
                self._corrupt = f'원장 {n}번째 줄 손상/불법: {type(e).__name__}: {str(e)[:120]}'
                return
        if not header_seen:
            self._corrupt = '원장 HEADER 없음'
            return
        # 다른 boot 의 INTENT 잔류 = POST 전·중 사망 또는 다른 프로세스의 진행 중 주문 → 읽을 때 UNCERTAIN 으로 간주
        for it in intents.values():
            if it['raw_state'] == INTENT and it.get('boot_id') != self.boot_id:
                it['state'] = UNCERTAIN
                it['reason'] = 'RECOVERED_INTENT_AFTER_RESTART'
        self._intents = intents

    def _apply_strict(self, rec: dict, intents: Dict[str, dict]) -> None:
        if rec.get('v') != SCHEMA_VERSION:
            raise ValueError(f"알 수 없는 schema v={rec.get('v')!r}")
        ev = rec.get('event')
        if ev not in _KNOWN_EVENTS:
            raise ValueError(f'알 수 없는 이벤트 {ev!r}')
        if ev == HEADER:
            if rec.get('identity') != self.identity:
                raise ValueError(f"계좌/모드 identity 불일치(file={rec.get('identity')!r}, expected={self.identity!r})")
            return
        iid = rec.get('intent_id')
        if not isinstance(iid, str) or not iid:
            raise ValueError('intent_id 없음')
        if ev == INTENT:
            if iid in intents:
                raise ValueError('intent_id 중복')
            code, side, qty = rec.get('code'), rec.get('side'), rec.get('qty')
            if not (isinstance(code, str) and code and side in ('BUY', 'SELL')
                    and isinstance(qty, int) and not isinstance(qty, bool) and qty > 0
                    and isinstance(rec.get('boot_id'), str) and isinstance(rec.get('ts'), str)):
                raise ValueError('INTENT 필수 필드 누락/형식 오류')
            it = {k: rec.get(k) for k in ('intent_id', 'boot_id', 'ts', 'code', 'side', 'qty', 'price',
                                           'classification', 'prior_qty', 'api_id')}
            it['state'] = it['raw_state'] = INTENT
            it['history'] = [(ev, rec.get('ts'))]
            intents[iid] = it
            return
        it = intents.get(iid)
        if it is None:
            raise ValueError('알 수 없는 intent 에 대한 전이')
        if ev not in _ALLOWED.get(it['raw_state'], frozenset()):
            raise ValueError(f"불법 전이 {it['raw_state']}→{ev}")
        it['state'] = it['raw_state'] = ev
        it['history'].append((ev, rec.get('ts')))
        for k in ('order_no', 'reason', 'source', 'return_code', 'return_msg'):
            if k in rec:
                it[k] = rec[k]

    def _refresh_exclusive(self):
        """flock(exclusive) 보유 중: 최신 원장 재조회."""
        self._load_locked()

    def _header(self) -> dict:
        return {'v': SCHEMA_VERSION, 'event': HEADER, 'identity': self.identity,
                'ts': get_korea_time().isoformat()}

    def _write_locked(self, records: List[dict]) -> None:
        """필요 시 HEADER 를 앞에 붙여 append."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            records = [self._header()] + records
        self._append_locked(records)

    # ------------------------------------------------------------------ api
    def begin_intent(self, code, side: str, qty, price, classification: str,
                     prior_qty: Optional[int], api_id: str):
        """POST 직전 호출. (intent_id, None) 또는 (None, blocking_intent) 를 반환.

        flock 아래에서 최신 원장 재조회 → (손상/불일치면 LedgerCorruptError) → 차단 검사 → INTENT 기록+fsync 를
        원자적으로 수행한다. 기록 실패·손상 시 LedgerWriteError — 호출자는 주문을 전송하면 안 된다.
        """
        code = normalize_code(code)
        with self._flocked(exclusive=True):
            self._fail_if_unusable_after_reload()
            blocker = self._blocking(code)
            if blocker:
                return None, dict(blocker)
            iid = uuid.uuid4().hex[:12]
            rec = {'v': SCHEMA_VERSION, 'event': INTENT, 'intent_id': iid, 'boot_id': self.boot_id,
                   'ts': get_korea_time().isoformat(), 'code': code, 'side': side,
                   'qty': int(qty), 'price': price, 'classification': classification,
                   'prior_qty': prior_qty, 'api_id': api_id}
            self._write_locked([rec])        # 전체 write + fsync 완료 후에만 반환 → 이후에 POST
            self._load_locked()
            if self._corrupt or iid not in self._intents:
                raise LedgerCorruptError(f'INTENT 기록 후 재검증 실패: {self._corrupt or "intent 누락"}')
            return iid, None

    def _fail_if_unusable_after_reload(self):
        self._refresh_exclusive()
        self._fail_if_unusable()

    def _blocking(self, code: str) -> Optional[dict]:
        for it in self._intents.values():
            if it['code'] == code and it['state'] in LATCH_STATES:
                return it
        return None

    def _corrupt_blocker(self, code: str = '') -> dict:
        return {'intent_id': CORRUPT_BLOCKER_ID, 'code': code, 'state': UNCERTAIN,
                'reason': self.corrupt_reason}

    def _read_view(self):
        """읽기 전용 조회용 최신화. 실패하면 손상으로 간주(차단 유지)."""
        try:
            with self._flocked(exclusive=False):
                self._load_locked()
        except LedgerWriteError as e:
            self._corrupt = str(e)

    def blocking_intent(self, code) -> Optional[dict]:
        self._read_view()
        if self.corrupt_reason:
            return self._corrupt_blocker(normalize_code(code))
        b = self._blocking(normalize_code(code))
        return dict(b) if b else None

    def _transition(self, iid: str, state: str, **fields) -> bool:
        """flock 아래 최신 상태를 재조회한 뒤 전이 가능할 때만 기록. 실패/불가면 False."""
        with self._flocked(exclusive=True):
            try:
                self._fail_if_unusable_after_reload()
            except LedgerCorruptError as e:
                logger.error('%s (intent=%s, state=%s)', e, iid, state)
                return False
            it = self._intents.get(iid)
            if not it or state not in _ALLOWED.get(it['raw_state'], frozenset()):
                return False
            rec = {'v': SCHEMA_VERSION, 'event': state, 'intent_id': iid,
                   'ts': get_korea_time().isoformat(), **fields}
            try:
                self._write_locked([rec])
            except LedgerWriteError as e:
                # 기록 실패여도 파일 상의 INTENT/UNCERTAIN 은 그대로 latch 로 남는다 (보수적).
                logger.error('%s (intent=%s, state=%s)', e, iid, state)
                return False
            self._load_locked()
            return True

    def mark_confirmed(self, iid: str, order_no: str = '', source: str = 'broker') -> bool:
        return self._transition(iid, CONFIRMED, order_no=order_no, source=source)

    def mark_rejected(self, iid: str, return_code=None, return_msg: str = '', reason: str = '') -> bool:
        return self._transition(iid, REJECTED, return_code=str(return_code),
                                return_msg=(return_msg or '')[:_MSG_MAX], reason=reason)

    def mark_uncertain(self, iid: str, reason: str) -> bool:
        """기록에 실패해도 파일의 INTENT 가 그대로 latch 로 남으므로 안전하다 (재기동 시 UNCERTAIN 간주)."""
        return self._transition(iid, UNCERTAIN, reason=reason)

    def get(self, iid: str) -> Optional[dict]:
        self._read_view()
        it = self._intents.get(iid)
        return dict(it) if it else None

    def latched(self) -> List[dict]:
        self._read_view()
        out = [dict(i) for i in self._intents.values() if i['state'] in LATCH_STATES]
        if self.corrupt_reason:
            out.append(self._corrupt_blocker())
        return out

    def claimed_order_nos(self) -> set:
        """이미 다른 intent 에 귀속된 주문번호 (중복 귀속 방지)."""
        self._read_view()
        return {i.get('order_no') for i in self._intents.values()
                if i['state'] == CONFIRMED and i.get('order_no')}
