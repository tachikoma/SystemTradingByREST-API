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
    개행 없는 끝줄·seq 단절·체크섬 불일치·모드/salt 불일치가 하나라도 있으면 원장 전체가 "손상" 상태가 되어
    모든 종목의 신규 주문이 차단된다 (손상 레코드를 무시하고 진행하지 않는다).
  * 프로세스 간 flock 아래에서 [최신 원장 재조회 → 차단 검사 → INTENT 기록·fsync] 를 원자적으로 수행한다.
  * 원장 파일 첫 레코드(HEADER)에 모드·salt_id 를 묶고, BIND 레코드에 계좌/credential 식별자를 남긴다 (아래 v2 설명).

원장에는 인증정보(토큰/키)를 기록하지 않는다 (식별자는 host salt 로 키잉한 단방향 HMAC).

스키마 v2 — 무결성(seq / 체크섬):
  * 모든 레코드는 연속 ``seq``(HEADER=0, 이후 +1)와 ``ck``(HMAC-SHA256(host salt, 직전 ck + "|" + 레코드 정규형))를 가진다.
    체크섬이 직전 레코드의 ck 를 포함하는 체인이므로 내용 변경(상태 변조·종목/수량 변경), 중간 레코드 유실,
    순서 변경, seq 단절은 모두 재생 시 탐지되어 원장 전체가 "손상"(전 주문 차단) 처리된다.
  * 탐지하지 못하는 것: 파일 끝부분 절단(꼬리 유실)과 원장+salt 디렉터리 전체의 과거 시점 롤백.
    seq/체크섬만으로는 온전한 파일 전체 롤백을 검출할 수 없다.

스키마 v2 — 계좌·모드 identity (API 키와 독립):
  * 원장 파일은 모드별 하나(order_intents.<mode>.jsonl)이며 API 키로 파일을 나누지 않는다.
  * BIND 레코드가 (account_id, credential_id) 를 기록한다. account_id = HMAC(salt, 계좌번호), credential_id = HMAC(salt, appkey).
  * 키 교체 시: 계좌가 같음이 확인되면(account_id 동일) 같은 원장을 계속 사용하므로 미종결 UNCERTAIN 이 유지된다.
    계좌를 확인하지 못했거나 계좌가 다른데 미종결(INTENT/UNCERTAIN)이 있으면 새 credential 의 주문을 전부 차단한다(보수 경로).
  * 같은 디렉터리의 다른 원장 파일(구 v1 형식·다른 identity)에 미종결/손상이 있으면 새 원장으로의 우회를 막기 위해 전부 차단한다.
