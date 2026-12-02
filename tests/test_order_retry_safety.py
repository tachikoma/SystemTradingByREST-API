"""F14 주문 재시도 안전성 테스트 (합성 값만 사용, 실제 API/주문 없음).

로컬 mock HTTP 서버를 띄워 실제 requests/urllib3 동작(자동 재시도·redirect 재전송)을 검증한다.
"""
import datetime
import json
import os
import socket
import struct
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest

from api import Kiwoom as kiwoom_module
from api.Kiwoom import Kiwoom, classify_order_outcome
from util import order_ledger as ol
from util.time_helper import get_korea_time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE = '000000'   # 합성 종목코드


@pytest.fixture(autouse=True)
def _attribution_proven_for_matcher_tests(request, monkeypatch):
    """기존 matcher(후보 필터/유일성/증거 완전성) 단위 테스트는 '귀속 증거가 검증됐다'는 가정(스위치 ON)에서만 의미가 있다.
    프로덕션 기본값은 OFF 이며, OFF 동작은 `attribution_default_off` 마커 테스트에서 검증한다."""
    if request.node.get_closest_marker('attribution_default_off') is None:
        monkeypatch.setattr(kiwoom_module, 'ORDER_AUTO_RECONCILE_ENABLED', True)


# ----------------------------------------------------------------- mock server
class MockBroker:
    """모드별로 응답을 바꾸는 로컬 주문 서버. 주문 경로(/api/dostk/ordr) 수신 횟수를 센다."""

    def __init__(self):
        self.mode = 'ok'
        self.order_hits = 0
        self.redirect_hits = 0
        self.other_hits = 0
        self.redir = (307, None)
        self.lock = threading.Lock()
        broker = self

        class H(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *a):
                pass

            def _body(self, code, obj, headers=None):
                data = json.dumps(obj).encode() if obj is not None else b''
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                self.rfile.read(n)
                if self.path == '/redirected':
                    with broker.lock:
                        broker.redirect_hits += 1
                    return self._body(200, {'return_code': 0, 'ord_no': 'REDIR1'})
                if self.path != '/api/dostk/ordr':      # 계좌번호 조회 등 비주문 경로: 주문 카운트에 포함하지 않음
                    with broker.lock:
                        broker.other_hits += 1
                    return self._body(200, {'return_code': 0, 'return_msg': 'ok'})
                with broker.lock:
                    broker.order_hits += 1
                m = broker.mode
                if m == 'ok':
                    return self._body(200, {'return_code': 0, 'return_msg': 'ok', 'ord_no': f'ORD{broker.order_hits}'})
                if m in ('502', '503'):
                    return self._body(int(m), {'return_code': 9, 'return_msg': 'gateway'})
                if m == 'timeout':
                    time.sleep(2)
                    return self._body(200, {'return_code': 0, 'ord_no': 'LATE'})
                if m == 'reset':
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                    self.connection.close()
                    self.close_connection = True
                    return
                if m in ('307', '308'):
                    return self._body(int(m), None, {'Location': '/redirected'})
                if m == 'redir':        # redirect 매트릭스: broker.redir = (status, location|None)
                    st, loc = broker.redir
                    hdrs = {'X-Secret-Hdr': 'SECRET-HDR-TOKEN'}
                    if loc:
                        hdrs['Location'] = loc
                    return self._body(st, {'return_code': 0, 'ord_no': 'SECRET-BODY-TOKEN',
                                           'return_msg': 'SECRET-BODY-TOKEN'}, hdrs)
                if m == 'empty200':
                    return self._body(200, None)
                if m == 'garbage200':
                    data = b'<html>not json</html>'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if m == 'reject':
                    return self._body(200, {'return_code': 20, 'return_msg': '주문가능수량 부족'})
                if m == 'ratelimit':
                    return self._body(200, {'return_code': 5, 'return_msg': '허용된 요청 개수를 초과하였습니다'})
                raise AssertionError(m)

            do_GET = do_POST

        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def broker():
    b = MockBroker()
    yield b
    b.close()


@pytest.fixture(autouse=True)
def _no_telegram(monkeypatch):
    sent = []
    import util.notifier as notifier
    monkeypatch.setattr(notifier, 'send_telegram_message', lambda m, *a, **k: sent.append(m) or True)
    return sent


def make_client(tmp_path, port, ledger=None):
    c = Kiwoom.__new__(Kiwoom)
    c.mock = True
    c.base_url = f'http://127.0.0.1:{port}'
    c.access_token = 'synthetic-token'
    c.token_expires_in = get_korea_time() + datetime.timedelta(hours=1)
    c._auth_lock = threading.Lock()
    c._last_auth_attempt_ts = float('-inf')
    c._last_auth_alert_ts = float('-inf')
    c._last_auth_ok = True
    c._last_login_token = None
    c._last_no_token_log_ts = float('-inf')
    c.balance = {}
    c.order = {}
    c.balance_sync_ok = True
    c.order_sync_ok = True
    c.session = Kiwoom._build_order_session()   # 비주문용 세션 자리(여기서는 사용 안 함)
    c.order_session = Kiwoom._build_order_session()
    c._order_ledger = ledger or ol.OrderLedger(tmp_path)
    c._order_ledger_lock = threading.Lock()
    return c


@pytest.fixture(autouse=True)
def _short_timeout(monkeypatch):
    monkeypatch.setattr(kiwoom_module, 'ORDER_HTTP_TIMEOUT_SEC', 0.5)


def buy(c, qty=10, code=CODE):
    return c.send_order('t', '1001', 0, code, qty, 1000, '00')


def sell(c, qty=10, code=CODE):
    return c.send_order('t', '1001', 1, code, qty, 1000, '00')


def ledger_lines(tmp_path, filename=None):
    """INTENT/전이 레코드만 반환 (HEADER·BIND 제외). seq 연속성은 함께 검증."""
    recs = [json.loads(l) for l in (tmp_path / (filename or ol.DEFAULT_FILENAME)).read_text(encoding='utf-8').splitlines()]
    assert recs[0]['event'] == 'HEADER' and [r['seq'] for r in recs] == list(range(len(recs)))
    return [r for r in recs if r['event'] not in ('HEADER', 'BIND')]


def reseal(path, recs, seqs=None):
    """레코드 목록을 유효한 seq/ck 로 다시 써서(의미 수준 손상 시나리오용) 체크섬 계층과 분리해 검증한다."""
    from util import host_salt
    salt = host_salt.get_salt(path.parent, ledger_exists=True)
    out, prev = [], ''
    for n, r in enumerate(recs):
        r = {k: v for k, v in r.items() if k != 'ck'}
        r['seq'] = n if seqs is None else seqs[n]
        r['ck'] = host_salt.mac(salt, prev + '|' + ol._canon(r))
        prev = r['ck']
        out.append(json.dumps(r, ensure_ascii=False, separators=(',', ':')).encode())
    path.write_bytes(b'\n'.join(out) + b'\n')


# ------------------------------------------------------------- classification
@pytest.mark.parametrize('meta,body,state', [
    ({'sent': True, 'status': 200}, {'return_code': 0, 'ord_no': '1'}, 'CONFIRMED'),
    ({'sent': True, 'status': 200}, {'return_code': 20, 'return_msg': 'x'}, 'REJECTED'),
    ({'sent': True, 'status': 200}, {'return_code': 5}, 'UNCERTAIN'),          # 요청 한도: 접수 여부 불명
    ({'sent': True, 'status': 429}, {'return_code': 5}, 'UNCERTAIN'),
    ({'sent': True, 'status': 429}, {'return_code': 20}, 'UNCERTAIN'),          # 429 + 비0 코드
    ({'sent': True, 'status': 429}, None, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'ord_no': '7'}, 'UNCERTAIN'),              # ord_no 있어도 return_code 누락
    ({'sent': True, 'status': 200}, {'return_code': 'x', 'ord_no': '7'}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': None, 'ord_no': '7'}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': '', 'ord_no': '7'}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': 1.5, 'ord_no': '7'}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': True, 'ord_no': '7'}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': 20}, 'REJECTED'),
    ({'sent': True, 'status': 200}, {'return_code': 0, 'ord_no': '  '}, 'UNCERTAIN'),   # 빈 주문번호
    ({'sent': True, 'status': 200}, {'return_code': 0, 'ord_no': None}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': '0', 'ord_no': '7'}, 'CONFIRMED'),
    ({'sent': True, 'status': 201}, {'return_code': 0, 'ord_no': '7'}, 'UNCERTAIN'),     # 200 만 확정
    ({'sent': True, 'status': 200}, {'return_code': 0, 'ord_no': {'a': 1}}, 'UNCERTAIN'),
    ({'sent': True, 'status': 400}, {'return_code': 2}, 'REJECTED'),
    ({'sent': True, 'status': 200}, {'return_code': 0}, 'UNCERTAIN'),         # 성공인데 주문번호 없음
    ({'sent': True, 'status': 200}, {}, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, None, 'UNCERTAIN'),                         # 본문없음/파싱불가
    ({'sent': True, 'status': 502}, {'return_code': 9}, 'UNCERTAIN'),
    ({'sent': True, 'status': 503}, None, 'UNCERTAIN'),
    ({'sent': True, 'status': 307}, None, 'UNCERTAIN'),
    ({'sent': True, 'status': 308}, {'return_code': 20}, 'UNCERTAIN'),
    ({'sent': True, 'status': 404}, None, 'UNCERTAIN'),
    ({'sent': True, 'status': None, 'exc': 'ReadTimeout'}, None, 'UNCERTAIN'),
    ({'sent': True, 'status': 200}, {'return_code': 20, 'ord_no': '7'}, 'UNCERTAIN'),  # 모순 응답
    ({'sent': False, 'not_sent_reason': 'NO_TOKEN'}, None, 'NOT_SENT'),
])
def test_classify(meta, body, state):
    assert classify_order_outcome(meta, body)[0] == state


