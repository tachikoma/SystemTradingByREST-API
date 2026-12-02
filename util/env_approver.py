"""Telegram-based approval flow for sensitive .env changes.

Creates approval requests when `EnvWatcher` reports sensitive changes.
Polls Telegram `getUpdates` for `/approve <id>` or `/reject <id>` commands
from an authorized chat id and applies non-restart-sensitive keys via a
provided callback. Keys that require process restart (APPKEY/SECRET/ KIWOOM_MODE)
are not auto-applied even after approval; approver notifies operator to restart.

Usage:
    approver = EnvApprover(apply_callback=rsi_strategy.apply_sensitive_updates)
    approver.start()
    # On sensitive change detected:
    approver.create_request(changed_dict)

"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
import os
import re
import time
import threading
import uuid
from pathlib import Path
from typing import Callable, Dict, Any, Optional

import requests
from dotenv import dotenv_values

from util.logging_config import get_logger
from util.notifier import send_telegram_message, send_message

logger = get_logger(__name__)


def _default_approvals_dir() -> Path:
    # place approvals under repository root .env_approvals
    root = Path(__file__).resolve().parents[1]
    d = root / '.env_approvals'
    d.mkdir(parents=True, exist_ok=True)
    return d


_RID_RE = re.compile(r'^[0-9a-f]{8}$')
_DEFAULT_TTL_SEC = 1800.0  # 30분
# 승인 JSON 에 저장을 허용하는 최상위 필드(화이트리스트). 값(평문)은 절대 포함하지 않는다.
_CLOCK_SKEW_SEC = 60.0
_ALLOWED_FIELDS = ('id', 'salt', 'keys', 'created_at', 'status', 'handled_by', 'handled_at', 'applied', 'reason')


def fingerprint(value: Optional[str]) -> str:
    """값의 sha256 앞 8자리. 값이 없으면 'absent'. 원문 복원 불가 용도로만 사용."""
    if value is None:
        return 'absent'
    return hashlib.sha256(str(value).encode('utf-8')).hexdigest()[:8]


def salted_digest(salt: str, value: Optional[str]) -> str:
    """승인 무결성 비교용 전체 sha256(salt+value). 값이 없으면 'absent'. 표시용 fingerprint 와 분리."""
    if value is None:
        return 'absent'
    return hashlib.sha256((salt + '\x00' + str(value)).encode('utf-8')).hexdigest()


def _parse_ttl(raw: Any) -> float:
    """finite 양수만 허용. NaN/Inf/0/음수/비수치는 기본값(fail-closed 쪽)으로."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TTL_SEC
    return v if math.isfinite(v) and v > 0 else _DEFAULT_TTL_SEC


def _is_restart_key(k: str) -> bool:
    ku = k.upper()
    return 'APPKEY' in ku or 'SECRET' in ku or ku == 'KIWOOM_MODE'