"""
from __future__ import annotations

import errno
import fcntl
import hmac
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from util import host_salt
from util.logging_config import get_logger
from util.time_helper import get_korea_time

logger = get_logger(__name__)

SCHEMA_VERSION = 2

HEADER = 'HEADER'
BIND = 'BIND'
INTENT = 'INTENT'
CONFIRMED = 'CONFIRMED'
REJECTED = 'REJECTED'
UNCERTAIN = 'UNCERTAIN'

LATCH_STATES = frozenset({INTENT, UNCERTAIN})
TERMINAL_STATES = frozenset({CONFIRMED, REJECTED})
_KNOWN_EVENTS = frozenset({HEADER, BIND, INTENT, CONFIRMED, REJECTED, UNCERTAIN})
# 허용되는 전이 (raw 상태 기준)
_ALLOWED = {
    INTENT: frozenset({CONFIRMED, REJECTED, UNCERTAIN}),
    UNCERTAIN: frozenset({CONFIRMED}),
}

DEFAULT_FILENAME = 'order_intents.jsonl'
LEDGER_GLOB = 'order_intents*.jsonl'      # 이 디렉터리의 모든 원장(구 v1 포함) — 우회 방지 검사 대상
LOCK_TIMEOUT_SEC = 10.0
_MSG_MAX = 200
CORRUPT_BLOCKER_ID = 'LEDGER_CORRUPT'


class LedgerWriteError(RuntimeError):
    """원장에 영속 기록하지 못함 (이 경우 주문을 전송해서는 안 된다)."""


class LedgerCorruptError(LedgerWriteError):
    """원장이 손상/불일치 상태 → 모든 주문 차단."""


class LedgerIdentityError(LedgerWriteError):
    """계좌/credential identity 를 확정할 수 없거나 바뀌었는데 미종결 주문이 있음 → 모든 주문 차단."""


def default_ledger_dir() -> Path:
    env = os.environ.get('ORDER_LEDGER_DIR')
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / 'run'


def normalize_code(code) -> str:
    return str(code or '').strip().lstrip('A')


def _canon(rec: dict) -> str:
    return json.dumps({k: v for k, v in rec.items() if k != 'ck'}, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'))


class OrderLedger:
    def __init__(self, directory=None, filename: Optional[str] = None, boot_id: Optional[str] = None,
                 mode: Optional[str] = None, credential_secret: Optional[str] = None,
                 account_no: Optional[str] = None):
        """mode: 'mock'|'real' (None 이면 단위 테스트용 'unbound'). credential_secret: appkey (메모리에만 보관, 기록 안 함).
        account_no: 계좌번호를 알면 전달 (모르면 None → 보수 경로). 둘 다 salt 로 HMAC 한 값만 원장에 남는다."""
        self.dir = Path(directory) if directory else default_ledger_dir()
        self.mode = mode or 'unbound'
        if filename is None:
            filename = DEFAULT_FILENAME if not mode else f'order_intents.{mode}.jsonl'
        self.path = self.dir / filename
        self.lock_path = self.dir / (filename + '.lock')
        self.boot_id = boot_id or uuid.uuid4().hex[:12]
        self._lock = threading.RLock()
        self._intents: Dict[str, dict] = {}
        self._corrupt: Optional[str] = None     # 파일 재생 결과 손상 사유
        self._poisoned: Optional[str] = None    # 이 프로세스의 쓰기 실패로 상태를 믿을 수 없음 (sticky)
        self._salt: Optional[bytes] = None
        self._last_seq = -1
        self._last_ck = ''
        self._bound_account: Optional[str] = None
        self._bound_creds: set = set()
        self._cred_secret = credential_secret
        self._account_no = account_no
        self.credential_id: Optional[str] = None
        self.account_id: Optional[str] = None
        try:
            with self._flocked(exclusive=False):
                self._load_locked()
        except LedgerWriteError as e:
            self._corrupt = str(e)
            logger.error('주문 원장 초기 로드 실패 → 주문 차단: %s', e)

    def set_account(self, account_no: Optional[str]) -> None:
        """계좌번호를 확인했을 때 호출 (원문은 보관만 하고 기록하지 않음)."""
        self._account_no = str(account_no).strip() if account_no else None
        self._derive_ids()

    def _derive_ids(self) -> None:
        if self._salt is None:
            return
        self.credential_id = (host_salt.derive(self._salt, 'cred', self.mode, self._cred_secret)
                              if self._cred_secret else 'UNBOUND')
        self.account_id = (host_salt.derive(self._salt, 'acct', self.mode, self._account_no)
                           if self._account_no else None)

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
        self._last_seq, self._last_ck = -1, ''
        self._bound_account, self._bound_creds = None, set()
        exists = self.path.exists()
        try:
            salt = host_salt.get_salt(self.dir, ledger_exists=exists)
        except host_salt.HostSaltError as e:
            self._corrupt = f'host salt 사용 불가: {e}'
            return
        if self._salt is not None and salt != self._salt:
            self._corrupt = 'host salt 가 실행 중 변경됨'
            return
        self._salt = salt
        self._derive_ids()
        try:
            raw = self.path.read_bytes() if exists else b''
        except OSError as e:
            self._corrupt = f'원장 읽기 실패: {e}'
            return
        if not raw:
            return
        if not raw.endswith(b'\n'):
            self._corrupt = '원장 끝줄이 개행으로 끝나지 않음(부분 기록/손상)'
            return
        intents: Dict[str, dict] = {}
        prev_ck = ''
        for n, line in enumerate(raw.split(b'\n')[:-1]):
            try:
                rec = json.loads(line.decode('utf-8'))
                if not isinstance(rec, dict):
                    raise ValueError('record is not an object')
                if (n == 0) != (rec.get('event') == HEADER):
                    raise ValueError('HEADER 는 첫 레코드에 정확히 한 번만 있어야 함')
                if rec.get('v') != SCHEMA_VERSION:
                    raise ValueError(f"알 수 없는 schema v={rec.get('v')!r}")
                seq = rec.get('seq')
                if isinstance(seq, bool) or seq != n:
                    raise ValueError(f'seq 단절/불일치(expected={n}, got={seq!r}): 레코드 유실·순서 변경')
                ck = rec.get('ck')
                want = host_salt.mac(salt, prev_ck + '|' + _canon(rec))
                if not isinstance(ck, str) or not hmac.compare_digest(ck, want):
                    raise ValueError('체크섬 불일치: 레코드 내용 변경/체인 단절')
                prev_ck = ck
                self._apply_strict(rec, intents)
                self._last_seq, self._last_ck = n, ck
            except Exception as e:
                self._corrupt = f'원장 {n + 1}번째 줄 손상/불법: {type(e).__name__}: {str(e)[:120]}'
                self._intents = {}
                return
        # 다른 boot 의 INTENT 잔류 = POST 전·중 사망 또는 다른 프로세스의 진행 중 주문 → 읽을 때 UNCERTAIN 으로 간주
        for it in intents.values():
            if it['raw_state'] == INTENT and it.get('boot_id') != self.boot_id:
                it['state'] = UNCERTAIN
                it['reason'] = 'RECOVERED_INTENT_AFTER_RESTART'
        self._intents = intents

    def _apply_strict(self, rec: dict, intents: Dict[str, dict]) -> None:
        ev = rec.get('event')
        if ev not in _KNOWN_EVENTS:
            raise ValueError(f'알 수 없는 이벤트 {ev!r}')
        if ev == HEADER:
            if rec.get('mode') != self.mode:
                raise ValueError(f"모드 불일치(file={rec.get('mode')!r}, expected={self.mode!r})")
            if rec.get('salt_id') != host_salt.salt_id(self._salt):
                raise ValueError('원장이 다른 host salt 로 만들어짐(salt 교체/유실)')
            return
        if ev == BIND:
            cid, aid = rec.get('credential_id'), rec.get('account_id')
            if not (isinstance(cid, str) and cid and (aid is None or (isinstance(aid, str) and aid))):
                raise ValueError('BIND 필드 오류')
            self._bound_account = aid
            self._bound_creds.add(cid)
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
        return {'v': SCHEMA_VERSION, 'event': HEADER, 'mode': self.mode,
                'salt_id': host_salt.salt_id(self._salt), 'ts': get_korea_time().isoformat()}

    def _bind_record(self) -> dict:
        return {'v': SCHEMA_VERSION, 'event': BIND, 'account_id': self.account_id,
                'credential_id': self.credential_id, 'ts': get_korea_time().isoformat()}

    def _write_locked(self, records: List[dict]) -> None:
        """필요 시 HEADER 를 앞에 붙이고 seq/ck 를 부여해 append. 직전에 _load_locked 로 최신 상태를 읽은 상태여야 한다."""
        if self._salt is None:
            raise LedgerCorruptError('host salt 없음')
        if not self.path.exists() or self.path.stat().st_size == 0:
            records = [self._header()] + records
            seq, prev = 0, ''
        else:
            seq, prev = self._last_seq + 1, self._last_ck
        sealed = []
        for r in records:
            r = dict(r)
            r['seq'] = seq
            r['ck'] = host_salt.mac(self._salt, prev + '|' + _canon(r))
            sealed.append(r)
            seq, prev = seq + 1, r['ck']
        self._append_locked(sealed)

    # --------------------------------------------------------- identity binding
    def _binding_decision(self) -> Tuple[str, str]:
        """('ok'|'bind'|'block', 사유). 원장이 최신으로 재생된 상태에서 호출."""
        cur_c, cur_a = self.credential_id, self.account_id
        if cur_c is None:
            return 'block', 'credential identity 를 계산할 수 없음'
        if self._last_seq < 0:
            return 'bind', 'new ledger'
        unresolved = [i for i in self._intents.values() if i['state'] in LATCH_STATES]
        if cur_a is not None:
            if self._bound_account == cur_a:
                return ('ok', '') if cur_c in self._bound_creds else ('bind', 'credential rotated on verified same account')
            if self._bound_account is None and cur_c in self._bound_creds:
                return 'bind', 'account verified for known credential'
        elif cur_c in self._bound_creds:
            return 'ok', ''
        if unresolved:
            return 'block', (f'미종결 주문 {len(unresolved)}건이 있는데 계좌 동일성을 확인할 수 없는 새 credential/계좌입니다'
                             f'(account_known={cur_a is not None}). 이전 원장을 우회할 수 없어 주문을 차단합니다')
        return 'bind', 'no unresolved intents'

    def check_binding(self) -> Tuple[bool, str]:
        """읽기 전용: 현재 credential/계좌가 이 원장을 사용해도 되는가 (대조 증거 신뢰 여부 판단용)."""
        self._read_view()
        if self.corrupt_reason:
            return False, self.corrupt_reason
        action, why = self._binding_decision()
        return action != 'block', why

    def _foreign_blockers(self) -> List[str]:
        """같은 디렉터리의 다른 원장 파일(구 v1 형식·다른 identity)에 미종결/손상이 있으면 사유 목록을 반환.

        내용 검증(체크섬)은 하지 않는다 — 읽을 수 없거나 미종결이 있으면 보수적으로 차단할 뿐이다.
        다른 모드(mock↔real)로 명시된 파일은 제외한다."""
        out: List[str] = []
        try:
            names = sorted(p for p in self.dir.glob(LEDGER_GLOB) if p.is_file() and p != self.path)
        except OSError as e:
            return [f'원장 디렉터리 열거 실패: {e}']
        for p in names:
            try:
                raw = p.read_bytes()
                if not raw:
                    continue
                if not raw.endswith(b'\n'):
                    raise ValueError('개행 없는 끝줄')
                open_ids, fmode = set(), None
                for n, line in enumerate(raw.split(b'\n')[:-1]):
                    rec = json.loads(line.decode('utf-8'))
                    ev = rec['event']
                    if n == 0:
                        if ev != HEADER:
                            raise ValueError('HEADER 없음')
                        fmode = rec.get('mode') or str(rec.get('identity', '')).split(':')[0]
                    elif ev == INTENT:
                        open_ids.add(rec['intent_id'])
                    elif ev in TERMINAL_STATES:
                        open_ids.discard(rec['intent_id'])
                    elif ev not in _KNOWN_EVENTS:
                        raise ValueError(f'알 수 없는 이벤트 {ev!r}')
                if fmode in ('mock', 'real') and self.mode in ('mock', 'real') and fmode != self.mode:
                    continue
                if open_ids:
                    out.append(f'{p.name}: 미종결 {len(open_ids)}건')
            except Exception as e:
                out.append(f'{p.name}: 읽기/해석 불가({type(e).__name__})')
        return out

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
            foreign = self._foreign_blockers()
            if foreign:
                raise LedgerIdentityError('다른 원장 파일에 미종결/해석 불가 상태가 있어 우회를 막기 위해 주문을 차단: '
                                          + '; '.join(foreign)[:300])
            action, why = self._binding_decision()
            if action == 'block':
                raise LedgerIdentityError(why)
            blocker = self._blocking(code)
            if blocker:
                return None, dict(blocker)
            iid = uuid.uuid4().hex[:12]
            rec = {'v': SCHEMA_VERSION, 'event': INTENT, 'intent_id': iid, 'boot_id': self.boot_id,
                   'ts': get_korea_time().isoformat(), 'code': code, 'side': side,
                   'qty': int(qty), 'price': price, 'classification': classification,
                   'prior_qty': prior_qty, 'api_id': api_id}
            recs = ([self._bind_record()] if action == 'bind' else []) + [rec]
            self._write_locked(recs)        # 전체 write + fsync 완료 후에만 반환 → 이후에 POST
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