# --------------------------------------------------------- 세션 분리 (구조)
def test_order_session_has_no_retry_and_is_separate():
    c = Kiwoom._build_order_session()
    for prefix in ('https://', 'http://'):
        r = c.get_adapter(prefix + 'x').max_retries
        assert r.total == 0 and r.redirect == 0
    # 일반 세션(재시도 5회)은 주문에 쓰이지 않는다
    k = Kiwoom.__new__(Kiwoom)
    assert k._get_order_session() is k._get_order_session()


def test_order_api_ids_use_order_session_only(tmp_path):
    c = make_client(tmp_path, 1)
    c.session = MagicMock()
    c.order_session = MagicMock()
    c._fetch_account_no = lambda: None        # 계좌 조회(비주문 경로)는 이 구조 테스트 대상이 아님
    c.order_session.post.return_value = MagicMock(status_code=200, headers={},
                                                  json=lambda: {'return_code': 0, 'ord_no': '1'})
    buy(c)
    assert c.order_session.post.call_count == 1
    assert c.order_session.post.call_args.kwargs['allow_redirects'] is False
    c.session.post.assert_not_called()


# ------------------------------------------------------------------ E2E
def test_success_path(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    r = buy(c)
    assert r['success'] and r['order_no'] == 'ORD1'
    assert broker.order_hits == 1
    ev = [l['event'] for l in ledger_lines(tmp_path)]
    assert ev == ['INTENT', 'CONFIRMED']
    assert c.get_uncertain_orders() == []
    assert c.order[CODE]['주문번호'] == 'ORD1'


@pytest.mark.parametrize('mode', ['502', '503', 'timeout', 'reset', '307', '308', 'empty200', 'garbage200'])
def test_uncertain_modes_single_send_and_latch(tmp_path, broker, mode):
    c = make_client(tmp_path, broker.port)
    broker.mode = mode
    r = buy(c)
    assert r['success'] is False and r['error_code'] == 'ORDER_UNCERTAIN'
    time.sleep(0.1)
    assert broker.order_hits == 1, f'{mode}: 주문이 {broker.order_hits}회 전송됨'
    assert broker.redirect_hits == 0, 'redirect 로 주문이 재전송되면 안 된다'
    assert [l['event'] for l in ledger_lines(tmp_path)] == ['INTENT', 'UNCERTAIN']
    assert CODE not in c.order                       # 확정되지 않은 주문을 미체결로 가장하지 않음
    # 매수·매도 모두 HTTP 없이 차단
    broker.mode = 'ok'
    for fn in (buy, sell):
        r2 = fn(c)
        assert r2['success'] is False and r2['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1
    # 다른 종목은 영향 없음
    assert buy(c, code='111111')['success'] is True
    assert broker.order_hits == 2


def test_restart_preserves_latch_and_sends_nothing(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = '503'
    buy(c)
    assert broker.order_hits == 1
    broker.mode = 'ok'
    c2 = make_client(tmp_path, broker.port, ledger=ol.OrderLedger(tmp_path))   # 재기동(원장 재생)
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert sell(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1


def test_explicit_reject_no_latch_and_retry_ok(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = 'reject'
    r = buy(c)
    assert r['success'] is False and r['error_code'] == '20'
    assert c.get_uncertain_orders() == []
    broker.mode = 'ok'
    assert buy(c)['success'] is True
    assert broker.order_hits == 2
    assert [l['event'] for l in ledger_lines(tmp_path)].count('REJECTED') == 1


def test_rate_limit_return_code_5_is_uncertain_and_latches(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = 'ratelimit'
    r = buy(c)
    assert r['error_code'] == 'ORDER_UNCERTAIN'
    broker.mode = 'ok'
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1


def test_no_token_not_sent_is_rejected_without_latch(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    c.access_token = None
    c._refresh_token = lambda *a, **k: False
    r = buy(c)
    assert r['success'] is False and broker.order_hits == 0
    assert c.get_uncertain_orders() == []


def test_token_invalid_8005_never_resends(tmp_path):
    c = make_client(tmp_path, 1)
    c.order_session = MagicMock()
    body = {'return_code': 3, 'return_msg': '인증에 실패했습니다[8005:Token이 유효하지 않습니다]'}
    c.order_session.post.return_value = MagicMock(status_code=200, headers={}, json=lambda: body)
    refreshed = []
    c._refresh_token = lambda *a, **k: refreshed.append(1) or True
    r = buy(c)
    assert c.order_session.post.call_count == 1
    assert refreshed and r['error_code'] == '3' and c.get_uncertain_orders() == []


def test_ledger_write_failure_blocks_send(tmp_path, broker, monkeypatch):
    c = make_client(tmp_path, broker.port)
    monkeypatch.setattr(c._order_ledger, '_append_locked', lambda recs: (_ for _ in ()).throw(ol.LedgerWriteError('disk')))
    r = buy(c)
    assert r['error_code'] == 'ORDER_LEDGER_UNAVAILABLE' and broker.order_hits == 0


def test_ledger_has_no_credentials_and_required_fields(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    c.balance = {CODE: {'보유수량': 3}}
    buy(c, qty=7)
    text = (tmp_path / ol.DEFAULT_FILENAME).read_text(encoding='utf-8')
    assert 'synthetic-token' not in text and 'Bearer' not in text
    intent = ledger_lines(tmp_path)[0]
    for k in ('intent_id', 'boot_id', 'ts', 'code', 'side', 'qty', 'price', 'classification', 'prior_qty'):
        assert k in intent
    assert intent['prior_qty'] == 3 and intent['qty'] == 7 and intent['side'] == 'BUY'
    assert oct(os.stat(tmp_path / ol.DEFAULT_FILENAME).st_mode & 0o777) == '0o600'


# ------------------------------------------------- 크래시 (실제 프로세스 사망)
def test_crash_after_intent_before_response(tmp_path, broker):
    """INTENT fsync 후 POST 도중 프로세스가 죽는 경우 → 재기동 시 UNCERTAIN, 추가 전송 0건."""
    script = textwrap.dedent(f"""
        import os, sys, datetime, threading
        sys.path.insert(0, {ROOT!r})
        from api.Kiwoom import Kiwoom
        from util import order_ledger as ol
        from util.time_helper import get_korea_time
        c = Kiwoom.__new__(Kiwoom)
        c.mock = True; c.base_url = 'http://127.0.0.1:{broker.port}'
        c.access_token = 'x'; c.token_expires_in = get_korea_time() + datetime.timedelta(hours=1)
        c.balance = {{}}; c.order = {{}}
        c.order_session = Kiwoom._build_order_session()
        c._order_ledger = ol.OrderLedger({str(tmp_path)!r}); c._order_ledger_lock = threading.Lock()
        real = c.order_session.post
        def die(*a, **k):
            real(*a, **k)          # 서버는 요청을 받는다
            os._exit(17)           # 응답 처리 전에 사망
        c.order_session.post = die
        c.send_order('t', '1001', 0, '{CODE}', 5, 1000, '00')
    """)
    p = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True, timeout=60)
    assert p.returncode == 17, p.stderr.decode()[-500:]
    assert broker.order_hits == 1
    assert [l['event'] for l in ledger_lines(tmp_path)] == ['INTENT']

    led = ol.OrderLedger(tmp_path)               # 새 boot_id → INTENT 잔류는 UNCERTAIN
    pend = led.latched()
    assert len(pend) == 1 and pend[0]['state'] == ol.UNCERTAIN
    c2 = make_client(tmp_path, broker.port, ledger=led)
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1


def test_crash_before_post_intent_only(tmp_path):
    led = ol.OrderLedger(tmp_path, boot_id='boot-a')
    iid, _ = led.begin_intent(CODE, 'SELL', 3, 0, '03', 3, 'kt10001')
    assert led.get(iid)['state'] == ol.INTENT
    led2 = ol.OrderLedger(tmp_path, boot_id='boot-b')
    assert led2.get(iid)['state'] == ol.UNCERTAIN
    assert led2.blocking_intent(CODE)['intent_id'] == iid
    assert ledger_lines(tmp_path)[-1]['event'] == 'INTENT'     # 읽을 때만 UNCERTAIN 간주 (원장에 임의 이벤트 추가 없음)


def test_concurrent_same_code_only_one_intent(tmp_path):
    led = ol.OrderLedger(tmp_path)
    results = []
    def go():
        results.append(led.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')[0])
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len([r for r in results if r]) == 1


# ======================================================= 원장 fail-closed (P1-3)
def _raw_ledger(tmp_path):
    return tmp_path / ol.DEFAULT_FILENAME


def test_short_write_then_enospc_sends_nothing(tmp_path, broker, monkeypatch):
    """전체 bytes 를 쓰지 못하면(부분 기록 후 ENOSPC) POST 0건, 부분 기록은 되돌려진다."""
    c = make_client(tmp_path, broker.port)
    real_write = os.write
    calls = {'n': 0}

    def short_then_fail(fd, data):
        calls['n'] += 1
        if calls['n'] == 1:
            return real_write(fd, data[: max(1, len(data) // 2)])    # short write
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(ol.os, 'write', short_then_fail)
    r = buy(c)
    monkeypatch.undo()
    assert r['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == 0
    raw = _raw_ledger(tmp_path).read_bytes() if _raw_ledger(tmp_path).exists() else b''
    assert raw == b'' or raw.endswith(b'\n')          # 반쪽 레코드가 남지 않음


def test_short_write_unrecoverable_poisons_ledger_and_restart_blocks(tmp_path, broker, monkeypatch):
    c = make_client(tmp_path, broker.port)
    real_write = os.write
    n = {'i': 0}

    def short_then_fail(fd, data):
        n['i'] += 1
        if n['i'] == 1:
            return real_write(fd, data[:20])
        raise OSError(28, 'ENOSPC')
    monkeypatch.setattr(ol.os, 'write', short_then_fail)
    monkeypatch.setattr(ol.os, 'ftruncate', lambda *a: (_ for _ in ()).throw(OSError(5, 'EIO')))
    assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    monkeypatch.undo()
    assert broker.order_hits == 0
    # 같은 프로세스: 이후 모든 주문 차단 (다른 종목 포함)
    assert buy(c, code='111111')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    # 재기동: 반쪽 레코드 → 손상 → 추가 주문 0건
    c2 = make_client(tmp_path, broker.port, ledger=ol.OrderLedger(tmp_path))
    assert c2._order_ledger.corrupt_reason
    assert buy(c2, code='222222')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == 0


def test_zero_length_write_is_failure(tmp_path, broker, monkeypatch):
    c = make_client(tmp_path, broker.port)
    monkeypatch.setattr(ol.os, 'write', lambda fd, data: 0)
    assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    monkeypatch.undo()
    assert broker.order_hits == 0


def test_fsync_failure_blocks_send_and_poisons(tmp_path, broker, monkeypatch):
    c = make_client(tmp_path, broker.port)
    monkeypatch.setattr(ol.os, 'fsync', lambda fd: (_ for _ in ()).throw(OSError(5, 'EIO')))
    assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    monkeypatch.undo()
    assert broker.order_hits == 0
    assert buy(c, code='111111')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'   # fsync 실패 후 상태 불신 → 계속 차단
    assert broker.order_hits == 0


def test_dir_fsync_failure_blocks_send(tmp_path, broker, monkeypatch):
    c = make_client(tmp_path, broker.port)
    real = os.fsync
    state = {'n': 0}

    def fsync(fd):
        state['n'] += 1
        if state['n'] == 2:           # 1: 파일, 2: 디렉터리
            raise OSError(5, 'EIO')
        return real(fd)
    monkeypatch.setattr(ol.os, 'fsync', fsync)
    assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    monkeypatch.undo()
    assert broker.order_hits == 0


def _good_ledger(tmp_path):
    led = ol.OrderLedger(tmp_path, boot_id='a')
    led.begin_intent(CODE, 'BUY', 1, 1000, '00', 0, 'kt10000')
    i2, _ = led.begin_intent('111111', 'BUY', 1, 1000, '00', 0, 'kt10000')
    led.mark_confirmed(i2, 'N1')
    return led


@pytest.mark.parametrize('corrupt', [
    'middle_garbage', 'torn_tail', 'unknown_schema', 'unknown_event', 'cleared_event', 'bad_field',
    'unknown_intent_transition', 'illegal_transition', 'duplicate_intent', 'missing_header',
    'header_midfile', 'non_object', 'bad_bind',
])
def test_corrupt_ledger_blocks_all_orders_after_restart(tmp_path, broker, corrupt):
    _good_ledger(tmp_path)
    path = _raw_ledger(tmp_path)
    lines = path.read_bytes().split(b'\n')[:-1]
    recs = [json.loads(l) for l in lines]     # [HEADER, BIND, INTENT a, INTENT b, CONFIRMED b]
    ia, ib = recs[2]['intent_id'], recs[3]['intent_id']
    raw_mode = False
    if corrupt == 'middle_garbage':
        lines.insert(2, b'{not json'); raw_mode = True
    elif corrupt == 'torn_tail':
        lines.append(b'{"v":2,"event":"CONFIR')
        path.write_bytes(b'\n'.join(lines))        # 개행 없는 끝줄
        lines = None
    elif corrupt == 'non_object':
        lines.append(b'[1,2,3]'); raw_mode = True
    else:
        if corrupt == 'unknown_schema':
            recs[2]['v'] = 3
        elif corrupt == 'unknown_event':
            recs.append({'v': 2, 'event': 'MYSTERY', 'intent_id': ia})
        elif corrupt == 'cleared_event':
            recs.append({'v': 2, 'event': 'CLEARED', 'intent_id': ia})
        elif corrupt == 'bad_field':
            recs[2]['qty'] = 'ten'
        elif corrupt == 'unknown_intent_transition':
            recs.append({'v': 2, 'event': 'CONFIRMED', 'intent_id': 'ghost'})
        elif corrupt == 'illegal_transition':      # 종결된 intent 에 또 전이
            recs.append({'v': 2, 'event': 'REJECTED', 'intent_id': ib})
        elif corrupt == 'duplicate_intent':
            recs.append(dict(recs[2]))
        elif corrupt == 'missing_header':
            recs = recs[1:]
        elif corrupt == 'header_midfile':
            recs.append(dict(recs[0]))
        elif corrupt == 'bad_bind':
            recs[1]['credential_id'] = ''
        reseal(path, recs)          # 체크섬은 유효하게 — 의미 검증 계층이 독립적으로 막는지 확인
        lines = None
    if lines is not None and raw_mode:
        path.write_bytes(b'\n'.join(lines) + b'\n')
    led = ol.OrderLedger(tmp_path)
    assert led.corrupt_reason, corrupt
    c = make_client(tmp_path, broker.port, ledger=led)
    for code in (CODE, '111111', '999999'):
        assert buy(c, code=code)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
        assert sell(c, code=code)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == 0
    assert c.reconcile_uncertain_orders() == {}       # 손상 시 대조로 해제하지 않음


def test_corruption_appearing_while_running_is_detected(tmp_path, broker):
    """기동 후 다른 주체가 원장을 손상시켜도 매 주문마다 재조회하므로 차단된다."""
    c = make_client(tmp_path, broker.port)
    assert buy(c, code='111111')['success']
    with open(_raw_ledger(tmp_path), 'ab') as f:
        f.write(b'garbage\n')
    assert buy(c, code='222222')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == 1


# ============================================== 계좌/모드 identity + flock (P1-4)
def test_mode_files_isolated_and_mode_mismatch_blocks(tmp_path):
    a = ol.OrderLedger(tmp_path, mode='mock', credential_secret='KEY-A', account_no='ACCT-1')
    b = ol.OrderLedger(tmp_path, mode='real', credential_secret='KEY-A', account_no='ACCT-1')
    assert a.path != b.path and a.path.name == 'order_intents.mock.jsonl'
    iid, _ = a.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    assert iid
    # 다른 모드(real)의 원장은 mock 의 미종결에 영향받지 않는다 (별개 환경)
    assert b.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')[0]
    text = a.path.read_text()
    assert 'KEY-A' not in text and 'ACCT-1' not in text                       # 원문 미기록
    # 파일을 다른 모드로 열면(복사·오설정) 손상과 동일하게 차단
    wrong = ol.OrderLedger(tmp_path, filename=a.path.name, mode='real', credential_secret='KEY-A')
    assert '모드 불일치' in (wrong.corrupt_reason or '')
    with pytest.raises(ol.LedgerCorruptError):
        wrong.begin_intent('333333', 'BUY', 1, 0, '03', 0, 'kt10000')


def test_two_ledger_objects_see_each_others_intent(tmp_path):
    l1 = ol.OrderLedger(tmp_path)
    l2 = ol.OrderLedger(tmp_path)           # 같은 파일, 별도 객체 (생성 시점엔 서로의 기록 없음)
    iid, blk = l1.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    assert iid and blk is None
    iid2, blk2 = l2.begin_intent(CODE, 'SELL', 1, 0, '03', 0, 'kt10001')    # 재조회로 발견 → 차단
    assert iid2 is None and blk2['intent_id'] == iid
    l1.mark_confirmed(iid, 'X1')
    iid3, _ = l2.begin_intent(CODE, 'SELL', 1, 0, '03', 0, 'kt10001')
    assert iid3


def test_many_threads_many_objects_one_intent(tmp_path):
    results = []

    def go():
        results.append(ol.OrderLedger(tmp_path).begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')[0])
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len([r for r in results if r]) == 1
    assert len(ledger_lines(tmp_path)) == 1


def test_multi_process_concurrent_orders_single_post(tmp_path, broker):
    """별도 프로세스 6개가 같은 종목에 동시에 주문 → 첫 주문이 불확실이면 브로커 POST 정확히 1건.
    (확정으로 종결된 뒤의 순차 주문은 정상 허용이므로, 경합 검증은 불확실 결과로 한다.)"""
    broker.mode = '503'

    script = textwrap.dedent(f"""
        import sys, datetime, threading, time
        sys.path.insert(0, {ROOT!r})
        from api.Kiwoom import Kiwoom
        from util import order_ledger as ol
        from util.time_helper import get_korea_time
        c = Kiwoom.__new__(Kiwoom)
        c.mock = True; c.base_url = 'http://127.0.0.1:{broker.port}'
        c.access_token = 'x'; c.token_expires_in = get_korea_time() + datetime.timedelta(hours=1)
        c._auth_lock = threading.Lock(); c._last_auth_attempt_ts = float('-inf'); c._last_auth_alert_ts = float('-inf')
        c._last_auth_ok = True; c._last_login_token = None; c._last_no_token_log_ts = float('-inf')
        c.balance = {{}}; c.order = {{}}
        c.order_session = Kiwoom._build_order_session()
        c._order_ledger = ol.OrderLedger({str(tmp_path)!r}, mode='mock', credential_secret='K'); c._order_ledger_lock = threading.Lock()
        while time.time() < float(sys.argv[1]): pass
        r = c.send_order('t', '1001', 0, '{CODE}', 5, 1000, '00')
        print('RESULT', r['success'], r.get('error_code'))
    """)
    start = time.time() + 3
    procs = [subprocess.Popen([sys.executable, '-I', '-c', script, str(start)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) for _ in range(6)]
    outs = [p.communicate(timeout=90) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1][-300:] for o in outs]
    results = [o[0].decode().split('RESULT')[1].split() for o in outs]
    assert sum(1 for r in results if r[1] == 'ORDER_UNCERTAIN') == 1, results
    assert sum(1 for r in results if r[1] == 'ORDER_BLOCKED_UNCERTAIN') == 5, results
    assert broker.order_hits == 1
    ev = [l['event'] for l in ledger_lines(tmp_path, 'order_intents.mock.jsonl')]
    assert ev == ['INTENT', 'UNCERTAIN']


def test_other_process_inflight_intent_blocks_this_process(tmp_path, broker):
    """다른 프로세스가 INTENT 를 쓰고 아직 결과 전인 동안 이 프로세스의 같은 종목 주문은 HTTP 0건."""
    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {ROOT!r})
        from util import order_ledger as ol
        ol.OrderLedger({str(tmp_path)!r}).begin_intent('{CODE}', 'BUY', 5, 1000, '00', 0, 'kt10000')
    """)
    assert subprocess.run([sys.executable, '-I', '-c', script], timeout=60).returncode == 0
    c = make_client(tmp_path, broker.port)         # 이 프로세스의 ledger 객체는 INTENT 이전에 생성됨
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 0


def test_flock_timeout_fails_closed(tmp_path, broker, monkeypatch):
    import fcntl
    c = make_client(tmp_path, broker.port)
    monkeypatch.setattr(ol, 'LOCK_TIMEOUT_SEC', 0.2)
    holder = os.open(str(c._order_ledger.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    finally:
        os.close(holder)
    assert broker.order_hits == 0


def test_kiwoom_ledger_is_per_mode_not_per_key(tmp_path, monkeypatch):
    monkeypatch.setenv('ORDER_LEDGER_DIR', str(tmp_path))
    k1 = Kiwoom.__new__(Kiwoom); k1.mock = True; k1.appkey = 'KEY-A'
    k2 = Kiwoom.__new__(Kiwoom); k2.mock = False; k2.appkey = 'KEY-A'
    k3 = Kiwoom.__new__(Kiwoom); k3.mock = True; k3.appkey = 'KEY-B'      # 키 교체
    p1, p2, p3 = (k._get_order_ledger().path for k in (k1, k2, k3))
    assert p1 != p2 and p1 == p3 and p1.parent == tmp_path


# ====================================================== 브로커 대조 (P1-2)
def latch_one(c, broker, qty=10, side='BUY'):
    broker.mode = '503'
    (buy if side == 'BUY' else sell)(c, qty=qty)
    broker.mode = 'ok'
    return c.get_uncertain_orders()[0]


def stub_queries(c, orders=None, execs=None, balance=None, ok=True, execs_ok=True):
    """ok: 미체결 조회 성공 여부, execs_ok: 체결내역 조회 완전성 (status['complete'])."""
    c.get_order = lambda *a, **k: (setattr(c, 'order_sync_ok', ok), orders or [])[1]

    def _execs(code, status=None, **k):
        if status is not None:
            status['complete'] = bool(execs_ok)
        return execs or []
    c.get_executions_for_code = _execs
    c.get_balance = lambda *a, **k: (setattr(c, 'balance_sync_ok', ok), balance if balance is not None else {})[1]


def now_hhmmss():
    return get_korea_time().strftime('%H%M%S')


def oo(**kw):
    o = {'종목코드': CODE, '주문구분': '+매수', '주문수량': 10, '주문가격': 1000, '주문번호': 'B1',
         '주문시간': now_hhmmss()}
    o.update(kw)
    return o


def ex(**kw):
    e = {'종목코드': CODE, '구분': '매수', '주문구분_원문': None, '주문수량': 10, '주문단가': 1000, '체결단가': 1000,
         '주문번호': 'E1', '주문시간': now_hhmmss(), '체결일자': get_korea_time().strftime('%Y%m%d')}
    e.update(kw)
    if e['주문구분_원문'] is None and '주문구분_원문' not in kw:
        e['주문구분_원문'] = '현금' + e['구분']
    return e


def test_reconcile_unique_open_order_confirms(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo()])
    assert c.reconcile_uncertain_orders() == {it['intent_id']: 'CONFIRMED'}
    assert c.get_uncertain_orders() == []
    last = ledger_lines(tmp_path)[-1]
    assert last['event'] == 'CONFIRMED' and last['order_no'] == 'B1' and last['source'] == 'reconcile:open_order'
    assert buy(c)['success'] is True


def test_reconcile_unique_execution_confirms_even_with_different_fill_price(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker, side='SELL', qty=4)
    stub_queries(c, execs=[ex(구분='매도', 주문수량=4, 체결단가=1010), ex(구분='매도', 주문수량=4, 체결단가=1010)])  # 같은 주문의 분할체결 2행
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


def test_balance_change_alone_never_confirms(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    c.balance = {CODE: {'보유수량': 5}}
    it = latch_one(c, broker, qty=10)
    stub_queries(c, balance={CODE: {'보유수량': 15}})        # 정확히 +10 이지만 수동 주문일 수 있음
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


@pytest.mark.parametrize('wrong', [
    {'주문수량': 9}, {'종목코드': '999999'}, {'주문구분': '-매도'}, {'주문가격': 1100}, {'주문가격': 900},
    {'주문시간': '000001'}, {'주문번호': ''},
])
def test_reconcile_open_order_mismatch_keeps_latch(tmp_path, broker, wrong):
    if wrong.get('주문시간') == '000001' and now_hhmmss() < '000100':
        pytest.skip('자정 직후')
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(**wrong)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


@pytest.mark.parametrize('wrong', [{'주문단가': 1001}, {'주문단가': 999}, {'주문단가': 0}, {'주문단가': None},
                                   {'구분': '매도'}, {'주문구분_원문': '현금매수취소'}, {'주문구분_원문': ''},
                                   {'주문구분_원문': '매수정정'},
                                   {'주문수량': 11}, {'주문번호': ''}, {'체결일자': None}, {'주문시간': ''}])
def test_reconcile_execution_mismatch_keeps_latch(tmp_path, broker, wrong):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)                          # 매수 지정가 1000: 원 주문가격이 다르면 자동 종결 금지
    stub_queries(c, execs=[ex(**wrong)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1


def test_reconcile_manual_fill_only_keeps_latch(tmp_path, broker):
    """수동 주문 체결(수량이 다른 타 주문)만 있는 경우 유지."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker, qty=10)
    stub_queries(c, orders=[oo(주문수량=3, 주문번호='M1')], execs=[ex(주문수량=7, 주문번호='M2')],
                 balance={CODE: {'보유수량': 10}})
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1


def test_reconcile_multiple_candidates_keeps_latch(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문번호='B1')], execs=[ex(주문번호='E1')])    # 서로 다른 주문번호 2개
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'AMBIGUOUS'
    assert len(c.get_uncertain_orders()) == 1
    stub_queries(c, orders=[oo(주문번호='B1'), oo(주문번호='B2')])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'AMBIGUOUS'
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


def test_reconcile_same_order_in_open_and_exec_is_single_candidate(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문번호='S1')], execs=[ex(주문번호='S1')])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


def test_reconcile_candidate_shared_by_two_intents_is_ambiguous(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it1 = latch_one(c, broker)
    broker.mode = '503'
    buy(c, code='111111')
    broker.mode = 'ok'
    stub_queries(c, orders=[oo(주문번호='B1'), oo(종목코드='111111', 주문번호='B1')])
    out = c.reconcile_uncertain_orders()
    assert set(out.values()) == {'AMBIGUOUS'}
    assert len(c.get_uncertain_orders()) == 2


def test_reconcile_inconclusive_when_query_failed(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, ok=False)
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'INCONCLUSIVE'
    assert len(c.get_uncertain_orders()) == 1


def test_reconcile_does_not_double_attribute_order_no(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    assert buy(c, qty=10)['order_no']                      # ORD1 로 이미 확정
    broker.mode = '503'
    buy(c, qty=10)
    stub_queries(c, orders=[oo(주문번호='ORD1')])
    assert list(c.reconcile_uncertain_orders().values()) == ['NOT_FOUND']


def test_market_order_reconcile_ignores_price(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = '503'
    c.send_order('t', '1001', 0, CODE, 10, 0, '03')
    broker.mode = 'ok'
    it = c.get_uncertain_orders()[0]
    stub_queries(c, orders=[oo(주문가격=0)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


# ===================================== 해제 경로 제거 (P1-1) + 불확실 시 HTTP 0건
def test_no_clear_uncertain_surface_anywhere():
    assert not hasattr(Kiwoom, 'clear_uncertain')
    assert not hasattr(ol.OrderLedger, 'clear')
    assert not hasattr(ol, 'CLEARED')
    for rel in ('main.py', 'util/env_approver.py', 'api/Kiwoom.py', 'util/order_ledger.py'):
        src = open(os.path.join(ROOT, rel), encoding='utf-8').read()
        assert 'clear_uncertain' not in src, rel
    import inspect
    from util.env_approver import EnvApprover
    assert 'clear_uncertain_callback' not in inspect.signature(EnvApprover.__init__).parameters


def test_no_message_can_release_latch(tmp_path, broker, monkeypatch):
    import util.env_approver as ea
    from util.env_approver import EnvApprover
    monkeypatch.setattr(ea, 'send_telegram_message', lambda *a, **k: None)
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    a = EnvApprover(bot_token='synthetic', approver_chat_id='111', approvals_dir=str(tmp_path / 'appr'))
    for text in (f"/clear_uncertain {it['intent_id']}", f"/clear_uncertain@bot {it['intent_id']}",
                 f"/approve {it['intent_id']}", f"/reject {it['intent_id']}"):
        a._handle_update({'message': {'chat': {'id': '111'}, 'from': {'id': '111'}, 'text': text}})
    assert len(c.get_uncertain_orders()) == 1
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


def test_repeated_calls_while_uncertain_send_zero_http(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = 'timeout'
    assert buy(c)['error_code'] == 'ORDER_UNCERTAIN'
    broker.mode = 'ok'
    hits = broker.order_hits
    for _ in range(25):
        assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
        assert sell(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == hits == 1


def test_uncertain_alert_has_no_release_hint(tmp_path, broker, _no_telegram):
    c = make_client(tmp_path, broker.port)
    broker.mode = '503'
    buy(c)
    assert _no_telegram and all('clear_uncertain' not in m for m in _no_telegram)


def test_ledger_has_no_released_state_and_unknown_state_after_crash_restart(tmp_path, broker):
    """주문 전송 직후 크래시 → 재기동: INTENT 잔류는 UNCERTAIN, 매수·매도 모두 HTTP 0건."""
    test_crash_after_intent_before_response(tmp_path, broker)
    c = make_client(tmp_path, broker.port)
    assert sell(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1



# =====================================================================================
# F14 2차 delta — P1-1 (계좌·모드 identity / host salt), P1-2 (seq·체크섬), P1-3 (증거 완전성), P2
# =====================================================================================
from util import host_salt  # noqa: E402


def mk(tmp_path, port, key, acct=None):
    """주어진 API 키·계좌로 클라이언트를 만든다. acct=None 이면 계좌 확인 불가(보수 경로)."""
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret=key, account_no=acct)
    c = make_client(tmp_path, port, ledger=led)
    c._fetch_account_no = lambda: acct
    return c


MOCK_FILE = 'order_intents.mock.jsonl'


def mock_bytes(tmp_path):
    return (tmp_path / MOCK_FILE).read_bytes()


# ------------------------------------------------------------------ host salt
def test_host_salt_created_0600_and_stable(tmp_path):
    s1 = host_salt.get_salt(tmp_path, ledger_exists=False)
    assert len(s1) == 32 and oct(os.stat(tmp_path / '.host_salt').st_mode & 0o777) == '0o600'
    assert host_salt.get_salt(tmp_path, ledger_exists=True) == s1
    assert not list(tmp_path.glob('.host_salt.*.tmp'))


def test_host_salt_missing_with_existing_ledger_fails_closed(tmp_path, broker):
    c = mk(tmp_path, broker.port, 'K', 'A1')
    broker.mode = '503'
    assert buy(c)['error_code'] == 'ORDER_UNCERTAIN'
    (tmp_path / '.host_salt').unlink()                      # salt 유실
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K', account_no='A1')
    assert 'host salt' in (led.corrupt_reason or '')
    assert not (tmp_path / '.host_salt').exists()           # 재생성하여 우회하지 않음
    c2 = make_client(tmp_path, broker.port, ledger=led)
    c2._fetch_account_no = lambda: 'A1'
    hits = broker.order_hits
    assert buy(c2, code='111111')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == hits


@pytest.mark.parametrize('content', ['', 'garbage', 'hs1:zz', 'hs1:' + '00' * 16, 'hs2:' + '00' * 32])
def test_host_salt_malformed_fails_closed(tmp_path, content):
    (tmp_path / '.host_salt').write_text(content)
    os.chmod(tmp_path / '.host_salt', 0o600)
    with pytest.raises(host_salt.HostSaltError):
        host_salt.get_salt(tmp_path, ledger_exists=False)
    assert ol.OrderLedger(tmp_path, mode='mock').corrupt_reason


def test_host_salt_permissive_mode_and_non_regular_fail_closed(tmp_path):
    host_salt.get_salt(tmp_path, ledger_exists=False)
    os.chmod(tmp_path / '.host_salt', 0o666)
    with pytest.raises(host_salt.HostSaltError):
        host_salt.get_salt(tmp_path, ledger_exists=True)
    (tmp_path / '.host_salt').unlink()
    (tmp_path / '.host_salt').mkdir()
    with pytest.raises(host_salt.HostSaltError):
        host_salt.get_salt(tmp_path, ledger_exists=True)


def test_replaced_salt_is_detected_by_header_salt_id(tmp_path):
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    led.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    (tmp_path / '.host_salt').unlink()
    host_salt.get_salt(tmp_path, ledger_exists=False)        # 다른 값의 새 salt (유효 형식)
    assert ol.OrderLedger(tmp_path, mode='mock', credential_secret='K').corrupt_reason


def test_host_salt_concurrent_creation_single_value(tmp_path):
    out = []
    ts = [threading.Thread(target=lambda: out.append(host_salt.get_salt(tmp_path, ledger_exists=False))) for _ in range(16)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(out) == 16 and len(set(out)) == 1


# ------------------------------------------- P1-1: 키 교체 / 계좌 identity
def test_key_rotation_same_account_keeps_uncertain_and_zero_post(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    broker.mode = '503'
    assert buy(c1)['error_code'] == 'ORDER_UNCERTAIN'
    broker.mode = 'ok'
    hits = broker.order_hits
    c2 = mk(tmp_path, broker.port, 'KEY-2', 'ACCT-1')          # 키 교체 + 재기동, 같은 계좌
    assert c2._order_ledger.path == c1._order_ledger.path
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert sell(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == hits                            # 추가 POST 0건
    assert buy(c2, code='111111')['success']                    # 다른 종목은 허용
    evs = [json.loads(l)['event'] for l in mock_bytes(tmp_path).decode().splitlines()]
    assert evs.count('BIND') == 2                               # 키 교체가 BIND 로 기록됨


def test_key_rotation_unknown_account_with_unresolved_blocks_everything(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    broker.mode = '503'
    buy(c1)
    broker.mode = 'ok'
    before, hits = mock_bytes(tmp_path), broker.order_hits
    c2 = mk(tmp_path, broker.port, 'KEY-2', None)               # 새 키 + 계좌 확인 불가
    for code in (CODE, '111111'):
        r = buy(c2, code=code)
        assert r['error_code'] == 'ORDER_BLOCKED_IDENTITY', r
        assert sell(c2, code=code)['error_code'] == 'ORDER_BLOCKED_IDENTITY'
    assert broker.order_hits == hits and mock_bytes(tmp_path) == before   # HTTP 0건, 원장 무변경
    # 계좌가 같음이 확인되면 같은 원장으로 복귀 → 해당 종목 latch 는 그대로, 다른 종목은 허용
    c2._fetch_account_no = lambda: 'ACCT-1'
    c2._last_account_probe_ts = float('-inf')
    assert buy(c2, code='111111')['success']
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


def test_key_rotation_other_account_with_unresolved_blocks(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    broker.mode = '503'
    buy(c1)
    broker.mode = 'ok'
    hits = broker.order_hits
    c2 = mk(tmp_path, broker.port, 'KEY-2', 'ACCT-2')
    assert buy(c2, code='111111')['error_code'] == 'ORDER_BLOCKED_IDENTITY'
    assert broker.order_hits == hits


def test_same_key_unknown_account_after_binding_is_allowed(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    assert buy(c1)['success']
    c2 = mk(tmp_path, broker.port, 'KEY-1', None)               # 같은 키, 계좌 조회만 실패
    assert buy(c2, code='111111')['success']


def test_rotation_without_unresolved_is_allowed_and_bound(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    assert buy(c1)['success']
    c2 = mk(tmp_path, broker.port, 'KEY-2', None)               # 미종결 없음 → 허용 (BIND 기록)
    assert buy(c2, code='111111')['success']
    recs = [json.loads(l) for l in mock_bytes(tmp_path).decode().splitlines()]
    assert [r['event'] for r in recs].count('BIND') == 2


def test_rotated_key_after_crash_restart_keeps_blocking(tmp_path):
    a = ol.OrderLedger(tmp_path, mode='mock', credential_secret='KEY-1', account_no='ACCT-1', boot_id='boot-a')
    a.begin_intent(CODE, 'BUY', 5, 1000, '00', 0, 'kt10000')       # POST 전/중 사망: INTENT 만 남음
    same = ol.OrderLedger(tmp_path, mode='mock', credential_secret='KEY-2', account_no='ACCT-1')
    assert same.begin_intent(CODE, 'SELL', 1, 0, '03', 0, 'kt10001')[1]['state'] == ol.UNCERTAIN
    unknown = ol.OrderLedger(tmp_path, mode='mock', credential_secret='KEY-3')
    with pytest.raises(ol.LedgerIdentityError):
        unknown.begin_intent('111111', 'BUY', 1, 0, '03', 0, 'kt10000')


def test_reconcile_refuses_evidence_when_account_unverified(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    it = latch_one(c1, broker)
    c2 = mk(tmp_path, broker.port, 'KEY-2', None)
    stub_queries(c2, orders=[oo()])
    assert c2.reconcile_uncertain_orders() == {it['intent_id']: 'INCONCLUSIVE'}
    assert len(c2.get_uncertain_orders()) == 1                  # 다른 계좌의 증거로 오확정되지 않음


def _legacy(tmp_path, name, recs, raw=None):
    p = tmp_path / name
    p.write_bytes(raw if raw is not None else b''.join((json.dumps(r) + '\n').encode() for r in recs))
    return p


V1_HDR = {'v': 1, 'event': 'HEADER', 'identity': 'mock:0123456789abcdef', 'ts': 'x'}
V1_INT = {'v': 1, 'event': 'INTENT', 'intent_id': 'old1', 'boot_id': 'b', 'ts': 'x', 'code': CODE, 'side': 'BUY',
          'qty': 3, 'price': 1000, 'classification': '00', 'prior_qty': 0, 'api_id': 'kt10000'}


@pytest.mark.parametrize('name,recs,raw', [
    ('order_intents.mock_0123456789abcdef.jsonl', [V1_HDR, V1_INT], None),                    # 구 v1: 미종결
    ('order_intents.jsonl', [dict(V1_HDR, identity='unbound'), V1_INT], None),                # 구 기본 파일(모드 불명)
    ('order_intents.mock_deadbeef.jsonl', None, b'{not json\n'),                              # 해석 불가
    ('order_intents.mock_cafe.jsonl', [V1_HDR, V1_INT, {'v': 1, 'event': 'UNCERTAIN', 'intent_id': 'old1'}], None),
])
def test_legacy_or_foreign_unresolved_ledger_blocks_new_ledger_without_loss(tmp_path, name, recs, raw):
    p = _legacy(tmp_path, name, recs, raw)
    before = p.read_bytes()
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K', account_no='A')
    with pytest.raises(ol.LedgerIdentityError):
        led.begin_intent('111111', 'BUY', 1, 0, '03', 0, 'kt10000')
    assert p.read_bytes() == before                              # 구 원장 무변경(상태 유실 없음)
    assert not led.path.exists()                                 # 신규 원장으로의 우회 없음


def test_legacy_terminal_only_and_other_mode_do_not_block(tmp_path):
    _legacy(tmp_path, 'order_intents.mock_aa.jsonl',
            [V1_HDR, V1_INT, {'v': 1, 'event': 'REJECTED', 'intent_id': 'old1'}])
    _legacy(tmp_path, 'order_intents.real_bb.jsonl',
            [dict(V1_HDR, identity='real:bb'), dict(V1_INT, intent_id='r1')])
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    assert led.begin_intent('111111', 'BUY', 1, 0, '03', 0, 'kt10000')[0]


def test_fetch_account_no_parsing(tmp_path):
    c = make_client(tmp_path, 1)
    for res, want in (({'return_code': 0, 'acctNo': ' 111;222 '}, '111;222'),
                      ({'return_code': 0, 'acctNo': '222,111'}, '111;222'),
                      ({'return_code': 0}, None), ({'return_code': 1, 'acctNo': '1'}, None),
                      ({'return_code': 0, 'acctNo': ''}, None), (None, None)):
        c._request = lambda *a, _r=res, **k: (_r, {})
        assert c._fetch_account_no() == want


def test_account_probe_is_throttled(tmp_path):
    c = make_client(tmp_path, 1)
    calls = []
    c._fetch_account_no = lambda: calls.append(1)
    for _ in range(5):
        c._ensure_account_identity(c._order_ledger)
    assert len(calls) == 1


# ------------------------------------------- P1-2: seq / 체크섬
def _two_intents_file(tmp_path):
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    ia, _ = led.begin_intent(CODE, 'BUY', 10, 1000, '00', 0, 'kt10000')
    led.mark_uncertain(ia, 'T')
    ib, _ = led.begin_intent('111111', 'SELL', 4, 0, '03', 0, 'kt10001')
    led.mark_confirmed(ib, 'N1')
    return led, ia, ib


def _lines(tmp_path):
    return mock_bytes(tmp_path).split(b'\n')[:-1]


def _rewrite(tmp_path, items):
    (tmp_path / MOCK_FILE).write_bytes(b'\n'.join(
        i if isinstance(i, bytes) else json.dumps(i, separators=(',', ':'), ensure_ascii=False).encode()
        for i in items) + b'\n')


def _idx(recs, event, n=0):
    return [i for i, r in enumerate(recs) if r['event'] == event][n]


@pytest.mark.parametrize('what', [
    'uncertain_to_confirmed', 'uncertain_to_rejected', 'code_changed', 'qty_changed', 'side_changed',
    'order_no_added', 'ts_changed', 'ck_removed', 'seq_changed_only',
    'middle_record_deleted', 'records_swapped', 'record_duplicated', 'first_intent_deleted',
    'unkeyed_sha256_recomputed',
])
def test_content_tamper_missing_or_reordered_records_block_everything(tmp_path, broker, what):
    _, ia, ib = _two_intents_file(tmp_path)
    recs = [json.loads(l) for l in _lines(tmp_path)]    # H0 BIND1 INTENTa2 UNCERTAINa3 INTENTb4 CONFIRMEDb5
    u = _idx(recs, 'UNCERTAIN')
    if what == 'uncertain_to_confirmed':
        recs[u]['event'] = 'CONFIRMED'
    elif what == 'uncertain_to_rejected':
        recs[u]['event'] = 'REJECTED'
    elif what == 'code_changed':
        recs[_idx(recs, 'INTENT')]['code'] = '999999'
    elif what == 'qty_changed':
        recs[_idx(recs, 'INTENT')]['qty'] = 1
    elif what == 'side_changed':
        recs[_idx(recs, 'INTENT')]['side'] = 'SELL'
    elif what == 'order_no_added':
        recs[u]['order_no'] = 'FAKE'
    elif what == 'ts_changed':
        recs[_idx(recs, 'INTENT')]['ts'] = '2020-01-01T00:00:00+09:00'
    elif what == 'ck_removed':
        del recs[u]['ck']
    elif what == 'seq_changed_only':
        recs[u]['seq'] = 99
    elif what == 'middle_record_deleted':
        del recs[u]                                      # seq 단절
    elif what == 'records_swapped':
        recs[2], recs[3] = recs[3], recs[2]
    elif what == 'record_duplicated':
        recs.insert(u, dict(recs[u]))
    elif what == 'first_intent_deleted':
        del recs[2:4]
    elif what == 'unkeyed_sha256_recomputed':           # salt 없이 sha256 으로 체크섬을 다시 계산한 위조
        import hashlib
        recs[u]['event'] = 'CONFIRMED'
        prev = recs[u - 1]['ck']
        body = {k: v for k, v in recs[u].items() if k != 'ck'}
        recs[u]['ck'] = hashlib.sha256((prev + '|' + ol._canon(body)).encode()).hexdigest()
    _rewrite(tmp_path, recs)
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    assert led.corrupt_reason, what
    c = make_client(tmp_path, broker.port, ledger=led)
    for code in (CODE, '111111', '222222'):
        assert buy(c, code=code)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
        assert sell(c, code=code)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    assert broker.order_hits == 0
    assert c.reconcile_uncertain_orders() == {}


@pytest.mark.parametrize('seqs_fn', [lambda n: [i if i < 3 else i + 1 for i in range(n)],      # 중간 단절
                                     lambda n: [0] + [i + 1 for i in range(1, n)],              # 첫 seq 이후 단절
                                     lambda n: [i + 1 for i in range(n)],                       # 0 에서 시작하지 않음
                                     lambda n: [0, 1, 2, 2] + list(range(4, n))])               # 중복 seq
def test_seq_layer_detects_gap_even_when_checksums_are_valid(tmp_path, seqs_fn):
    """체크섬을 맞게 다시 계산해도(키 보유 시) seq 단절은 독립 계층으로 탐지된다."""
    _two_intents_file(tmp_path)
    recs = [json.loads(l) for l in _lines(tmp_path)]
    reseal(tmp_path / MOCK_FILE, recs, seqs=seqs_fn(len(recs)))
    assert 'seq' in (ol.OrderLedger(tmp_path, mode='mock', credential_secret='K').corrupt_reason or '')


def test_records_carry_contiguous_seq_and_chained_ck(tmp_path):
    _two_intents_file(tmp_path)
    recs = [json.loads(l) for l in _lines(tmp_path)]
    assert [r['seq'] for r in recs] == list(range(len(recs)))
    assert len({r['ck'] for r in recs}) == len(recs) and all(len(r['ck']) == 64 for r in recs)
    assert ol.OrderLedger(tmp_path, mode='mock', credential_secret='K').corrupt_reason is None


def test_tamper_detected_while_running(tmp_path, broker):
    c = mk(tmp_path, broker.port, 'K', 'A1')
    assert buy(c, code='111111')['success']
    recs = [json.loads(l) for l in _lines(tmp_path)]
    recs[_idx(recs, 'INTENT')]['qty'] = 999
    _rewrite(tmp_path, recs)
    assert buy(c, code='222222')['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'


def test_limits_documented_tail_truncation_and_full_rollback_are_not_detected(tmp_path):
    """seq/체크섬만으로는 꼬리 절단·전체 롤백을 검출할 수 없다 — 과장 주장 방지를 위한 명시적 한계 테스트."""
    led = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    led.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    snapshot = mock_bytes(tmp_path)
    led.begin_intent('111111', 'BUY', 1, 0, '03', 0, 'kt10000')
    (tmp_path / MOCK_FILE).write_bytes(snapshot)                 # 온전한 과거 시점으로 롤백
    rolled = ol.OrderLedger(tmp_path, mode='mock', credential_secret='K')
    assert rolled.corrupt_reason is None                        # 탐지 불가(알려진 한계)
    assert rolled.blocking_intent('111111') is None


# ------------------------------------------- P1-3: 증거 조회 완전성
def test_single_open_candidate_with_failed_execution_query_is_inconclusive(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo()], execs_ok=False)               # 미체결 후보 1개 + 체결조회 실패
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'INCONCLUSIVE'
    assert len(c.get_uncertain_orders()) == 1
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert ledger_lines(tmp_path)[-1]['event'] == 'UNCERTAIN'    # CONFIRMED 기록 없음


def test_single_execution_candidate_with_failed_open_order_query_is_inconclusive(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, execs=[ex()], ok=False)                      # 체결 후보 1개 + 미체결조회 실패 (역방향)
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'INCONCLUSIVE'
    assert len(c.get_uncertain_orders()) == 1


def test_incomplete_evidence_never_confirms_even_for_unique_candidate_in_both(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문번호='S1')], execs=[ex(주문번호='S1')], ok=False, execs_ok=False)
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'INCONCLUSIVE'


def test_second_candidate_hidden_by_failed_query_cannot_close_latch(tmp_path, broker):
    """후보 1개만 보이지만 다른 조회 실패로 두 번째 후보를 못 본 상태 = 유일성 미증명."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문번호='B1')], execs=[], execs_ok=False)
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'INCONCLUSIVE'
    stub_queries(c, orders=[oo(주문번호='B1')], execs=[ex(주문번호='E9')], execs_ok=True)   # 완전 조회 → 복수 후보
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'AMBIGUOUS'


def test_executions_queried_once_per_code_and_date_and_peer_incompleteness(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    broker.mode = '503'
    buy(c, qty=10); buy(c, code='111111', qty=10)
    broker.mode = 'ok'
    calls = []
    def _execs(code, status=None, **k):
        calls.append(code)
        status['complete'] = True
        return [ex(종목코드=code, 주문번호='E-' + code)]
    c.get_order = lambda *a, **k: (setattr(c, 'order_sync_ok', True), [])[1]
    c.get_executions_for_code = _execs
    out = c.reconcile_uncertain_orders()
    assert sorted(calls) == [CODE, '111111'] and set(out.values()) == {'CONFIRMED'}


def test_get_executions_for_code_completeness_flag(tmp_path):
    c = make_client(tmp_path, 1)
    row = {'ord_no': '1', 'stk_cd': CODE, 'io_tp_nm': '+매수', 'ord_qty': '10', 'ord_uv': '1000', 'cntr_qty': '0',
           'cntr_uv': '0', 'ord_tm': '090000'}
    def run(pages, **kw):
        it = iter(pages)
        c._request = lambda *a, **k: next(it)
        st = {}
        rows = c.get_executions_for_code(CODE, ord_dt='20261202', status=st, retry_delay=0, **kw)
        return rows, st['complete']
    ok = ({'acnt_ord_cntr_prps_dtl': [row]}, {'cont-yn': 'N'})
    rows, complete = run([ok, ok, ok])
    assert complete is True and rows[0]['주문단가'] == 1000 and rows[0]['주문구분_원문'] == '+매수'
    fail = ({'return_code': 9}, {})
    assert run([ok, fail, fail, fail])[1] is False                          # 이후 페이지 실패
    assert run([fail, fail, fail])[1] is False                              # 첫 페이지 실패
    more = ({'acnt_ord_cntr_prps_dtl': [row]}, {'cont-yn': 'Y', 'next-key': 'k'})
    assert run([more] * 5, max_loops=2)[1] is False                         # 상한 도달(남은 페이지 가능)
    nofield = dict(row); del nofield['ord_uv']
    rows, _ = run([({'acnt_ord_cntr_prps_dtl': [nofield]}, {'cont-yn': 'N'})] * 3)
    assert rows[0]['주문단가'] is None


# ------------------------------------------- P2: L5 규칙
@pytest.mark.parametrize('delta,expect', [(-3, 'NOT_FOUND'), (-2, 'CONFIRMED'), (0, 'CONFIRMED'),
                                          (120, 'CONFIRMED'), (121, 'NOT_FOUND'), (600, 'NOT_FOUND')])
def test_l5_time_window_boundaries(tmp_path, broker, delta, expect):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    base = datetime.datetime.fromisoformat(it['ts'])
    if base.hour == 23 or (base.hour == 0 and base.minute < 5):
        pytest.skip('자정 근처')
    # 시각 비교는 초 단위(의도 시각의 초 해상도)
    isec = base.hour * 3600 + base.minute * 60 + base.second
    t = isec + delta
    hhmmss = f'{t // 3600:02d}{t % 3600 // 60:02d}{t % 60:02d}'
    stub_queries(c, orders=[oo(주문시간=hhmmss)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == expect
    stub_queries(c, execs=[ex(주문시간=hhmmss)])
    if expect == 'NOT_FOUND':
        assert c.reconcile_uncertain_orders()[it['intent_id']] == expect


@pytest.mark.parametrize('label,expect', [('+매수', 'CONFIRMED'), ('매수', 'CONFIRMED'), ('현금매수', 'CONFIRMED'),
                                          (' +매수 ', 'CONFIRMED'), ('매수정정', 'NOT_FOUND'), ('매수취소', 'NOT_FOUND'),
                                          ('-매도', 'NOT_FOUND'), ('신용매수', 'NOT_FOUND'), ('+매수취소확인', 'NOT_FOUND'),
                                          ('', 'NOT_FOUND')])
def test_l5_side_label_must_match_exactly_open_orders(tmp_path, broker, label, expect):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문구분=label)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == expect


def test_l5_limit_execution_uses_original_order_price_not_fill_price(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, execs=[ex(주문단가=1000, 체결단가=990)])     # 체결가는 한도 이내지만 원 주문가격과 같아야 함 → 일치
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


def test_l5_limit_execution_without_order_price_field_is_never_auto_closed(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, execs=[ex(주문단가=None, 체결단가=1000)])    # 체결단가가 한도와 같아도 필드 부족 → 종결 금지
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    stub_queries(c, orders=[oo(주문가격=None)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'


@pytest.mark.parametrize('missing', ['주문시간', '종목코드', '주문번호', '주문수량', '주문구분'])
def test_l5_missing_open_order_fields_never_auto_close(tmp_path, broker, missing):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    o = oo(); del o[missing]
    stub_queries(c, orders=[o])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1


def test_manual_order_same_conditions_but_outside_window_or_other_side_keeps_latch(tmp_path, broker):
    """수동주문이 종목·수량·가격이 같아도 시각 창 밖이거나 구분이 다르면 자동 종결 금지."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    base = datetime.datetime.fromisoformat(it['ts'])
    if base.hour >= 23 or base.hour == 0:
        pytest.skip('자정 근처')
    late = (base + datetime.timedelta(seconds=300)).strftime('%H%M%S')
    stub_queries(c, orders=[oo(주문번호='M1', 주문시간=late), oo(주문번호='M2', 주문구분='-매도')],
                 execs=[ex(주문번호='M3', 주문시간=late), ex(주문번호='M4', 구분='매도')])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1


def test_manual_order_identical_in_window_next_to_bot_order_is_ambiguous(tmp_path, broker):
    """수동 주문이 봇 주문과 모든 조건이 같은 창 안에 있으면 후보가 2개 → 유일성 미증명 → latch 유지."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo(주문번호='BOT1'), oo(주문번호='MANUAL1')])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'AMBIGUOUS'
    assert len(c.get_uncertain_orders()) == 1


# ------------------------------------------- P2: redirect 전체 매트릭스 + 원문 미로그
REDIR_LOCS = {
    'same_origin_path': lambda b, o: '/redirected',
    'cross_origin_host': lambda b, o: f'http://localhost:{o.port}/SECRET-LOC-TOKEN',
    'cross_origin_port': lambda b, o: f'http://127.0.0.1:{o.port}/SECRET-LOC-TOKEN',
    'scheme_downgrade': lambda b, o: f'http://127.0.0.1:{o.port}/SECRET-LOC-TOKEN',   # https→http 로 해석될 수 있는 절대 URL
    'scheme_upgrade': lambda b, o: f'https://127.0.0.1:{o.port}/SECRET-LOC-TOKEN',
    'loop_to_self': lambda b, o: '/api/dostk/ordr?SECRET-LOC-TOKEN=1',
    'none': lambda b, o: None,
}


@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
@pytest.mark.parametrize('variant', list(REDIR_LOCS))
def test_redirect_matrix_single_post_no_follow_no_raw_logging(tmp_path, broker, caplog, _no_telegram, status, variant):
    other = MockBroker()                                   # 다른 origin 의 수신 서버
    try:
        broker.mode = 'redir'
        broker.redir = (status, REDIR_LOCS[variant](broker, other))
        c = make_client(tmp_path, broker.port)
        with caplog.at_level('DEBUG'):
            r = buy(c)
        assert r['error_code'] == 'ORDER_UNCERTAIN' and r['success'] is False
        assert broker.order_hits == 1 and broker.redirect_hits == 0
        assert other.order_hits == 0 and other.redirect_hits == 0 and other.other_hits == 0   # 따라가지 않음
        assert len(c.get_uncertain_orders()) == 1
        blob = caplog.text + json.dumps(r, ensure_ascii=False, default=str) + ' '.join(_no_telegram) \
            + (tmp_path / ol.DEFAULT_FILENAME).read_text(encoding='utf-8')
        for token in ('SECRET-LOC-TOKEN', 'SECRET-BODY-TOKEN', 'SECRET-HDR-TOKEN', 'Location'):
            assert token not in blob, (status, variant, token)
        hits = broker.order_hits
        assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN' and broker.order_hits == hits
    finally:
        other.close()


# ------------------------------------------- P2: 브로커 접수 성공·로컬 확정 기록 실패
def test_broker_accepted_but_local_confirm_write_failed_is_distinguished_and_blocks(tmp_path, broker, _no_telegram, monkeypatch):
    c = make_client(tmp_path, broker.port)
    led = c._order_ledger
    real = led._append_locked
    calls = {'n': 0}

    def flaky(recs):
        calls['n'] += 1
        if calls['n'] >= 2:                      # INTENT(+HEADER/BIND) 기록은 성공, CONFIRMED 기록만 실패
            raise ol.LedgerWriteError('disk full')
        return real(recs)
    monkeypatch.setattr(led, '_append_locked', flaky)
    r = buy(c)
    assert r['success'] is True and r['order_no'] and r['ledger_confirm_failed'] is True
    assert 'warning' in r and c.order[CODE]['주문번호'] == r['order_no']      # 실제 접수된 주문은 추적
    assert any('로컬 확정 기록 실패' in m and r['order_no'] in m for m in _no_telegram)
    monkeypatch.undo()
    hits = broker.order_hits
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'                 # 차단 유지
    assert sell(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == hits == 1
    assert ledger_lines(tmp_path)[-1]['event'] == 'INTENT'


def test_confirm_success_has_no_failure_flag(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    r = buy(c)
    assert r['success'] and 'ledger_confirm_failed' not in r


# ------------------------------------------- 추가 Mock E2E
def test_e2e_crash_after_send_then_restart_with_rotated_key_same_account(tmp_path, broker):
    """주문 전송 직후 크래시(응답 유실) → 키 교체 + 재기동: 같은 계좌면 UNCERTAIN 유지, 추가 POST 0건."""
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    broker.mode = 'timeout'
    assert buy(c1)['error_code'] == 'ORDER_UNCERTAIN'
    broker.mode = 'ok'
    c2 = mk(tmp_path, broker.port, 'KEY-2', 'ACCT-1')
    for _ in range(5):
        assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
        assert sell(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == 1


def test_e2e_manual_balance_change_does_not_confirm_after_key_rotation(tmp_path, broker):
    c1 = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    c1.balance = {CODE: {'보유수량': 5}}
    it = latch_one(c1, broker, qty=10)
    c2 = mk(tmp_path, broker.port, 'KEY-2', 'ACCT-1')
    stub_queries(c2, balance={CODE: {'보유수량': 15}})
    assert c2.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


def test_e2e_multi_process_concurrent_after_key_rotation_single_post(tmp_path, broker):
    """키가 서로 다른 프로세스 6개가 같은 계좌·종목에 동시에 주문 → 브로커 POST 정확히 1건."""
    broker.mode = '503'
    script = textwrap.dedent(f"""
        import sys, datetime, threading, time
        sys.path.insert(0, {ROOT!r})
        from api.Kiwoom import Kiwoom
        from util import order_ledger as ol
        from util.time_helper import get_korea_time
        c = Kiwoom.__new__(Kiwoom)
        c.mock = True; c.base_url = 'http://127.0.0.1:{broker.port}'
        c.access_token = 'x'; c.token_expires_in = get_korea_time() + datetime.timedelta(hours=1)
        c._auth_lock = threading.Lock(); c._last_auth_attempt_ts = float('-inf'); c._last_auth_alert_ts = float('-inf')
        c._last_auth_ok = True; c._last_login_token = None; c._last_no_token_log_ts = float('-inf')
        c.balance = {{}}; c.order = {{}}
        c.order_session = Kiwoom._build_order_session()
        key = 'KEY-' + sys.argv[2]
        c._order_ledger = ol.OrderLedger({str(tmp_path)!r}, mode='mock', credential_secret=key, account_no='ACCT-1')
        c._order_ledger_lock = threading.Lock()
        c._fetch_account_no = lambda: 'ACCT-1'
        while time.time() < float(sys.argv[1]): pass
        r = c.send_order('t', '1001', 0, '{CODE}', 5, 1000, '00')
        print('RESULT', r['success'], r.get('error_code'))
    """)
    start = time.time() + 3
    procs = [subprocess.Popen([sys.executable, '-I', '-c', script, str(start), str(i)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) for i in range(6)]
    outs = [p.communicate(timeout=90) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1][-300:] for o in outs]
    results = [o[0].decode().split('RESULT')[1].split() for o in outs]
    assert sum(1 for r in results if r[1] == 'ORDER_UNCERTAIN') == 1, results
    assert sum(1 for r in results if r[1] == 'ORDER_BLOCKED_UNCERTAIN') == 5, results
    assert broker.order_hits == 1
    recs = [json.loads(l) for l in mock_bytes(tmp_path).decode().splitlines()]
    assert [r['seq'] for r in recs] == list(range(len(recs)))                # 동시 기록에서도 seq 연속·체크섬 유효


def test_e2e_disk_full_after_bind_is_rolled_back_and_sends_nothing(tmp_path, broker, monkeypatch):
    c = mk(tmp_path, broker.port, 'KEY-1', 'ACCT-1')
    real_write = os.write
    def full(fd, data):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(os, 'write', full)
    assert buy(c)['error_code'] == 'ORDER_LEDGER_UNAVAILABLE'
    monkeypatch.setattr(os, 'write', real_write)
    assert broker.order_hits == 0
    assert buy(c)['success'] is True                                         # 일시 장애 후 복구 시 정상 (부분 기록 없음)


# =============================================================== F14 3차 delta
# P1-1: 귀속 미증명 → 자동 종결 금지 (프로덕션 기본값 = 스위치 OFF)
@pytest.mark.attribution_default_off
def test_default_switch_is_off():
    assert kiwoom_module.ORDER_AUTO_RECONCILE_ENABLED is False


@pytest.mark.attribution_default_off
def test_manual_order_with_identical_conditions_does_not_close_latch(tmp_path, broker):
    """봇 주문이 UNCERTAIN 으로 남은 뒤, 같은 조건의 수동 주문 1건(미체결·체결 양쪽)이 보여도 자동 종결 0건, latch 유지."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[oo()], execs=[ex()])      # 종목·방향·수량·가격·시각이 모두 같은 단일 후보
    assert c.reconcile_uncertain_orders() == {it['intent_id']: 'ATTRIBUTION_UNPROVEN'}
    assert [i['intent_id'] for i in c.get_uncertain_orders()] == [it['intent_id']]
    assert ledger_lines(tmp_path)[-1]['event'] == 'UNCERTAIN'
    hits = broker.order_hits
    for _ in range(3):
        assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'
    assert broker.order_hits == hits                    # HTTP 전송 0건


@pytest.mark.attribution_default_off
def test_reconcile_default_off_sends_no_http_queries(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    latch_one(c, broker)
    def boom(*a, **k):
        raise AssertionError('귀속 미증명 상태에서 증거 조회를 하면 안 된다')
    c.get_order = boom
    c.get_executions_for_code = boom
    other = broker.other_hits
    assert list(c.reconcile_uncertain_orders().values()) == ['ATTRIBUTION_UNPROVEN']
    assert broker.other_hits == other


@pytest.mark.attribution_default_off
def test_restart_with_default_off_keeps_latch(tmp_path, broker):
    c1 = make_client(tmp_path, broker.port)
    latch_one(c1, broker)
    c2 = make_client(tmp_path, broker.port, ledger=ol.OrderLedger(tmp_path))
    stub_queries(c2, orders=[oo()])
    c2.reconcile_uncertain_orders()
    hits = broker.order_hits
    assert buy(c2)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN' and broker.order_hits == hits


# P1-2: 거래일 증거 — 요청 필터(ord_dt)를 응답 증거로 쓰지 않는다
def test_execution_without_response_date_never_gets_request_filter_date(tmp_path):
    c = make_client(tmp_path, 1)
    row = {'ord_no': '1', 'stk_cd': CODE, 'io_tp_nm': '+매수', 'ord_qty': '10', 'ord_uv': '1000', 'cntr_qty': '10',
           'cntr_uv': '1000', 'ord_tm': '090000'}
    c._request = lambda *a, **k: ({'acnt_ord_cntr_prps_dtl': [row]}, {'cont-yn': 'N'})
    st = {}
    rows = c.get_executions_for_code(CODE, ord_dt='20261202', status=st, retry_delay=0)
    assert rows and rows[0]['체결일자'] is None
    row2 = dict(row, ord_dt='20261201')
    c._request = lambda *a, **k: ({'acnt_ord_cntr_prps_dtl': [row2]}, {'cont-yn': 'N'})
    assert c.get_executions_for_code(CODE, ord_dt='20261202', retry_delay=0)[0]['체결일자'] == '20261201'


def test_past_trading_day_order_never_confirms_even_with_switch_on(tmp_path, broker):
    """스위치가 켜져 있어도: 응답 일자가 과거거나 없으면 같은 조건 체결 행으로 확정하지 않는다."""
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    past = (get_korea_time() - datetime.timedelta(days=3)).strftime('%Y%m%d')
    stub_queries(c, execs=[ex(체결일자=past)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    stub_queries(c, execs=[ex(체결일자=None)])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert c.get_uncertain_orders()


# P1-2: 계좌 identity — ka00001 응답 필수 증거 누락/불일치 → 차단
@pytest.mark.parametrize('resp', [
    None, {'return_code': 0}, {'return_code': 0, 'acctNo': ''}, {'return_code': 0, 'acctNo': 123},
    {'return_code': 1, 'acctNo': 'A1'}, {'acctNo': 'A1'}, {'return_code': 0, 'acctNo': ' ; '},
])
def test_account_probe_missing_or_malformed_evidence_yields_no_identity(tmp_path, resp):
    c = make_client(tmp_path, 1)
    c._request = lambda *a, **k: (resp, {})
    assert c._fetch_account_no() is None


def _latched_with_account(tmp_path, broker, acct='ACCT-1'):
    c1 = mk(tmp_path, broker.port, 'KEY-1', acct)
    broker.mode = 'timeout'
    assert buy(c1)['error_code'] == 'ORDER_UNCERTAIN'
    broker.mode = 'ok'


@pytest.mark.parametrize('acct', ['ACCT-2', None])
def test_account_mismatch_or_missing_evidence_blocks_orders(tmp_path, broker, acct):
    _latched_with_account(tmp_path, broker)
    c2 = mk(tmp_path, broker.port, 'KEY-2', acct)
    hits = broker.order_hits
    for code in (CODE, '111111'):
        assert buy(c2, code=code)['success'] is False
    assert broker.order_hits == hits                      # HTTP 전송 0건


# P2: salt 권한 0600 강제
@pytest.mark.parametrize('mode', [0o640, 0o604, 0o644, 0o660, 0o666, 0o400, 0o700, 0o601])
def test_host_salt_requires_exactly_0600(tmp_path, mode):
    host_salt.get_salt(tmp_path, ledger_exists=False)
    os.chmod(tmp_path / '.host_salt', mode)
    with pytest.raises(host_salt.HostSaltError):
        host_salt.get_salt(tmp_path, ledger_exists=True)
    assert ol.OrderLedger(tmp_path, mode='mock').corrupt_reason


def test_host_salt_created_0600_even_with_restrictive_umask(tmp_path):
    old = os.umask(0o277)
    try:
        host_salt.get_salt(tmp_path, ledger_exists=False)
    finally:
        os.umask(old)
    assert oct(os.stat(tmp_path / '.host_salt').st_mode & 0o777) == '0o600'
    host_salt.get_salt(tmp_path, ledger_exists=True)


# P2: CONFIRMED 전이 ↔ 반환·알림 정합성
def test_order_state_matches_ledger_record(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    r = buy(c)
    assert r['success'] and r['order_state'] == 'CONFIRMED'
    assert ledger_lines(tmp_path)[-1]['event'] == 'CONFIRMED'


def test_accepted_but_unrecorded_is_distinguished_from_confirmed(tmp_path, broker, monkeypatch, _no_telegram):
    c = make_client(tmp_path, broker.port)
    led = c._order_ledger
    real = led._append_locked
    def flaky(recs):
        if any(r.get('event') == 'CONFIRMED' for r in recs):
            raise ol.LedgerWriteError('disk full')
        return real(recs)
    monkeypatch.setattr(led, '_append_locked', flaky)
    r = buy(c)
    assert r['success'] is True and r['order_state'] == 'ACCEPTED_UNRECORDED' and r['ledger_confirm_failed'] is True
    assert ledger_lines(tmp_path)[-1]['event'] == 'INTENT'
