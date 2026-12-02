"""호스트 salt (host salt): 주문 원장의 계좌 식별자 해시·무결성 MAC 의 키.

용도
  * 계좌번호·API 키 지문을 원장에 평문으로 남기지 않기 위한 HMAC 키 (account_id / credential_id).
  * 원장 레코드 체크섬(HMAC) 키.

수명 / fail-closed 규칙
  * 원장 디렉터리의 ``.host_salt`` 에 32바이트 난수를 최초 1회만 생성한다 (임시 파일 fsync → link() 로 원자 게시).
  * 원장 파일이 이미 있는데 salt 가 없으면 **재생성하지 않고** HostSaltError (기존 원장의 체크섬·식별자를
    검증할 수 없으므로 모든 주문 차단). salt 를 새로 만들어 기존 미종결 상태를 우회하는 것을 막는다.
  * salt 파일 형식 불량·길이 불량·비정규 파일·권한이 정확히 0600 이 아니면(그룹/타인 읽기·쓰기 허용 포함) HostSaltError.
  * 원장 HEADER 에 salt_id(salt 의 단방향 지문)를 기록해 두므로, salt 가 다른 값으로 교체돼도 탐지된다.

한계: salt 와 원장이 같은 디렉터리에 있으므로 디렉터리 전체를 통째로 이전 시점으로 되돌리는 롤백은 탐지하지 못한다.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import stat
import uuid
from pathlib import Path

SALT_FILENAME = '.host_salt'
_PREFIX = 'hs1:'
_SALT_BYTES = 32


class HostSaltError(RuntimeError):
    """host salt 를 안전하게 얻을 수 없음 → 원장 사용 불가(주문 차단)."""


def _read(path: Path) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise HostSaltError(f'host salt 상태 확인 실패: {e}') from e
    if not stat.S_ISREG(st.st_mode):
        raise HostSaltError('host salt 가 일반 파일이 아님')
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise HostSaltError(f'host salt 권한이 0600 이 아님({oct(stat.S_IMODE(st.st_mode))}): 그룹/타인 접근 허용 시 fail-closed')
    try:
        text = path.read_text(encoding='ascii').strip()
    except (OSError, UnicodeDecodeError) as e:
        raise HostSaltError(f'host salt 읽기 실패: {e}') from e
    if not text.startswith(_PREFIX):
        raise HostSaltError('host salt 형식 불량')
    try:
        raw = bytes.fromhex(text[len(_PREFIX):])
    except ValueError as e:
        raise HostSaltError('host salt 형식 불량(hex)') from e
    if len(raw) != _SALT_BYTES:
        raise HostSaltError('host salt 길이 불량')
    return raw


def _create(directory: Path, path: Path) -> None:
    tmp = directory / f'.host_salt.{uuid.uuid4().hex}.tmp'
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(fd, 0o600)                      # umask 와 무관하게 정확히 0600
        try:
            data = (_PREFIX + os.urandom(_SALT_BYTES).hex() + '\n').encode('ascii')
            if os.write(fd, data) != len(data):
                raise OSError('short write')
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(tmp), str(path))          # 원자적 게시: 이미 있으면 FileExistsError (동시 생성 경쟁 승자 유지)
        except FileExistsError:
            pass
        dfd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as e:
        raise HostSaltError(f'host salt 생성 실패: {e}') from e
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass


def get_salt(directory, *, ledger_exists: bool) -> bytes:
    """salt 를 읽는다. 없을 때: 원장이 없을 때만 생성, 원장이 있으면 HostSaltError (fail-closed)."""
    directory = Path(directory)
    path = directory / SALT_FILENAME
    try:
        return _read(path)
    except FileNotFoundError:
        pass
    if ledger_exists:
        raise HostSaltError('host salt 가 없는데 원장이 존재함: 기존 원장을 검증할 수 없어 주문을 차단합니다')
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HostSaltError(f'host salt 디렉터리 생성 실패: {e}') from e
    _create(directory, path)
    try:
        return _read(path)
    except FileNotFoundError as e:
        raise HostSaltError('host salt 생성 직후 확인 실패') from e


def salt_id(salt: bytes) -> str:
    return hashlib.sha256(b'salt-id|' + salt).hexdigest()[:16]


def derive(salt: bytes, kind: str, *parts: str) -> str:
    """salt 로 키잉한 단방향 식별자 (kind: 'acct' | 'cred' ...). 원문은 어디에도 남기지 않는다."""
    msg = '|'.join((kind,) + tuple(str(p) for p in parts)).encode('utf-8')
    return hmac.new(salt, msg, hashlib.sha256).hexdigest()[:24]


def mac(salt: bytes, message: str) -> str:
    return hmac.new(salt, message.encode('utf-8'), hashlib.sha256).hexdigest()
