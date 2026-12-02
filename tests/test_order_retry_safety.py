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
    return [json.loads(l) for l in (tmp_path / ol.DEFAULT_FILENAME).read_text(encoding='utf-8').splitlines()]


# ------------------------------------------------------------- classification
@pytest.mark.parametrize('meta,body,state', [
    ({'sent': True, 'status': 200}, {'return_code': 0, 'ord_no': '1'}, 'CONFIRMED'),
    ({'sent': True, 'status': 200}, {'return_code': 20, 'return_msg': 'x'}, 'REJECTED'),
    ({'sent': True, 'status': 200}, {'return_code': 5}, 'REJECTED'),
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
    for mode in ('reject', 'ratelimit'):
        broker.mode = mode
        r = buy(c)
        assert r['success'] is False and r['error_code'] in ('20', '5')
        assert c.get_uncertain_orders() == []
    broker.mode = 'ok'
    assert buy(c)['success'] is True
    assert broker.order_hits == 3
    assert [l['event'] for l in ledger_lines(tmp_path)].count('REJECTED') == 2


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
    monkeypatch.setattr(c._order_ledger, '_append', lambda rec: (_ for _ in ()).throw(ol.LedgerWriteError('disk')))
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
    assert ledger_lines(tmp_path)[-1]['event'] == 'UNCERTAIN'


def test_torn_last_line_is_tolerated(tmp_path):
    led = ol.OrderLedger(tmp_path, boot_id='a')
    iid, _ = led.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')
    with open(tmp_path / ol.DEFAULT_FILENAME, 'ab') as f:
        f.write(b'{"v":1,"event":"CONFIR')          # 부분 기록
    led2 = ol.OrderLedger(tmp_path, boot_id='b')
    assert led2.get(iid)['state'] == ol.UNCERTAIN
    iid2, blk = led2.begin_intent('222222', 'BUY', 1, 0, '03', 0, 'kt10000')   # 이후 append 도 정상
    assert iid2 and blk is None
    assert ol.OrderLedger(tmp_path, boot_id='c').get(iid2)['state'] == ol.UNCERTAIN


def test_concurrent_same_code_only_one_intent(tmp_path):
    led = ol.OrderLedger(tmp_path)
    results = []
    def go():
        results.append(led.begin_intent(CODE, 'BUY', 1, 0, '03', 0, 'kt10000')[0])
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len([r for r in results if r]) == 1


# ------------------------------------------------------------- 브로커 대조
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


def test_reconcile_found_in_open_orders_releases(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    stub_queries(c, orders=[{'종목코드': CODE, '주문구분': '+매수', '주문수량': 10, '주문번호': 'B1',
                             '주문시간': now_hhmmss()}])
    assert c.reconcile_uncertain_orders() == {it['intent_id']: 'CONFIRMED'}
    assert c.get_uncertain_orders() == []
    last = ledger_lines(tmp_path)[-1]
    assert last['event'] == 'CONFIRMED' and last['order_no'] == 'B1' and last['source'] == 'reconcile:open_order'
    assert buy(c)['success'] is True


def test_reconcile_found_in_executions(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker, side='SELL', qty=4)
    today = get_korea_time().strftime('%Y%m%d')
    stub_queries(c, execs=[{'종목코드': CODE, '구분': '매도', '주문수량': 4, '주문번호': 'E1',
                            '주문시간': now_hhmmss(), '체결일자': today}])
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


def test_reconcile_found_by_balance_delta(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    c.balance = {CODE: {'보유수량': 5}}
    it = latch_one(c, broker, qty=10)
    stub_queries(c, balance={CODE: {'보유수량': 15}})
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'CONFIRMED'


@pytest.mark.parametrize('wrong', [
    {'주문수량': 9}, {'종목코드': '999999'}, {'주문구분': '-매도'}, {'주문시간': '000001'},
])
def test_reconcile_mismatch_keeps_latch(tmp_path, broker, wrong):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    o = {'종목코드': CODE, '주문구분': '+매수', '주문수량': 10, '주문번호': 'B1', '주문시간': now_hhmmss()}
    o.update(wrong)
    stub_queries(c, orders=[o])
    if wrong.get('주문시간') == '000001' and now_hhmmss() < '000100':
        pytest.skip('자정 직후')
    assert c.reconcile_uncertain_orders()[it['intent_id']] == 'NOT_FOUND'
    assert len(c.get_uncertain_orders()) == 1                 # 미발견만으로 해제 금지
    assert buy(c)['error_code'] == 'ORDER_BLOCKED_UNCERTAIN'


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
    stub_queries(c, orders=[{'종목코드': CODE, '주문구분': '+매수', '주문수량': 10, '주문번호': 'ORD1',
                             '주문시간': now_hhmmss()}])
    # 같은 주문번호는 이미 다른 intent 에 귀속됨 → 미발견
    # (브로커가 'ORD1' 을 반환한 것은 mock 이지만 귀속 규칙을 검증)
    assert list(c.reconcile_uncertain_orders().values()) == ['NOT_FOUND']


def test_clear_uncertain_manual(tmp_path, broker):
    c = make_client(tmp_path, broker.port)
    it = latch_one(c, broker)
    ok, _ = c.clear_uncertain('nope')
    assert not ok and len(c.get_uncertain_orders()) == 1
    ok, msg = c.clear_uncertain(it['intent_id'], by='op')
    assert ok
    assert c.get_uncertain_orders() == []
    assert ledger_lines(tmp_path)[-1]['event'] == 'CLEARED'
    assert not c.clear_uncertain(it['intent_id'])[0]       # 이미 해제됨
    assert buy(c)['success'] is True
    # 재기동 후에도 해제 유지
    assert ol.OrderLedger(tmp_path).latched() == []


# ---------------------------------------------------- /clear_uncertain 권한
def make_approver(tmp_path, approver_chat_id, cb):
    from util.env_approver import EnvApprover
    return EnvApprover(bot_token='synthetic', approver_chat_id=approver_chat_id,
                       approvals_dir=str(tmp_path / 'appr'), clear_uncertain_callback=cb)


def upd(chat, text, sender=None):
    return {'message': {'chat': {'id': chat}, 'from': {'id': sender if sender is not None else chat}, 'text': text}}


def test_clear_command_authorization(tmp_path, monkeypatch):
    import util.env_approver as ea
    sent = []
    monkeypatch.setattr(ea, 'send_telegram_message', lambda m, *a, **k: sent.append(m))
    calls = []
    cb = lambda iid, by: calls.append((iid, by)) or (True, 'done')

    a = make_approver(tmp_path, '111', cb)
    a._handle_update(upd(999, '/clear_uncertain abc'))                 # 다른 채팅
    a._handle_update(upd(111, '/clear_uncertain abc', sender=222))     # 승인 채팅이지만 발신자 불일치
    a._handle_update(upd(111, '/clear_uncertain'))                     # 인자 없음
    assert calls == []
    a._handle_update(upd(111, '/clear_uncertain abc'))
    assert calls == [('abc', '111')] and sent[-1].startswith('✅')

    calls.clear()
    open_ = make_approver(tmp_path, '', cb)                            # 승인자 미설정 → fail-closed
    open_.approver_chat_id = ''
    open_._handle_update(upd(111, '/clear_uncertain abc'))
    assert calls == []