class EnvApprover(threading.Thread):
    def __init__(self,
                 bot_token: Optional[str] = None,
                 approver_chat_id: Optional[str] = None,
                 approvals_dir: Optional[str] = None,
                 poll_interval: float = 5.0,
                 apply_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
                 dotenv_path: Optional[str] = None,
                 ttl_sec: Optional[float] = None):
        super().__init__(daemon=True)
        self.bot_token = bot_token or os.environ.get('TELEGRAM_BOT_TOKEN')
        self.approver_chat_id = str(approver_chat_id or os.environ.get('TELEGRAM_APPROVER_CHAT_ID') or os.environ.get('TELEGRAM_CHAT_ID') or '')
        self.poll_interval = float(os.environ.get('ENV_APPROVER_POLL_INTERVAL', poll_interval))
        self.apply_callback = apply_callback
        self.approvals_dir = Path(approvals_dir) if approvals_dir else _default_approvals_dir()
        self.dotenv_path = str(dotenv_path) if dotenv_path else str(Path(__file__).resolve().parents[1] / '.env')
        self.ttl_sec = _parse_ttl(ttl_sec if ttl_sec is not None else os.environ.get('ENV_APPROVAL_TTL', _DEFAULT_TTL_SEC))
        self._stop_event = threading.Event()
        self._last_update_id: Optional[int] = None

    def _redact(self, obj: Any) -> str:
        """예외/메시지 문자열에서 봇 토큰(URL 포함)을 제거한다."""
        text = str(obj)
        if self.bot_token:
            text = text.replace(self.bot_token, '[REDACTED]')
        return re.sub(r'/bot[^/\s]+/', '/bot[REDACTED]/', text)

    def _save(self, data: Dict[str, Any]) -> None:
        """화이트리스트 필드만 저장(평문 재복제 차단). 0600 권한, 원자적 교체."""
        safe = {k: data[k] for k in _ALLOWED_FIELDS if k in data}
        keys = {}
        for name, meta in (data.get('keys') or {}).items():
            keys[name] = {k: meta.get(k) for k in ('old_fp', 'new_fp', 'new_digest')}
        safe['keys'] = keys
        path = self.approvals_dir / f"{data['id']}.json"
        tmp = path.with_suffix('.json.tmp')
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(safe, ensure_ascii=False))
        os.replace(tmp, path)

    def _read_env_snapshot(self, attempts: int = 3) -> Optional[Dict[str, Optional[str]]]:
        """.env 를 한 번에 읽은 단일 스냅샷. 읽는 동안 파일이 바뀌면 재시도, 계속 바뀌면 None."""
        path = Path(self.dotenv_path)
        for _ in range(attempts):
            st1 = path.stat()
            raw = path.read_bytes()
            st2 = path.stat()
            if (st1.st_mtime_ns, st1.st_size) == (st2.st_mtime_ns, st2.st_size) and len(raw) == st2.st_size:
                return dict(dotenv_values(stream=io.StringIO(raw.decode('utf-8'))) or {})
        return None

    def create_request(self, changed: Dict[str, Any]) -> str:
        """changed: {key: (old, new)}. 키 이름과 값 지문만 저장하고 값은 보관하지 않는다."""
        rid = uuid.uuid4().hex[:8]
        salt = uuid.uuid4().hex
        keys = {}
        for k, v in changed.items():
            try:
                old, new = v
            except (TypeError, ValueError):
                old, new = None, v
            keys[k] = {'old_fp': fingerprint(old), 'new_fp': fingerprint(new), 'new_digest': salted_digest(salt, new)}
        payload = {
            'id': rid,
            'salt': salt,
            'keys': keys,
            'created_at': time.time(),
            'status': 'pending'
        }
        try:
            self._save(payload)
        except Exception as e:
            logger.error('Failed to write approval request file: %s', type(e).__name__)

        lines = [f"- {k}: {m['old_fp']} -> {m['new_fp']}" for k, m in keys.items()]
        text = (f"민감한 환경변수 변경 요청({rid})가 생성되었습니다 (값 지문 sha256[:8]):\n"
                + "\n".join(lines)
                + f"\n승인: /approve {rid}  거부: /reject {rid}  (유효 {int(self.ttl_sec // 60)}분)")
        try:
            send_telegram_message(text)
        except Exception:
            send_message(text)
        return rid

    def stop(self):
        self._stop_event.set()

    def run(self):
        if not self.bot_token:
            logger.warning('EnvApprover: TELEGRAM_BOT_TOKEN not configured, approver not started')
            return

        # bootstrap last_update_id if stored
        last_file = self.approvals_dir / '.last_update_id'
        if last_file.exists():
            try:
                self._last_update_id = int(last_file.read_text().strip())
            except Exception:
                self._last_update_id = None

        while not self._stop_event.wait(self.poll_interval):
            try:
                updates = self._get_updates()
                for u in updates:
                    try:
                        self._handle_update(u)
                    except Exception as e:
                        logger.error('Failed to handle update: %s', self._redact(type(e).__name__))
            except Exception as e:
                logger.error('EnvApprover poll failed: %s', self._redact(type(e).__name__))

    def _get_updates(self):
        url = f'https://api.telegram.org/bot{self.bot_token}/getUpdates'
        params = {}
        if self._last_update_id is not None:
            params['offset'] = self._last_update_id + 1
        # Use Telegram long-polling to reduce frequent TLS handshakes and
        # add retries/backoff for transient network errors.
        try:
            try:
                lp_timeout = min(60, max(5, int(self.poll_interval)))
            except Exception:
                lp_timeout = 30
            params['timeout'] = lp_timeout

            # session with retry/backoff for idempotent GETs
            session = requests.Session()
            try:
                from requests.adapters import HTTPAdapter
                from urllib3.util.retry import Retry
                retries = Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
                session.mount('https://', HTTPAdapter(max_retries=retries))
            except Exception:
                # best-effort: if Retry not available, continue without mounting
                pass

            # Use a tuple timeout (connect_timeout, read_timeout). Read timeout
            # should be slightly larger than lp_timeout to allow server to hold.
            r = session.get(url, params=params, timeout=(5, lp_timeout + 10))
            r.raise_for_status()
            j = r.json()
            if not j.get('ok'):
                return []
            res = j.get('result', [])
            if res:
                self._last_update_id = res[-1]['update_id']
                try:
                    (self.approvals_dir / '.last_update_id').write_text(str(self._last_update_id))
                except Exception:
                    pass
            return res
        except requests.exceptions.RequestException as e:
            # Network/timeouts are common transient issues; log as warning to
            # avoid noisy tracebacks while keeping the service resilient.
            logger.warning('Failed to fetch telegram updates: %s', self._redact(e))
            return []
        except Exception as e:
            logger.error('Failed to fetch telegram updates: %s', self._redact(e))
            return []

    def _handle_update(self, update: Dict[str, Any]):
        msg = update.get('message') or update.get('edited_message')
        if not msg:
            return
        chat = msg.get('chat', {})
        chat_id = str(chat.get('id', ''))
        # Only accept from configured approver chat id (if set)
        if self.approver_chat_id and self.approver_chat_id != '' and self.approver_chat_id != chat_id:
            return
        text = msg.get('text', '').strip()
        if not text:
            return
        parts = text.split()
        cmd = parts[0].lower()
        if cmd not in ('/approve', '/reject') or len(parts) < 2:
            return
        rid = parts[1].strip().lower()
        if not _RID_RE.match(rid):
            send_telegram_message('잘못된 요청 id 형식입니다.')
            return
        req_file = self.approvals_dir / f"{rid}.json"
        if not req_file.exists():
            send_telegram_message(f'요청 {rid} 을(를) 찾을 수 없습니다.')
            return
        try:
            data = json.loads(req_file.read_text(encoding='utf-8'))
        except Exception:
            send_telegram_message(f'요청 파일 로드 실패: {rid}')
            return
        if data.get('status') != 'pending':
            send_telegram_message(f'요청 {rid} 은(는) 이미 처리됨: {data.get("status")}')
            return
        if 'keys' not in data or 'changed' in data:
            # 구형식(평문 포함 가능) 요청: 재저장하면 평문이 복제되므로 건드리지 않고 재요청 유도
            send_telegram_message(f'요청 {rid} 은(는) 구형식이라 처리할 수 없습니다. .env 를 다시 저장해 새 요청을 생성하세요.')
            return

        now = time.time()
        if cmd == '/reject':
            data.update(status='rejected', handled_by=chat_id, handled_at=now)
            self._save(data)
            send_telegram_message(f'요청 {rid} 이(가) 거부되었습니다.')
            return

        # Approve 1) TTL
        try:
            created = float(data.get('created_at'))
        except (TypeError, ValueError):
            created = float('nan')
        if not math.isfinite(created) or created > now + _CLOCK_SKEW_SEC or created <= 0:
            data.update(status='rejected', handled_by=chat_id, handled_at=now, reason='invalid_created_at')
            self._save(data)
            send_telegram_message(f'요청 {rid} 의 생성 시각이 유효하지 않아 거부되었습니다.')
            return
        if now - created > self.ttl_sec:
            data.update(status='expired', handled_by=chat_id, handled_at=now, reason='ttl')
            self._save(data)
            send_telegram_message(f'요청 {rid} 의 유효시간이 지나 거부되었습니다. 필요하면 .env 를 다시 저장해 새 요청을 생성하세요.')
            return

        # Approve 2) .env 현재 값의 지문과 요청 지문 대조 (값은 메모리에서만 사용)
        current: Dict[str, Optional[str]] = {}
        stale = []
        salt = str(data.get('salt', ''))
        try:
            snap = self._read_env_snapshot()
        except Exception as e:
            logger.error('Approval env re-read failed for %s: %s', rid, type(e).__name__)
            send_telegram_message(f'요청 {rid} 처리 중 .env 재조회에 실패했습니다.')
            return
        if snap is None:
            send_telegram_message(f'요청 {rid}: .env 가 변경 중이라 확인할 수 없습니다. 잠시 후 다시 /approve 하세요.')
            return
        for k, meta in data['keys'].items():
            v = snap.get(k)
            current[k] = v
            expected = meta.get('new_digest')
            if not isinstance(expected, str) or not hmac.compare_digest(salted_digest(salt, v), expected):
                stale.append(k)
        if stale:
            data.update(status='rejected', handled_by=chat_id, handled_at=now, reason='stale')
            self._save(data)
            send_telegram_message(f'요청 {rid} 이(가) 오래되어 거부되었습니다(.env 현재 값과 불일치): {", ".join(stale)}')
            return

        restart_keys = [k for k in current if _is_restart_key(k)]
        apply_keys = {k: (None, v) for k, v in current.items() if not _is_restart_key(k)}
        apply_names = list(apply_keys.keys())
        applied = False
        try:
            if apply_keys and self.apply_callback:
                try:
                    self.apply_callback(apply_keys)
                    applied = True
                except Exception as e:
                    logger.error('apply_callback failed: %s', type(e).__name__)
                    send_telegram_message(f'요청 {rid} 적용 중 오류가 발생했습니다. 로그를 확인하세요.')
                    return
            data.update(status='approved', handled_by=chat_id, handled_at=now, applied=applied)
            self._save(data)

            msgs = []
            if applied:
                msgs.append(f'자동 적용된 키: {", ".join(apply_names)}')
            if restart_keys:
                msgs.append(f'프로세스 재시작 필요 키: {", ".join(restart_keys)}')
            if not msgs:
                msgs.append('적용된 변경사항 없음')
            send_telegram_message(f'요청 {rid} 승인됨. ' + '; '.join(msgs))
        except Exception as e:
            logger.error('Approval handling failed for %s: %s', rid, type(e).__name__)
            send_telegram_message(f'요청 {rid} 처리 중 오류가 발생했습니다.')
        finally:
            apply_keys.clear()
            current.clear()
