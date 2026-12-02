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


# ----------------------------------------------------------------- mock server
class MockBroker:
    """모드별로 응답을 바꾸는 로컬 주문 서버. 주문 경로(/api/dostk/ordr) 수신 횟수를 센다."""

    def __init__(self):
        self.mode = 'ok'
        self.order_hits = 0
        self.redirect_hits = 0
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


def ledger_lines(tmp_path):
    recs = [json.loads(l) for l in (tmp_path / ol.DEFAULT_FILENAME).read_text(encoding='utf-8').splitlines()]
    assert recs[0]['event'] == 'HEADER'
    return recs[1:]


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
    'header_midfile', 'non_object',
])
def test_corrupt_ledger_blocks_all_orders_after_restart(tmp_path, broker, corrupt):
    _good_ledger(tmp_path)
    path = _raw_ledger(tmp_path)
    lines = path.read_bytes().split(b'\n')[:-1]
    recs = [json.loads(l) for l in lines]
    enc = lambda r: json.dumps(r).encode()
    if corrupt == 'middle_garbage':
        lines.insert(2, b'{not json')
    elif corrupt == 'torn_tail':
        lines.append(b'{"v":1,"event":"CONFIR')
        path.write_bytes(b'\n'.join(lines))        # 개행 없는 끝줄
        lines = None
    elif corrupt == 'unknown_schema':
        recs[1]['v'] = 2; lines[1] = enc(recs[1])
    elif corrupt == 'unknown_event':
        lines.append(enc({'v': 1, 'event': 'MYSTERY', 'intent_id': recs[1]['intent_id']}))
    elif corrupt == 'cleared_event':
        lines.append(enc({'v': 1, 'event': 'CLEARED', 'intent_id': recs[1]['intent_id']}))
    elif corrupt == 'bad_field':
        recs[1]['qty'] = 'ten'; lines[1] = enc(recs[1])
    elif corrupt == 'unknown_intent_transition':
        lines.append(enc({'v': 1, 'event': 'CONFIRMED', 'intent_id': 'ghost'}))
    elif corrupt == 'illegal_transition':      # 종결된 intent 에 또 전이
        lines.append(enc({'v': 1, 'event': 'REJECTED', 'intent_id': recs[2]['intent_id']}))
    elif corrupt == 'duplicate_intent':
        lines.append(lines[1])
    elif corrupt == 'missing_header':
        lines = lines[1:]
    elif corrupt == 'header_midfile':
        lines.append(lines[0])
    elif corrupt == 'non_object':
        lines.append(b'[1,2,3]')
    if lines is not None:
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
def test_identity_isolated_files_and_mismatch_blocks(tmp_path):
    a = ol.OrderLedger(tmp_path, identity=ol.make_identity('mock', 'KEY-A'))
    b = ol.OrderLedger(tmp_path, identity=ol.make_identity('real', 'KEY-A'))
    c = ol.OrderLedger(tmp_path, identity=ol.make_identity('mock', 'KEY-B'))
    assert len({a.path, b.path, c.path}) == 3
    iid, _ = a.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    assert b.blocking_intent(CODE) is None and c.blocking_intent(CODE) is None   # 격리
    assert 'KEY-A' not in a.path.read_text()                                      # 키 원문 미기록
    # 파일을 다른 identity 로 열면(복사·오설정) 손상과 동일하게 차단
    wrong = ol.OrderLedger(tmp_path, filename=a.path.name, identity=ol.make_identity('real', 'KEY-A'))
    assert 'identity' in (wrong.corrupt_reason or '')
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
        c._order_ledger = ol.OrderLedger({str(tmp_path)!r}, identity='mock:test'); c._order_ledger_lock = threading.Lock()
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
    ev = [l['event'] for l in ol_lines_for(tmp_path, 'mock:test')]
    assert ev == ['INTENT', 'UNCERTAIN']


def ol_lines_for(tmp_path, identity):
    p = tmp_path / f'order_intents.{ol._slug(identity)}.jsonl'
    recs = [json.loads(l) for l in p.read_text(encoding='utf-8').splitlines()]
    return recs[1:]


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


def test_kiwoom_ledger_binds_mode_and_appkey_identity(tmp_path, monkeypatch):
    monkeypatch.setenv('ORDER_LEDGER_DIR', str(tmp_path))
    k1 = Kiwoom.__new__(Kiwoom); k1.mock = True; k1.appkey = 'KEY-A'
    k2 = Kiwoom.__new__(Kiwoom); k2.mock = False; k2.appkey = 'KEY-A'
    p1, p2 = k1._get_order_ledger().path, k2._get_order_ledger().path
    assert p1 != p2 and p1.parent == tmp_path


# ====================================================== 브로커 대조 (P1-2)
def latch_one(c, broker, qty=10, side='BUY'):
    broker.mode = '503'
    (buy if side == 'BUY' else sell)(c, qty=qty)
    broker.mode = 'ok'
    return c.get_uncertain_orders()[0]


def stub_queries(c, orders=None, execs=None, balance=None, ok=True):
    c.get_order = lambda *a, **k: (setattr(c, 'order_sync_ok', ok), orders or [])[1]
    c.get_executions_for_code = lambda code, **k: execs or []
    c.get_balance = lambda *a, **k: (setattr(c, 'balance_sync_ok', ok), balance if balance is not None else {})[1]


def now_hhmmss():
    return get_korea_time().strftime('%H%M%S')


def oo(**kw):
    o = {'종목코드': CODE, '주문구분': '+매수', '주문수량': 10, '주문가격': 1000, '주문번호': 'B1',
         '주문시간': now_hhmmss()}
    o.update(kw)
    return o


def ex(**kw):
    e = {'종목코드': CODE, '구분': '매수', '주문수량': 10, '체결단가': 1000, '주문번호': 'E1',
         '주문시간': now_hhmmss(), '체결일자': get_korea_time().strftime('%Y%m%d')}
    e.update(kw)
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


def test_reconcile_unique_execution_confirms_even_with_better_fill_price(tmp_path, broker):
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


@pytest.mark.parametrize('wrong', [{'체결단가': 1001}, {'체결단가': 0}, {'구분': '매도'}, {'주문수량': 11}])
def test_reconcile_execution_mismatch_keeps_latch(tmp_path, broker, wrong):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)                          # 매수 지정가 1000: 1001 에 체결될 수 없음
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
