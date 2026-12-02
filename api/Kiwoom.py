import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import json
import datetime
from zoneinfo import ZoneInfo
import time
import pandas as pd
from util.const import *
from util.time_helper import get_korea_time
import asyncio
import concurrent.futures
import websockets
import threading
from util.logging_config import get_logger
from util.notifier import notify_on_exception
from util.db_helper import upsert_purchase_date, delete_purchase_date, get_purchase_date
from util import order_ledger as _ol

# Kiwoom API 응답에서 사용되는 요청 한도 초과 메시지 키워드
RATE_LIMIT_MSG = "허용된 요청 개수를 초과하였습니다"

# 서버 측 토큰 무효화(8005) 시 강제 재인증 최소 간격(초), 인증 문제 텔레그램 알림 최소 간격(초)
TOKEN_REAUTH_MIN_INTERVAL_SEC = 30
AUTH_ALERT_MIN_INTERVAL_SEC = 3600

# 실시간 등록(REG) 실패 시 재시도 최대 횟수/간격(초)
REG_MAX_RETRIES = 3
REG_RETRY_DELAY_SEC = 2
REG_BACKOFF_TICK_SEC = 0.25   # 백오프 대기 중 만료 시각을 다시 확인하는 간격

# 주문 전송 api_id: 이 api_id 는 재시도/redirect 없는 전용 세션으로만 전송한다 (이중 주문 방지)
ORDER_API_IDS = frozenset({"kt10000", "kt10001", "kt10002", "kt10003"})
# 브로커 대조 시 주문 시각 허용 범위(초): 의도 시각 -ORDER_MATCH_SKEW_SEC ~ +ORDER_MATCH_WINDOW_SEC
ORDER_HTTP_TIMEOUT_SEC = 15
ORDER_MATCH_SKEW_SEC = 2      # 설계 계약(L5): 의도 시각 -2초 ~ +120초
ORDER_MATCH_WINDOW_SEC = 120
# 주문 귀속(attribution) 자동 대조 종결 스위치. 기본 False (fail-closed).
# 키움 REST 주문 응답/조회에는 봇이 낸 주문임을 증명하는 client-order-id·채널 증거가 검증된 형태로 없다
# (kt00007 comm_ord_tp 는 의미 미검증). 종목·수량·가격·시각이 같은 후보 1건은 수동 주문일 수 있으므로
# 이 값을 True 로 바꾸는 것은 '검증된 귀속 증거'가 확보된 뒤 별도 변경으로만 허용한다.
ORDER_AUTO_RECONCILE_ENABLED = False
ACCOUNT_PROBE_MIN_INTERVAL_SEC = 60   # 계좌번호 조회 실패 시 재시도 최소 간격
# 주문 구분 정확 일치 라벨 (부호·공백 제거 후 완전 일치). 정정/취소/신용 등 그 밖의 라벨은 자동 종결 금지.
ORDER_SIDE_LABELS = {'BUY': frozenset({'매수', '현금매수'}), 'SELL': frozenset({'매도', '현금매도'})}


def _parse_return_code(rc):
    """정수로 명확히 해석되는 return_code 만 int 로 반환 (누락·비정수·bool·소수는 None)."""
    if rc is None or isinstance(rc, (bool, float)):
        return None
    try:
        return int(str(rc).strip())
    except (TypeError, ValueError):
        return None


def _valid_order_no(v):
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return None
    v = str(v).strip()
    return v or None


def classify_order_outcome(meta, res_data):
    """주문 POST 결과를 (state, reason) 으로 분류한다.

    state: 'CONFIRMED' | 'REJECTED' | 'UNCERTAIN' | 'NOT_SENT'
    기본값은 UNCERTAIN. 다음 둘만 예외다.
      * CONFIRMED: HTTP 200 + 명시적 return_code=0 + 유효 주문번호
      * REJECTED : 브로커가 처리 전 거절했음이 명확한 경우 = HTTP 200~499(429 제외) + 정수 return_code
                   (0·5 제외) + 주문번호 없음
    429·return_code=5(요청 한도)·5xx·3xx·타임아웃·리셋·본문없음·파싱불가·예외·return_code 누락/비정수는
    ord_no 존재 여부와 무관하게 모두 UNCERTAIN.
    """
    if not meta.get('sent'):
        return 'NOT_SENT', meta.get('not_sent_reason', 'NOT_SENT')
    if meta.get('exc'):
        return 'UNCERTAIN', f"EXCEPTION:{meta['exc']}"
    status = meta.get('status')
    if status is None:
        return 'UNCERTAIN', 'NO_STATUS'
    if status == 429:
        return 'UNCERTAIN', 'HTTP_429'
    if 300 <= status < 400:
        return 'UNCERTAIN', f'REDIRECT_{status}'
    if status >= 500:
        return 'UNCERTAIN', f'HTTP_{status}'
    if not isinstance(res_data, dict):
        return 'UNCERTAIN', 'NO_BODY_OR_UNPARSABLE'
    rc_num = _parse_return_code(res_data.get('return_code'))
    if rc_num is None:
        return 'UNCERTAIN', 'RETURN_CODE_MISSING_OR_INVALID'
    if rc_num == 5:
        return 'UNCERTAIN', 'RETURN_CODE_5_RATE_LIMIT'
    ord_no = _valid_order_no(res_data.get('ord_no'))
    if rc_num == 0:
        if status == 200 and ord_no:
            return 'CONFIRMED', 'ORD_NO'
        return 'UNCERTAIN', 'SUCCESS_WITHOUT_VALID_ORDER_NO'
    if not ord_no and 200 <= status < 500:
        return 'REJECTED', f'RETURN_CODE_{rc_num}'
    return 'UNCERTAIN', 'AMBIGUOUS_RESPONSE'


# 참고: 로깅 설정은 애플리케이션(`main.py`)에서 환경변수 로드 후 초기화해야 합니다.
# 모듈 임포트 시점에 `configure_logging()`을 호출하면 초기화 순서가 불명확해질 수 있으므로 지양합니다.
logger = get_logger('kiwoom')


class Kiwoom:
    def __init__(self, appkey, secretkey, mock=False):
        self.mock = mock
        if mock:
            self.base_url = "https://mockapi.kiwoom.com"
            self.socket_url = "wss://mockapi.kiwoom.com:10000/api/dostk/websocket"
        else:
            self.base_url = "https://api.kiwoom.com"
            self.socket_url = "wss://api.kiwoom.com:10000/api/dostk/websocket"

        self.appkey = appkey
        self.secretkey = secretkey
        self.access_token = None
        self.token_expires_in = None
        # 서버 측 토큰 무효화(8005) 대응용: 재인증 직렬화, 최소 간격, 알림 쓰로틀
        self._auth_lock = threading.Lock()
        self._last_auth_attempt_ts = float('-inf')
        self._last_auth_ok = True
        # 마지막으로 WebSocket LOGIN 에 사용한 토큰(8005 응답이 어느 토큰에 대한 것인지 추적)
        self._last_login_token = None
        self._last_auth_alert_ts = float('-inf')

        # HTTP 세션과 재시도 정책 설정
        self.session = requests.Session()
        retry_strategy = Retry(
            total=5,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=frozenset(["GET", "POST"]),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        # 주문 전용 세션: 재시도 없음(Retry total=0), redirect 미추적. 주문 POST 는 항상 이 세션으로만 전송한다.
        self.order_session = self._build_order_session()
        self._order_ledger = None
        self._order_ledger_lock = threading.Lock()

        self.order = {}
        self.balance = {}
        # 마지막 잔고/미체결 조회가 완전히 성공했는지 (실패 시 기존 상태를 보존하고 False)
        self.balance_sync_ok = True
        self.order_sync_ok = True
        self._last_no_token_log_ts = float('-inf')
        self.universe_realtime_transaction_info = {}

        self.websocket = None
        self.is_websocket_connected = False
        self.websocket_thread = None
        self.asyncio_loop = None
        self._websocket_stop_event = threading.Event()
        
        # 실시간 데이터 등록 정보 저장 (재연결 시 사용)
        self._real_reg_info = None
        # LOGIN 성공 후 실시간 재등록 태스크/REG 실패 재시도 횟수
        self._reregister_task = None
        self._reg_backoff_until = 0.0    # REG 실패 후 재시도를 기다릴 시각(time.monotonic 기준)
        self._reg_backoff_key = None     # 백오프가 적용되는(실패한) 구독 키
        self._reg_last_key = None        # 가장 최근에 전송한 구독 키 (실패 응답이 어느 구독에 대한 것인지 추정)
        self._login_gen = 0              # LOGIN 성공 누적 횟수(로그인 세션 세대)
        self._reg_sent = None            # (로그인 세대, 구독 정보 키): 이 세션에서 이미 전송한 REG
        self._reg_fail_gen = 0           # REG 실패 응답 누적 횟수 (전송 중 도착한 실패를 구분하기 위함)
        self._reg_retry_count = 0

        self._authenticate()
        self._start_websocket_thread()
        # 웹소켓 로그인 재시도 카운터
        self._websocket_login_retries = 0
        self._websocket_max_login_retries = 3
        # 중복 LOGIN 전송을 방지하기 위한 웹소켓 로그인 상태 플래그
        self._websocket_logged_in = False
        self._websocket_login_sent = False
        # `asyncio.Lock`은 웹소켓 이벤트 루프 스레드 내에서 생성됩니다
        self._login_send_lock = None

        # 재시작 전 불확실 주문이 남아 있으면 로그로 알리고 브로커 대조를 시도 (조회 전용, 실패해도 latch 유지)
        try:
            led0 = self._get_order_ledger()
            self._ensure_account_identity(led0)
            if led0.corrupt_reason:
                logger.error(f"주문 원장 손상/불일치 → 모든 주문 차단: {led0.corrupt_reason}")
            elif led0.latched():
                logger.warning("이전 기동에서 확정되지 않은 주문이 남아 있습니다. 브로커 대조를 시도합니다.")
                self.reconcile_uncertain_orders()
        except Exception:
            logger.exception("기동 시 불확실 주문 대조 실패 (latch 유지)")

    @staticmethod
    def _build_order_session():
        sess = requests.Session()
        adapter = HTTPAdapter(max_retries=Retry(total=0, redirect=0, status_forcelist=None,
                                                raise_on_status=False, raise_on_redirect=False))
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        return sess

    def _get_order_session(self):
        sess = getattr(self, 'order_session', None)
        if sess is None:
            sess = self.order_session = self._build_order_session()
        return sess

    def _get_order_ledger(self):
        led = getattr(self, '_order_ledger', None)
        if led is None:
            lock = getattr(self, '_order_ledger_lock', None)
            if lock is None:
                lock = self._order_ledger_lock = threading.Lock()
            with lock:
                led = getattr(self, '_order_ledger', None)
                if led is None:
                    # 원장 identity 는 모드 + 계좌(확인 시)로 결정한다. API 키는 키 교체 감지용 credential 지문으로만 쓰이며
                    # 원장 파일을 나누지 않는다 (키 교체로 빈 원장을 열어 미종결 상태를 우회하지 못함).
                    led = self._order_ledger = _ol.OrderLedger(
                        mode='mock' if getattr(self, 'mock', True) else 'real',
                        credential_secret=getattr(self, 'appkey', '') or '')
        return led

    def _fetch_account_no(self):
        """계좌번호 조회(ka00001). 확인 불가면 None (보수 경로). 계좌번호 원문은 로그/원장에 남기지 않는다.

        주의: repo docs 에 ka00001 명세·실측 fixture 가 없다. acctNo 는 미검증 가정이므로 이 값은 원장 바인딩 '차단' 판단에만
        쓰고, 주문 귀속·실제 거래 계좌 동일성의 증거로 쓰지 않는다 (복수 계좌 목록 동일성 ≠ 거래 계좌 동일성).
        """
        try:
            res, _ = self._request(path="/api/dostk/acnt", api_id="ka00001", params={}, method="POST")
        except Exception:
            logger.warning("계좌번호 조회 실패 (보수 경로 유지)")
            return None
        if not isinstance(res, dict) or _parse_return_code(res.get('return_code')) != 0:
            return None
        raw = res.get('acctNo') or res.get('acnt_no')
        if not isinstance(raw, str) or not raw.strip():
            return None
        parts = sorted({p.strip() for p in raw.replace(',', ';').split(';') if p.strip()})
        return ';'.join(parts) or None

    def _ensure_account_identity(self, ledger):
        """원장에 계좌 identity 를 연결한다 (성공 시 캐시, 실패 시 60초 간격으로만 재시도)."""
        if ledger.account_id is not None:
            return
        now = time.monotonic()
        if now - getattr(self, '_last_account_probe_ts', float('-inf')) < ACCOUNT_PROBE_MIN_INTERVAL_SEC:
            return
        self._last_account_probe_ts = now
        acct = self._fetch_account_no()
        if acct:
            ledger.set_account(acct)
        else:
            logger.warning("계좌 identity 미확인: 미종결 주문이 있는 상태에서 새 credential 의 주문은 차단됩니다")

    def _authenticate(self):
        """
        액세스 토큰을 요청하여 설정합니다.
        """
        url = f"{self.base_url}/oauth2/token"
        headers = {"content-type": "application/json"}
        data = {
            "grant_type": "client_credentials",
            "appkey": self.appkey,
            "secretkey": self.secretkey
        }
        try:
            res = self.session.post(url, headers=headers, data=json.dumps(data), timeout=15)
            if res.status_code == 200:
                response_data = res.json()
            else:
                logger.error(f"Authentication failed: {res.text}")
                self.access_token = None
                return
        except requests.exceptions.RequestException as e:
            logger.error(f"Authentication request failed: {e}")
            self.access_token = None
            return

        if response_data:
            if return_code := response_data.get("return_code") != 0:
                logger.warning(response_data.get("return_msg"))
            if not response_data.get("token"):
                logger.error(f"Authentication response has no token: {response_data.get('return_msg')}")
                self.access_token = None
                return
            self.access_token = response_data["token"]
                # `token_expires_in`을 한국 시간대(tz-aware)로 설정하여 `get_korea_time()`과 일치시킵니다
            try:
                self.token_expires_in = datetime.datetime.strptime(response_data["expires_dt"], '%Y%m%d%H%M%S').replace(tzinfo=ZoneInfo("Asia/Seoul"))
            except Exception:
                # 폴백: 파싱에 실패하면 naive datetime으로 설정하되, 가능하면 timezone-aware를 사용합니다
                self.token_expires_in = datetime.datetime.strptime(response_data["expires_dt"], '%Y%m%d%H%M%S')
            logger.info("Authentication successful.")
        else:
            # handled in exception branch or above
            self.access_token = None

    @staticmethod
    def _is_token_invalid_response(res_data):
        """응답이 '토큰 무효' 인증 오류(8005: Token이 유효하지 않습니다)인지 판별합니다.

        return_code가 3이고 메시지에 8005 코드(또는 해당 문구)가 있을 때만 True 입니다.
        IP 불일치(8010), 투자구분 불일치(8030/8031), 단말기 인증(8040/8050/8103) 등
        재발급으로 해결되지 않는 오류와 rate limit 등은 재인증 대상이 아닙니다.
        """
        if not isinstance(res_data, dict):
            return False
        if res_data.get('return_code') != 3:
            return False
        return Kiwoom._is_token_invalid_message(res_data.get('return_msg', ''))

    @staticmethod
    def _is_token_invalid_message(msg):
        """메시지 문자열이 8005(Token이 유효하지 않습니다)를 가리키는지 판별합니다 (REST/WebSocket 공용)."""
        msg = str(msg or '')
        return '8005' in msg or 'Token이 유효하지 않습니다' in msg

    def _refresh_token(self, stale_token=None, force=False):
        """모든 토큰 갱신의 단일 진입점(스레드 안전). 사용 가능한 토큰이 준비되면 True.

        - 락 획득 후 갱신 필요성을 다시 검사하므로, 다른 스레드가 이미 갱신했다면 재발급하지 않습니다.
        - force=True: 서버가 토큰을 무효화한 경우(8005). `stale_token`은 실패한 요청이 사용한 토큰이며,
          그 사이 토큰이 바뀌었다면 이미 갱신된 것으로 보고 True를 반환합니다.
        - 직전 인증 시도로부터 TOKEN_REAUTH_MIN_INTERVAL_SEC 이내이면 인증 엔드포인트를 호출하지 않습니다
          (인증 실패가 반복돼도 요청마다 인증을 두드리지 않도록 함). 이때 force 요청은 False를 반환합니다.
        - 인증 중 예외가 나도 호출자에게 전파하지 않고 access_token=None 으로 둡니다.
        """
        with self._auth_lock:
            if force:
                if stale_token is not None and self.access_token and self.access_token != stale_token:
                    return True  # 다른 스레드가 이미 갱신함
            else:
                if (self.access_token and self.token_expires_in is not None
                        and self.token_expires_in >= get_korea_time() + datetime.timedelta(seconds=5)):
                    return True  # 유효함(다른 스레드가 이미 갱신했거나 갱신 불필요)
            now = time.monotonic()
            if now - self._last_auth_attempt_ts < TOKEN_REAUTH_MIN_INTERVAL_SEC:
                # force: 방금 발급받은 토큰이 또 무효라면 인증 엔드포인트를 두드리지 않음
                # 일반 갱신: 직전 인증이 실패했다면 반복 호출을 억제 (정상 만료 갱신은 막지 않음)
                if force or not self._last_auth_ok:
                    return False
            self._last_auth_attempt_ts = now
            if force:
                logger.warning("토큰이 서버에서 무효화되어 재인증합니다.")
            try:
                self._authenticate()
            except Exception as e:
                logger.error(f"토큰 인증 중 예외: {e}")
                self.access_token = None
            ok = bool(self.access_token)
            self._last_auth_ok = ok
        if not ok:
            self._alert_auth_problem("키움 토큰 인증 실패: 재시도 대기 중")
        return ok

    def _alert_auth_problem(self, message):
        """인증 문제를 텔레그램으로 알립니다(AUTH_ALERT_MIN_INTERVAL_SEC 쓰로틀, 실패해도 무시)."""
        now = time.monotonic()
        if now - self._last_auth_alert_ts < AUTH_ALERT_MIN_INTERVAL_SEC:
            return
        self._last_auth_alert_ts = now
        try:
            from util.notifier import send_telegram_message
            send_telegram_message(f"⚠️ {message}")
        except Exception as e:
            logger.warning(f"인증 알림 전송 실패: {e}")

    def _request(self, path, api_id, params, method="POST", extra_headers=None, _auth_retry=True, _meta=None):
        """
        API 요청을 수행하는 래퍼입니다.

        `api_id` 가 주문(ORDER_API_IDS)이면 재시도·redirect 없는 전용 세션으로 정확히 1회만 전송하며
        (8005 재인증 후에도 재전송하지 않음), `_meta` dict 에 전송 여부/상태코드/예외를 기록합니다.

        토큰은 만료 시각이 지나면 갱신합니다. 또한 서버가 토큰을 먼저 무효화해
        8005(Token이 유효하지 않습니다)를 반환하면 재인증 후 1회만 재시도합니다.
        """
        # 한국 시간 헬퍼(`get_korea_time()`)를 일관되게 사용
        if (self.token_expires_in is None or self.token_expires_in < get_korea_time()
                or not self.access_token):
            self._refresh_token()

        is_order = api_id in ORDER_API_IDS
        meta = _meta if _meta is not None else {}
        meta.update({'sent': False, 'status': None, 'exc': None})

        used_token = self.access_token
        if not used_token:
            meta['not_sent_reason'] = 'NO_TOKEN'
            # 인증 불가: 'Bearer None' 으로 요청을 보내지 않고 즉시 실패 처리 (통신 예외와 동일한 반환값)
            now = time.monotonic()
            if now - self._last_no_token_log_ts >= TOKEN_REAUTH_MIN_INTERVAL_SEC:
                self._last_no_token_log_ts = now
                logger.error(f"유효한 토큰이 없어 요청을 보내지 않습니다: {path} ({api_id})")
            return None, {}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {used_token}",
            "api-id": api_id
        }

        if extra_headers:
            headers.update(extra_headers)

        url = f"{self.base_url}{path}"
        try:
            meta['sent'] = True
            if is_order:
                # 유휴 keep-alive 연결 재사용 중 리셋으로 인한 모호함을 줄이기 위해 연결을 재사용하지 않음
                headers["Connection"] = "close"
                res = self._get_order_session().post(url, headers=headers, data=json.dumps(params),
                                                     timeout=ORDER_HTTP_TIMEOUT_SEC, allow_redirects=False)
            elif method == "POST":
                res = self.session.post(url, headers=headers, data=json.dumps(params), timeout=15)
            else:  # GET 요청 처리
                res = self.session.get(url, headers=headers, params=params, timeout=15)
            meta['status'] = res.status_code

            if is_order and 300 <= res.status_code < 400:
                # redirect 는 따라가지 않으며(allow_redirects=False) Location/body/headers 원문은 로그·반환값 어디에도 남기지 않는다.
                logger.error(f"Order request got redirect: HTTP {res.status_code} ({api_id}); 따라가지 않음")
                return None, {}

            if res.status_code == 200:
                # 정상 응답
                try:
                    res_json = res.json()
                except Exception:
                    logger.error(f"Failed to parse JSON response from {url}")
                    return None, res.headers
            else:
                if is_order:
                    # 주문 응답의 body/headers(Location 등)는 원문을 남기지 않는다 (상태코드만).
                    logger.error(f"Order request failed: HTTP {res.status_code} ({api_id})")
                else:
                    logger.error(f"Request failed: {res.text}, {res.headers}")
                try:
                    res_json = res.json()
                except Exception:
                    return None, res.headers
        except requests.exceptions.RequestException as e:
            logger.error(f"HTTP request exception for {url}: {e}")
            meta['exc'] = type(e).__name__
            return None, {}

        # 서버 측 토큰 무효화(8005): 재인증 후 1회 재시도 (무한 루프 방지)
        if self._is_token_invalid_response(res_json):
            if is_order:
                # 주문은 절대 자동 재전송하지 않는다. 토큰만 갱신하고 호출자가 새 의도로 재시도한다.
                self._refresh_token(used_token, force=True)
                return res_json, res.headers
            if _auth_retry and self._refresh_token(used_token, force=True):
                return self._request(path, api_id, params, method=method,
                                     extra_headers=extra_headers, _auth_retry=False)
            if not _auth_retry:
                self._alert_auth_problem("키움 토큰 재인증 후에도 인증 오류(8005)가 지속됩니다")
        return res_json, res.headers



    def get_code_list_by_market(self, market_type, max_retries=3, retry_delay=0.5):
        """
        지정한 마켓 유형에 대한 종목 코드와 이름 목록을 반환합니다.
        `market_type`: '0' (KOSPI), '10' (KOSDAQ) 등

        재시도 로직: API에서 요청 한도 초과 응답(return_code == 5 및
        return_msg에 RATE_LIMIT_MSG 포함)을 반환할 때만 재시도합니다.
        """
        path = "/api/dostk/stkinfo"
        api_id = "ka10099"
        params = {"mrkt_tp": market_type}

        code_list = []

        for attempt in range(max_retries):
            res_data, res_headers = self._request(path=path, api_id=api_id, params=params, method="POST")

            if res_data and isinstance(res_data, dict) and "list" in res_data:
                for item in res_data["list"]:
                    code_list.append({"code": item.get("code"), "name": item.get("name")})
                return code_list

            # 요청 한도 초과 응답일 경우에만 재시도
            if (
                res_data is not None and
                isinstance(res_data, dict) and
                "return_code" in res_data and
                res_data.get("return_code") == 5 and
                RATE_LIMIT_MSG in res_data.get("return_msg", "")
            ):
                logger.warning(f"API rate limit exceeded for market {market_type} (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                time.sleep(retry_delay)
                continue

            # 기타 실패는 재시도하지 않음
            logger.warning(f"Failed to retrieve code list for market {market_type} or unexpected response format: {res_data}")
            break

        logger.error(f"All retries failed for market {market_type}.")
        return code_list

    def get_master_code_name(self, code, max_retries=3, retry_delay=0.5):
        """
        종목 코드로부터 종목명을 조회합니다. API 요청 한도 초과 응답일 경우 재시도합니다.
        """
        path = "/api/dostk/stkinfo"
        api_id = "ka10100"
        params = {"stk_cd": code}

        for attempt in range(max_retries):
            res_data, res_headers = self._request(path=path, api_id=api_id, params=params, method="POST")
            if res_data and isinstance(res_data, dict) and "name" in res_data:
                return res_data["name"]
            # 리밋 초과 조건에만 재시도
            if (
                res_data is not None and
                isinstance(res_data, dict) and
                "return_code" in res_data and
                res_data["return_code"] == 5 and
                RATE_LIMIT_MSG in res_data.get("return_msg", "")
            ):
                logger.warning(f"API rate limit exceeded (attempt {attempt+1}), retrying after {retry_delay}s...")
                time.sleep(retry_delay)
                continue
            # 기타 실패는 즉시 종료
            logger.warning(f"Failed to retrieve stock name for code {code} or unexpected response format: {res_data}")
            break
        logger.error(f"All retries failed for code {code}.")
        return None

    def get_master_code_name_safe(self, code):
        """예외를 흘려보내지 않는 안전한 래퍼: 내부적으로 get_master_code_name을 호출하고
        실패 시 None을 반환합니다."""
        try:
            return self.get_master_code_name(code)
        except Exception as e:
            logger.exception("get_master_code_name_safe 실패: %s", e)
            return None

    def get_stock_info(self, code, max_retries=3, retry_delay=0.5):
        """
        종목의 상세 기본정보를 조회합니다 (ka10001).
        당일 거래량, 거래대금, 등락률, 현재가, 외국인비율 등을 포함합니다.
        
        Returns:
            dict: 종목 상세 정보
                - code: 종목코드
                - name: 종목명
                - cur_prc: 현재가 (String)
                - trde_qty: 거래량 (String)
                - trde_amt: 거래대금 (String, 백만원 단위 - 계산값)
                - flu_rt: 등락률 (String, %)
                - list_cnt: 상장주식수 (String)
                - mrkt_cap: 시가총액 (String, 억원 단위 - API 원본값)
                - for_exh_rt: 외국인비율 (String, %)
                또는 None (실패 시)
        
        주의: 시가총액은 억원 단위로 반환되므로, 백만원 단위 변환이 필요하면 ×100 해야 함
        """
        path = "/api/dostk/stkinfo"
        api_id = "ka10001"
        params = {"stk_cd": code}

        for attempt in range(max_retries):
            res_data, res_headers = self._request(path=path, api_id=api_id, params=params, method="POST")
            
            # 성공: stk_cd 키가 있으면 데이터 변환하여 반환
            if res_data and isinstance(res_data, dict) and "stk_cd" in res_data:
                # API 응답 형식을 표준 형식으로 변환
                # 어제 로그 기준: 'stk_cd', 'stk_nm', 'cur_prc', 'trde_qty', 'flu_rt', 'for_exh_rt', 'mac' 등
                try:
                    # 거래대금 계산: 거래량 * 현재가 / 1,000,000 (백만원 단위)
                    trde_qty = abs(float(res_data.get('trde_qty', 0)))
                    cur_prc = abs(float(res_data.get('cur_prc', '0').replace('+', '').replace('-', '')))
                    trde_amt = str(int((trde_qty * cur_prc) / 1_000_000))  # 백만원 단위
                    
                    # 시가총액은 'mac' 키 사용 (API는 억원 단위로 반환)
                    mrkt_cap = res_data.get('mac', '0')
                    
                    # 상장주식수는 'flo_stk' 또는 계산 (시가총액 / 현재가)
                    flo_stk = res_data.get('flo_stk', '')
                    if flo_stk and flo_stk.strip():
                        list_cnt = int(flo_stk) * 1000  # 천주 단위이므로 1,000 곱함
                    else:
                        # 계산: 시가총액(억원) * 100,000,000 / 현재가
                        if cur_prc > 0:
                            list_cnt = str(int(float(mrkt_cap) * 100_000_000 / cur_prc))
                        else:
                            list_cnt = '0'
                    
                    return {
                        'code': res_data.get('stk_cd'),
                        'name': res_data.get('stk_nm'),
                        'cur_prc': res_data.get('cur_prc', '0').replace('+', '').replace('-', ''),
                        'trde_qty': res_data.get('trde_qty', '0'),
                        'trde_amt': trde_amt,
                        'flu_rt': res_data.get('flu_rt', '0').replace('+', ''),
                        'list_cnt': list_cnt,
                        'mrkt_cap': mrkt_cap,
                        'for_exh_rt': res_data.get('for_exh_rt', '0').replace('+', '')
                    }
                except (ValueError, TypeError) as e:
                    logger.warning(f"Failed to parse stock info for {code}: {e}")
                    # 파싱 실패 시에도 원본 데이터 반환 시도
                    pass
            
            # Rate limit 체크 및 재시도
            if (
                res_data is not None and
                isinstance(res_data, dict) and
                "return_code" in res_data and
                res_data.get("return_code") == 5 and
                RATE_LIMIT_MSG in res_data.get("return_msg", "")
            ):
                logger.warning(f"API rate limit exceeded for {code} (attempt {attempt+1}), retrying after {retry_delay}s...")
                time.sleep(retry_delay)
                continue
            
            # 기타 실패
            logger.warning(f"Failed to retrieve stock info for {code}: {res_data}")
            break
        
        logger.error(f"All retries failed for code {code}")
        return None

    def get_price_data(self, code, cont_yn='N', max_loops=1, max_retries=3, retry_delay=0.5):
        """
        특정 종목의 일별 OHLCV(시가/고가/저가/종가/거래량) 히스토리 데이터를 조회합니다.

        매개변수:
        - `code`: 종목 코드
        - `cont_yn`: 연속 조회 플래그 기본값
        - `max_loops`: 최대 페이지 조회 횟수
        - `max_retries`: 페이지별 재시도 횟수(레이트 리밋 응답 시)
        - `retry_delay`: 레이트 리밋 발생 시 재시도 간 지연(초)

        각 페이지 요청은 API가 레이트 리밋 응답(return_code == 5 및
        return_msg에 레이트 리밋 문구 포함)을 반환할 때만 재시도합니다.
        그 외의 실패는 조회를 중단합니다.
        """
        path = "/api/dostk/chart"
        api_id = "ka10081"
        all_ohlcv_data = {
            'date': [], 'open': [], 'high': [], 'low': [], 'close': [], 'volume': []
        }

        next_key = ""
        loop_count = 0
        base_dt = datetime.date.today().strftime("%Y%m%d")  # 첫 조회는 오늘부터
        
        while loop_count < max_loops:
            loop_count += 1
            
            params = {
                "stk_cd": code,
                "base_dt": base_dt,
                "upd_stkpc_tp": "1"  # 수정된(조정된) 주가
            }
            extra_headers = {}
            if next_key:
                extra_headers["next-key"] = next_key

            # 페이지 단위 요청: 재시도는 요청 한도(rate-limit) 응답일 때만 수행
            page_res = None
            page_headers = None
            for attempt in range(max_retries):
                page_res, page_headers = self._request(path=path, api_id=api_id, params=params, method="POST", extra_headers=extra_headers)

                # 페이지 요청 성공
                if page_res and isinstance(page_res, dict) and "stk_dt_pole_chart_qry" in page_res:
                    break

                # 재시도 여부 판단: rate-limit 응답인지 확인
                if (
                    page_res is not None and
                    isinstance(page_res, dict) and
                    "return_code" in page_res and
                    page_res.get("return_code") == 5 and
                    RATE_LIMIT_MSG in page_res.get("return_msg", "")
                ):
                    logger.warning(f"API rate limit exceeded for code {code} (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                    time.sleep(retry_delay)
                    continue

                # 기타 실패: 재시도하지 않음
                logger.error(f"Failed page request for code {code} (attempt {attempt+1}): {page_res}")
                page_res = None
                break

            # 페이지 요청이 최종 실패하면 조회를 중단합니다
            if not page_res or not isinstance(page_res, dict) or "stk_dt_pole_chart_qry" not in page_res:
                logger.warning(f"Stopping retrieval for code {code} due to page request failure.")
                break

            # 수신된 항목을 처리합니다
            oldest_date = None
            for item in page_res["stk_dt_pole_chart_qry"]:
                all_ohlcv_data['date'].append(item['dt'])
                all_ohlcv_data['open'].append(int(item['open_pric']))
                all_ohlcv_data['high'].append(int(item['high_pric']))
                all_ohlcv_data['low'].append(int(item['low_pric']))
                all_ohlcv_data['close'].append(int(item['cur_prc']))
                all_ohlcv_data['volume'].append(int(item['trde_qty']))
                # 가장 오래된 날짜 추적 (리스트의 마지막 항목이 가장 오래된 날짜)
                oldest_date = item['dt']

            # 헤더에서 연속 조회 관련 플래그를 갱신합니다
            if page_headers:
                cont_yn = page_headers.get("cont-yn", cont_yn)
                next_key = page_headers.get("next-key", "")

            # cont_yn이 'Y'가 아니면 더 이상 데이터가 없으므로 종료
            if cont_yn != "Y":
                logger.info(f"No more data available for code {code} (loop {loop_count}/{max_loops})")
                break
            
            # 다음 조회를 위해 base_dt를 가장 오래된 날짜의 전날로 설정
            if oldest_date:
                try:
                    oldest_dt = datetime.datetime.strptime(oldest_date, "%Y%m%d")
                    prev_day = oldest_dt - datetime.timedelta(days=1)
                    base_dt = prev_day.strftime("%Y%m%d")
                    logger.debug(f"Next base_dt for {code}: {base_dt} (previous oldest: {oldest_date})")
                except Exception as e:
                    logger.warning(f"Failed to calculate next base_dt for {code}: {e}")
            
            # 다음 페이지 조회가 있으므로 레이트 리밋 방지를 위해 대기
            time.sleep(0.2)

        df = pd.DataFrame(all_ohlcv_data, columns=['open', 'high', 'low', 'close', 'volume'], index=all_ohlcv_data['date'])
        return df[::-1]

    def get_deposit(self, max_retries=3, retry_delay=0.5):
        """
        REST API(kt00001)를 사용해 주문 가능 예수금을 조회합니다.
        
        Args:
            max_retries: 최대 재시도 횟수 (기본값: 3)
            retry_delay: 재시도 대기 시간(초) (기본값: 1)
        """
        path = "/api/dostk/acnt"
        api_id = "kt00001"
        params = {"qry_tp": "3"}  # 3: 추정 조회

        res_data = None
        for attempt in range(max_retries):
            res_data, _ = self._request(path=path, api_id=api_id, params=params, method="POST")

            if res_data and isinstance(res_data, dict) and "ord_alow_amt" in res_data:
                deposit = int(res_data["ord_alow_amt"])
                return deposit

            # Rate limit 체크
            if (
                res_data is not None and
                isinstance(res_data, dict) and
                "return_code" in res_data and
                res_data.get("return_code") == 5 and
                RATE_LIMIT_MSG in res_data.get("return_msg", "")
            ):
                logger.warning(f"API rate limit exceeded for get_deposit (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                time.sleep(retry_delay)
                continue

            logger.error(f"Failed to retrieve deposit (attempt {attempt+1}/{max_retries}): {res_data}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)

        logger.warning(f"Failed to retrieve deposit after {max_retries} attempts: {res_data}")
        return 0

    def send_order(self, rqname, screen_no, order_type, code, order_quantity, order_price, order_classification, origin_order_number=""):
        """
        Kiwoom REST API를 사용해 매수/매도 주문을 전송합니다.
        `rqname`, `screen_no`는 REST API에서 직접 사용되지 않지만 호환성을 위해 유지합니다.
        `order_type`: 0=매수, 1=매도
        `order_classification`: '00'=지정가, '03'=시장가
        
        Returns:
            dict: 주문 결과 딕셔너리
                - success (bool): 주문 성공 여부
                - order_no (str): 주문번호 (성공 시)
                - code (str): 종목코드
                - order_type (int): 주문유형 (0=매수, 1=매도)
                - quantity (int): 주문수량
                - price (int): 주문가격
                - error_code (str): 에러코드 (실패 시)
                - error_message (str): 에러메시지 (실패 시)
                - raw_response (dict): API 원본 응답
        """
        path = "/api/dostk/ordr"
        
        # 기본 결과 딕셔너리
        result = {
            'success': False,
            'code': code,
            'order_type': order_type,
            'quantity': order_quantity,
            'price': order_price,
            'order_classification': order_classification
        }
        
        api_id_map = {
            0: "kt10000",  # 매수 주문
            1: "kt10001"   # 매도 주문
            # TODO: 수정용 kt10002, 취소용 kt10003 추가
        }
        api_id = api_id_map.get(order_type)
        if not api_id:
            error_msg = f"지원하지 않는 주문유형입니다: {order_type}"
            logger.warning(error_msg)
            result.update({
                'error_code': 'INVALID_ORDER_TYPE',
                'error_message': error_msg
            })
            return result

        # order_classification을 trde_tp로 매핑
        trde_tp_map = {
            "00": "0", # 지정가 (Limit order) -> 보통
            "03": "3"  # 시장가 (Market order)
            # Add other mappings if needed
        }
        trde_tp = trde_tp_map.get(order_classification)
        if not trde_tp:
            error_msg = f"지원하지 않는 주문구분입니다: {order_classification}"
            logger.warning(error_msg)
            result.update({
                'error_code': 'INVALID_ORDER_CLASSIFICATION',
                'error_message': error_msg
            })
            return result

        # 시장가 주문의 경우 ord_uv는 빈 문자열이어야 합니다
        order_uv_param = str(order_price) if trde_tp != "3" else ""

        params = {
            "dmst_stex_tp": "KRX",  # 현재는 KRX로 하드코딩
            "stk_cd": code,
            "ord_qty": str(order_quantity),
            "ord_uv": order_uv_param,
            "trde_tp": trde_tp,
            "cond_uv": ""  # 원래 시그니처에서 처리하지 않음
        }

        side = 'BUY' if order_type == 0 else 'SELL'
        code_key = _ol.normalize_code(code)

        # 1) 주문 의도를 fsync 로 영속 기록한 뒤에만 POST. 종목이 latch 중이면 HTTP 없이 차단.
        prior_qty = None
        try:
            prior_qty = int((self.balance.get(code_key) or self.balance.get(code) or {}).get('보유수량'))
        except (TypeError, ValueError, AttributeError):
            prior_qty = None
        ledger = self._get_order_ledger()
        self._ensure_account_identity(ledger)
        try:
            intent_id, blocker = ledger.begin_intent(code_key, side, order_quantity, order_price,
                                                     order_classification, prior_qty, api_id)
        except _ol.LedgerIdentityError as e:
            logger.error(f"주문 원장 identity 차단으로 주문을 전송하지 않습니다: {e}")
            self._alert_ledger_unavailable(str(e))
            result.update({'error_code': 'ORDER_BLOCKED_IDENTITY',
                           'error_message': '계좌/credential identity 를 확인할 수 없고 미종결 주문(또는 다른 원장의 미종결)이 있어 '
                                            '주문을 전송하지 않았습니다'})
            return result
        except _ol.LedgerWriteError as e:
            logger.error(f"주문 원장 기록/검증 실패로 주문을 전송하지 않습니다: {e}")
            self._alert_ledger_unavailable(str(e))
            result.update({'error_code': 'ORDER_LEDGER_UNAVAILABLE',
                           'error_message': '주문 원장을 기록할 수 없어 주문을 전송하지 않았습니다'})
            return result
        if blocker:
            logger.error(f"불확실 주문 latch로 주문 차단: {code_key} (intent={blocker['intent_id']}, state={blocker['state']})")
            result.update({'error_code': 'ORDER_BLOCKED_UNCERTAIN',
                           'error_message': f"종목 {code_key} 에 확정되지 않은 주문이 있어 신규 주문을 차단했습니다 "
                                            f"(intent={blocker['intent_id']}). 브로커 주문 내역 대조로 확정되기 전까지 해제되지 않습니다",
                           'intent_id': blocker['intent_id']})
            return result
        result['intent_id'] = intent_id

        # 2) 정확히 1회 전송 (주문 전용 세션: 재시도/redirect 없음)
        meta = {}
        try:
            res_data, _ = self._request(path=path, api_id=api_id, params=params, method="POST", _meta=meta)
        except Exception as e:  # 예기치 못한 예외: 전송 여부를 알 수 없으므로 UNCERTAIN
            logger.exception("주문 전송 중 예기치 못한 예외")
            res_data = None
            meta.update({'sent': True, 'exc': type(e).__name__})
        result['raw_response'] = res_data
        state, reason = classify_order_outcome(meta, res_data)

        if state == 'CONFIRMED':
            ord_no = str(res_data['ord_no']).strip()
            recorded = ledger.mark_confirmed(intent_id, order_no=ord_no, source='broker')
            if recorded:
                logger.info(f"Order successful. Order number: {ord_no}")
            # 키를 종목코드로 사용하여 RSIStrategy 및 _handle_order_execution과 일관성 유지
            order_type_str = '매수' if order_type == 0 else '매도'
            self.order[code] = {
                '종목코드': code,
                '주문수량': order_quantity,
                '주문가격': order_price,
                '주문구분': order_type_str,  # 문자열로 통일
                '주문번호': ord_no,
                '주문상태': '접수',
                '미체결수량': order_quantity,  # 초기에는 전량 미체결
                '체결량': 0
            }
            # order_state: 'CONFIRMED' = 브로커 접수 + 원장 확정 기록 완료.
            #              'ACCEPTED_UNRECORDED' = 브로커 접수는 됐으나 원장 확정 기록 실패 (INTENT latch 유지).
            result.update({'success': True, 'order_no': ord_no,
                           'order_state': 'CONFIRMED' if recorded else 'ACCEPTED_UNRECORDED'})
            if not recorded:
                # 브로커는 접수했지만 로컬 CONFIRMED 기록이 실패 → INTENT 가 latch 로 남아 해당 종목 추가 주문은 차단된다.
                # 주문은 실제로 존재하므로 success=True 를 유지하되 별도 플래그·알림으로 구분한다.
                logger.error(f"브로커 접수 성공(order_no={ord_no}) 이나 원장 확정 기록 실패: {code_key} {side} {order_quantity}주 "
                             f"intent={intent_id}. 종목 latch 유지")
                self._alert_local_confirm_failed(intent_id, code_key, side, order_quantity, ord_no)
                result.update({'ledger_confirm_failed': True,
                               'warning': '브로커 접수 성공, 로컬 확정 기록 실패 — 해당 종목 신규 주문 차단 유지'})
            return result

        if state == 'UNCERTAIN':
            # self.order / self.balance 는 건드리지 않는다 (잔고·미체결 상태의 단일 갱신 경로 유지).
            ledger.mark_uncertain(intent_id, reason)
            logger.error(f"주문 결과 불확실({reason}): {code_key} {side} {order_quantity}주 intent={intent_id}. 종목 latch")
            self._alert_uncertain_order(intent_id, code_key, side, order_quantity, reason)
            result.update({'error_code': 'ORDER_UNCERTAIN',
                           'error_message': f"주문 접수 여부를 확인할 수 없습니다({reason}). intent={intent_id}",
                           'intent_id': intent_id})
            return result

        # REJECTED / NOT_SENT: 브로커가 받지 않았음이 확실 → latch 없이 정상 실패
        if isinstance(res_data, dict):
            error_code = res_data.get('return_code', 'UNKNOWN')
            error_message = res_data.get('return_msg', '알 수 없는 오류')
        else:
            error_code = 'NO_RESPONSE'
            error_message = 'API 응답 없음'
        ledger.mark_rejected(intent_id, return_code=error_code, return_msg=error_message, reason=reason)
        logger.error(f"Order failed for code {code}: {error_code} - {error_message}")
        result.update({'error_code': str(error_code), 'error_message': error_message})
        return result

    # ------------------------------------------------------------------
    # 불확실 주문 (UNCERTAIN) 대조/해제
    # ------------------------------------------------------------------
    def _alert_uncertain_order(self, intent_id, code, side, qty, reason):
        try:
            from util.notifier import send_telegram_message
            send_telegram_message(
                f"⚠️ 주문 결과 불확실: {code} {side} {qty}주 ({reason})\n"
                f"해당 종목 신규 주문 차단됨. intent={intent_id}\n"
                f"주문 귀속 증거가 없어 자동 해제되지 않습니다. HTS/MTS 에서 직접 확인하고 docs/F14 의 절차를 따르세요.")
        except Exception as e:
            logger.warning(f"불확실 주문 알림 전송 실패: {e}")

    def _alert_local_confirm_failed(self, intent_id, code, side, qty, order_no):
        try:
            from util.notifier import send_telegram_message
            send_telegram_message(
                f"⚠️ 브로커 접수 성공·로컬 확정 기록 실패: {code} {side} {qty}주 order_no={order_no} intent={intent_id}\n"
                f"주문은 접수되었습니다. 원장에는 미확정(INTENT)으로 남아 해당 종목 신규 주문이 차단됩니다.")
        except Exception as e:
            logger.warning(f"로컬 확정 실패 알림 전송 실패: {e}")

    def _alert_ledger_unavailable(self, detail):
        """원장 손상/기록 실패로 주문이 전부 막힌 경우 운영자 알림 (5분 쓰로틀)."""
        now = time.monotonic()
        if now - getattr(self, '_last_ledger_alert_ts', float('-inf')) < 300:
            return
        self._last_ledger_alert_ts = now
        try:
            from util.notifier import send_telegram_message
            send_telegram_message(f"🚫 주문 원장 사용 불가 → 신규 주문 전체 차단: {detail[:150]}")
        except Exception as e:
            logger.warning(f"원장 장애 알림 전송 실패: {e}")

    def get_uncertain_orders(self):
        """latch 중인(INTENT/UNCERTAIN) 주문 목록."""
        return self._get_order_ledger().latched()

    @staticmethod
    def _hhmmss_to_sec(v):
        v = str(v or '').strip().replace(':', '')
        if len(v) < 6 or not v[:6].isdigit():
            return None
        return int(v[:2]) * 3600 + int(v[2:4]) * 60 + int(v[4:6])

    def _time_matches(self, intent_ts, order_time, order_date):
        """주문 시각(HHMMSS)이 의도 시각 -SKEW ~ +WINDOW 범위인지. 날짜·시각 중 하나라도 알 수 없으면 False(자동 종결 금지)."""
        try:
            its = datetime.datetime.fromisoformat(intent_ts)
        except (TypeError, ValueError):
            return False
        if not order_date or str(order_date)[:8] != its.strftime('%Y%m%d'):
            return False
        osec = self._hhmmss_to_sec(order_time)
        if osec is None:
            return False
        isec = its.hour * 3600 + its.minute * 60 + its.second
        return -ORDER_MATCH_SKEW_SEC <= (osec - isec) <= ORDER_MATCH_WINDOW_SEC

    @staticmethod
    def _side_label_matches(raw_label, side):
        """주문 구분 정확 일치: 부호(+/-)·공백 제거 후 허용 라벨과 완전 일치. 정정/취소/그 밖의 라벨은 불일치."""
        label = str(raw_label or '').strip().lstrip('+-').replace(' ', '')
        return label in ORDER_SIDE_LABELS.get(side, frozenset())

    @staticmethod
    def _price_matches(it, order_price=None):
        """의도 가격과 브로커 기록의 "원 주문가격" 일치 여부 (체결단가는 쓰지 않는다).

        지정가('00'): 원 주문가격이 의도 가격과 정확히 같아야 한다. 가격 필드가 없거나 해석 불가면 불일치(자동 종결 금지).
        시장가('03'): 가격 조건 없음.
        """
        if str(it.get('classification')) != '00':
            return True
        try:
            limit = int(it.get('price'))
        except (TypeError, ValueError):
            return False
        if order_price is None or isinstance(order_price, bool):
            return False
        try:
            return int(order_price) == limit and limit > 0
        except (TypeError, ValueError):
            return False

    def _match_open_order(self, it, o, claimed, today):
        ono = o.get('주문번호')
        try:
            qty_ok = int(o.get('주문수량')) == int(it['qty'])
        except (TypeError, ValueError):
            return False
        return bool(ono and ono not in claimed
                    and _ol.normalize_code(o.get('종목코드')) == it['code']
                    and self._side_label_matches(o.get('주문구분'), it['side'])
                    and qty_ok
                    and self._price_matches(it, o.get('주문가격'))
                    and self._time_matches(it['ts'], o.get('주문시간'), today))

    def _match_execution(self, it, e, claimed):
        ono = e.get('주문번호')
        try:
            qty_ok = int(e.get('주문수량')) == int(it['qty'])
        except (TypeError, ValueError):
            return False
        return bool(ono and ono not in claimed
                    and _ol.normalize_code(e.get('종목코드')) == it['code']
                    and self._side_label_matches(e.get('주문구분_원문'), it['side'])
                    and qty_ok
                    and self._price_matches(it, e.get('주문단가'))
                    and self._time_matches(it['ts'], e.get('주문시간'), e.get('체결일자')))

    def reconcile_uncertain_orders(self):
        """latch 된 주문을 브로커 주문 내역(get_order / get_executions_for_code)과 대조한다.

        잔고 증감은 증거로 쓰지 않는다 (수동 주문·타 주문 체결로 오확정될 수 있음).
        자동 종결(CONFIRMED) 조건 — 모두 충족해야 한다:
          1. 필요한 모든 증거 조회(미체결 get_order + 해당 종목·일자 체결내역)가 "완전히 성공"했을 것.
             같은 종목의 다른 latch 건도 증거가 완전해야 한다 (유일성은 완전한 조회에서만 증명된다).
          2. 종목·방향(정확 일치 라벨)·수량·원 주문가격(지정가)·시각 윈도(-2/+120초)가 일치하고
             다른 intent 에 귀속되지 않은 주문번호 후보가 "유일"할 것 (다른 latch 건과 후보 공유 시 모호).
        하나라도 불완전하면 INCONCLUSIVE, 후보 복수/공유는 AMBIGUOUS, 후보 없음은 NOT_FOUND — 모두 latch 유지.
        현재 credential/계좌가 원장에 바인딩된 계좌와 같음을 확인할 수 없으면(키 교체 + 계좌 미확인) 대조하지 않는다.
        반환: {intent_id: 'CONFIRMED'|'NOT_FOUND'|'AMBIGUOUS'|'INCONCLUSIVE'}
        """
        ledger = self._get_order_ledger()
        if not ORDER_AUTO_RECONCILE_ENABLED:
            # 귀속 미증명: HTTP 조회·자동 CONFIRMED·latch 해제를 모두 하지 않는다.
            pend = [it for it in ledger.latched() if it['intent_id'] != _ol.CORRUPT_BLOCKER_ID]
            if pend:
                logger.error("주문 귀속을 증명할 브로커 증거가 없어 자동 대조 종결이 비활성입니다. "
                             f"latch 유지 {len(pend)}건 (운영 절차: docs/F14_order_retry_safety_acceptance.md)")
            return {it['intent_id']: 'ATTRIBUTION_UNPROVEN' for it in pend}
        if ledger.corrupt_reason:
            logger.error(f"주문 원장 손상 상태라 대조를 수행하지 않습니다: {ledger.corrupt_reason}")
            return {}
        pending = [it for it in ledger.latched() if it['intent_id'] != _ol.CORRUPT_BLOCKER_ID]
        outcome = {}
        if not pending:
            return outcome
        ok, why = ledger.check_binding()
        if not ok:
            logger.error(f"원장 identity 를 확인할 수 없어 대조하지 않습니다(다른 계좌의 증거로 오확정 방지): {why}")
            return {it['intent_id']: 'INCONCLUSIVE' for it in pending}
        claimed = ledger.claimed_order_nos()
        try:
            open_orders = self.get_order()
            orders_ok = bool(getattr(self, 'order_sync_ok', True))
        except Exception:
            logger.exception("불확실 주문 대조: get_order 실패")
            open_orders, orders_ok = [], False

        # 체결 내역은 (종목, 일자) 당 한 번만 조회해 같은 증거를 모든 intent 가 공유한다.
        exec_cache = {}

        def execs_for(code, ord_dt):
            key = (code, ord_dt)
            if key not in exec_cache:
                status = {}
                try:
                    rows = self.get_executions_for_code(code, ord_dt=ord_dt, status=status) or []
                    complete = status.get('complete') is True
                except Exception:
                    logger.exception("불확실 주문 대조: get_executions_for_code 실패")
                    rows, complete = [], False
                exec_cache[key] = (rows, complete)
            return exec_cache[key]

        today = get_korea_time().strftime('%Y%m%d')
        cands, complete_by = {}, {}
        for it in pending:
            iid = it['intent_id']
            found = {}
            try:
                ord_dt = datetime.datetime.fromisoformat(it['ts']).strftime('%Y%m%d')
            except (TypeError, ValueError):
                ord_dt = None
            if ord_dt is None:
                rows, execs_ok = [], False
            else:
                rows, execs_ok = execs_for(it['code'], ord_dt)
            complete_by[iid] = bool(orders_ok and execs_ok)
            if orders_ok:
                for o in open_orders or []:
                    if self._match_open_order(it, o, claimed, today):
                        found[o['주문번호']] = 'reconcile:open_order'
            if execs_ok:
                for e in rows:
                    if self._match_execution(it, e, claimed):
                        found.setdefault(e['주문번호'], 'reconcile:execution')
            cands[iid] = found

        share = {}
        for found in cands.values():
            for ono in found:
                share[ono] = share.get(ono, 0) + 1
        for it in pending:
            iid, code, side, qty = it['intent_id'], it['code'], it['side'], int(it['qty'])
            peers_complete = all(complete_by[p['intent_id']] for p in pending if p['code'] == code)
            found = cands[iid]
            if not complete_by[iid] or not peers_complete:
                outcome[iid] = 'INCONCLUSIVE'   # 증거 조회가 불완전: 유일성 미증명 → latch 유지
                logger.warning(f"불확실 주문 대조: 증거 조회 불완전 → latch 유지 intent={iid}")
            elif len(found) == 1 and share[next(iter(found))] == 1:
                ono, src = next(iter(found.items()))
                if ledger.mark_confirmed(iid, order_no=ono, source=src):
                    claimed.add(ono)
                    outcome[iid] = 'CONFIRMED'
                    logger.warning(f"불확실 주문 대조 일치(완전한 증거·유일 후보) → CONFIRMED, latch 해제: {code} {side} {qty}주 "
                                   f"intent={iid} order_no={ono} via {src}")
                else:
                    outcome[iid] = 'INCONCLUSIVE'
            elif found:
                outcome[iid] = 'AMBIGUOUS'      # latch 유지
                logger.error(f"불확실 주문 대조: 복수/공유 후보 {sorted(found)} → latch 유지 intent={iid}")
            else:
                outcome[iid] = 'NOT_FOUND'      # latch 유지 (자동 해제 금지)
        return outcome

    def get_order(self, cont_yn='N', max_loops=200, max_retries=3, retry_delay=0.5):
        """
        REST API(ka10075)를 사용해 미체결 주문 목록을 조회합니다.
        """
        path = "/api/dostk/acnt"
        api_id = "ka10075"
        
        all_unexecuted_orders = []
        sync_ok = True
        next_key = ""
        loop_count = 0
        while True:
            params = {
                "all_stk_tp": "0", # 0: 전체, 1: 종목 (All stocks)
                "trde_tp": "0",    # 0: 전체, 1: 매도, 2: 매수 (All trade types)
                "stk_cd": "",      # Empty for all stocks
                "stex_tp": "0"     # 0: 통합, 1: KRX, 2: NXT (Integrated exchange)
            }
            extra_headers = {}
            if next_key:
                extra_headers["next-key"] = next_key
            
            # Per-page request with retries only on rate-limit responses
            page_res = None
            page_headers = None
            for attempt in range(max_retries):
                page_res, page_headers = self._request(path=path, api_id=api_id, params=params, method="POST", extra_headers=extra_headers)

                if page_res and isinstance(page_res, dict) and "oso" in page_res:
                    break

                if (
                    page_res is not None and
                    isinstance(page_res, dict) and
                    "return_code" in page_res and
                    page_res.get("return_code") == 5 and
                    RATE_LIMIT_MSG in page_res.get("return_msg", "")
                ):
                    logger.warning(f"API rate limit exceeded for get_order (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                    time.sleep(retry_delay)
                    continue

                logger.error(f"Failed page request for get_order (attempt {attempt+1}): {page_res}")
                page_res = None
                break

            if not page_res or not isinstance(page_res, dict) or "oso" not in page_res:
                logger.warning(f"Stopping retrieval of unexecuted orders due to page request failure.")
                sync_ok = False
                break

            for item in page_res["oso"]:
                order_info = {
                    '종목코드': item.get('stk_cd', '').strip(),
                    '종목명': item.get('stk_nm', '').strip(),
                    '주문번호': item.get('ord_no', '').strip(),
                    '주문상태': item.get('ord_stt', '').strip(),
                    '주문수량': int(item.get('ord_qty', '0')),
                    '주문가격': int(item.get('ord_pric', '0')),
                    '현재가': int(item.get('cur_prc', '0').replace('+', '').replace('-', '')),  # 부호 제거
                    '주문구분': item.get('io_tp_nm', '').strip(),
                    '미체결수량': int(item.get('oso_qty', '0')),
                    '체결량': int(item.get('cntr_qty', '0')),
                    '주문시간': item.get('tm', '').strip(),
                    '당일매매수수료': int(item.get('tdy_trde_cmsn', '0')),
                    '당일매매세금': int(item.get('tdy_trde_tax', '0'))
                }
                all_unexecuted_orders.append(order_info)

            # 헤더에서 연속 조회 관련 플래그를 갱신합니다
            if page_headers:
                cont_yn = page_headers.get("cont-yn", cont_yn)
                next_key = page_headers.get("next-key", "")
            # 첫 페이지부터 연속 조회 종료 조건을 적용합니다 (마지막 페이지 뒤에 불필요한 추가 요청을 하지 않음)
            if cont_yn != "Y":
                break
            loop_count += 1
            if loop_count >= max_loops:
                # 다음 페이지가 남아 있는데 상한에 도달: 불완전한 조회이므로 성공으로 취급하지 않음
                logger.warning(f"Loop limit ({max_loops}) reached for get_order with remaining pages; treating as incomplete")
                sync_ok = False
                break
            
            # 다음 페이지 조회가 있으므로 레이트 리밋 방지를 위해 대기
            if cont_yn == "Y":
                time.sleep(0.2)
        if not sync_ok:
            # 조회 실패/부분 조회: 빈(또는 일부) 결과로 덮어쓰면 미체결 주문을 놓쳐 중복 주문 위험이 있으므로 기존 상태 유지
            self.order_sync_ok = False
            logger.warning(f"미체결 주문 조회 실패: 기존 미체결 주문 {len(self.order)}건을 유지합니다.")
            return list(self.order.values())
        self.order_sync_ok = True
        self.order = {order['종목코드']: order for order in all_unexecuted_orders}
        return all_unexecuted_orders

    def get_balance(self, cont_yn='N', max_loops=200, max_retries=3, retry_delay=0.5):
        """
        REST API(kt00018)를 사용해 계좌 잔액과 보유 종목(포지션)을 조회합니다.
        """
        path = "/api/dostk/acnt"
        api_id = "kt00018"
        
        all_holdings = []
        sync_ok = True
        next_key = ""
        loop_count = 0
        while True:
            params = {
                "qry_tp": "1",        # 1: 합산 (Combined), 2: 개별 (Individual)
                "dmst_stex_tp": "KRX" # KRX: 한국거래소, NXT: 넥스트트레이드
            }
            extra_headers = {}
            if next_key:
                extra_headers["next-key"] = next_key
            
            # 페이지 단위 요청: 재시도는 요청 한도(rate-limit) 응답일 때만 수행
            page_res = None
            page_headers = None
            for attempt in range(max_retries):
                page_res, page_headers = self._request(path=path, api_id=api_id, params=params, method="POST", extra_headers=extra_headers)

                if page_res and isinstance(page_res, dict) and "acnt_evlt_remn_indv_tot" in page_res:
                    break

                if (
                    page_res is not None and
                    isinstance(page_res, dict) and
                    "return_code" in page_res and
                    page_res.get("return_code") == 5 and
                    RATE_LIMIT_MSG in page_res.get("return_msg", "")
                ):
                    logger.warning(f"API rate limit exceeded for get_balance (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                    time.sleep(retry_delay)
                    continue

                logger.error(f"Failed page request for get_balance (attempt {attempt+1}): {page_res}")
                page_res = None
                break

            if not page_res or not isinstance(page_res, dict) or "acnt_evlt_remn_indv_tot" not in page_res:
                logger.warning(f"Stopping retrieval of balance due to page request failure.")
                sync_ok = False
                break

            for item in page_res["acnt_evlt_remn_indv_tot"]:
                holding_info = {
                    '종목명': item.get('stk_nm', '').strip(),
                    '보유수량': int(item.get('rmnd_qty', '0')),
                    '매입가': int(item.get('pur_pric', '0')),
                    '수익률': float(item.get('prft_rt', '0.0')),
                    '현재가': int(item.get('cur_prc', '0')),
                    '매입금액': int(item.get('pur_amt', '0')),
                    '매매가능수량': int(item.get('trde_able_qty', '0'))
                }
                all_holdings.append((item.get('stk_cd', '').lstrip('A').rstrip(), holding_info))

            # 헤더에서 연속 조회 관련 플래그를 갱신합니다
            if page_headers:
                cont_yn = page_headers.get("cont-yn", cont_yn)
                next_key = page_headers.get("next-key", "")
            # 첫 페이지부터 연속 조회 종료 조건을 적용합니다 (마지막 페이지 뒤에 불필요한 추가 요청을 하지 않음)
            if cont_yn != "Y":
                break
            loop_count += 1
            if loop_count >= max_loops:
                # 다음 페이지가 남아 있는데 상한에 도달: 불완전한 조회이므로 성공으로 취급하지 않음
                logger.warning(f"Loop limit ({max_loops}) reached for get_balance with remaining pages; treating as incomplete")
                sync_ok = False
                break
            
            # 다음 페이지 조회가 있으므로 레이트 리밋 방지를 위해 대기
            if cont_yn == "Y":
                time.sleep(0.2)
        if not sync_ok:
            # 조회 실패/부분 조회: 빈(또는 일부) 결과로 덮어쓰면 실제 보유종목이 없는 것으로 오인하므로 기존 상태 유지
            self.balance_sync_ok = False
            logger.warning(f"잔고 조회 실패: 기존 보유종목 {len(self.balance)}개를 유지합니다.")
            return self.balance
        self.balance_sync_ok = True
        # 기존 balance에서 매수일 정보 보존 (API 조회로 초기화되지 않도록)
        # 종목코드 포맷 불일치(A 접두사 등)를 방지하기 위해 키를 정규화(lstrip 'A')하여 보존한다.
        existing_dates = {code.lstrip('A'): info.get('매수일') for code, info in self.balance.items()}
        self.balance = {code: info for code, info in all_holdings}
        for code in self.balance:
            preserved = existing_dates.get(code)
            if preserved:
                self.balance[code]['매수일'] = preserved
            else:
                # 메모리에 없으면 DB에서 조회하여 매수일 None 방지
                db_date = get_purchase_date(code)
                self.balance[code]['매수일'] = db_date if db_date else None
        return self.balance

    def get_executions_for_code(self, code, ord_dt=None, qry_tp='4', stk_bond_tp='1', sell_tp='0', dmst_stex_tp='%',
                                max_loops=200, max_retries=3, retry_delay=0.5, status=None):
        """
        계좌별 주문/체결 이력(kt00007)을 조회하여 표준화된 체결 항목 리스트를 반환합니다.

        반환 형식: list of dict, 각 dict 예시:
            {
                '주문번호': '0001234',
                '종목코드': '005930',
                '종목명': '삼성전자',
                '주문구분': '매수' or '매도',
                '주문수량': 100,
                '체결수량': 100,
                '체결단가': 12345,
                '주문시간': '093015',
                '체결시간': '093045',
                '체결일자': '20260512'  # 가능하면 YYYYMMDD
            }

        status: dict 를 주면 조회 완전성을 알려준다. 모든 페이지를 실패 없이 끝까지 읽은 경우에만
        status['complete'] = True (페이지 실패·재시도 소진·연속조회 상한 도달이면 False). 반환 리스트는 기존과 동일.
        행에는 정확 일치 판정용 '주문구분_원문'(io_tp_nm 원문)과 '주문단가'(ord_uv, 없으면 None)가 추가된다.

        주의: 응답 필드 이름은 API 버전에 따라 다를 수 있으므로 가능한 여러 키를 시도하여 추출합니다.
        """
        path = "/api/dostk/acnt"
        api_id = "kt00007"

        params = {
            'qry_tp': qry_tp,
            'stk_bond_tp': stk_bond_tp,
            'sell_tp': sell_tp,
            'stk_cd': code,
            'fr_ord_no': '',
            'dmst_stex_tp': dmst_stex_tp
        }
        if ord_dt:
            params['ord_dt'] = ord_dt

        results = []
        next_key = ""
        cont_yn = 'N'
        first = True
        loop_count = 0
        if status is not None:
            status['complete'] = False

        def _to_int(v):
            try:
                return int(str(v).replace('+', '').replace('-', '').strip())
            except Exception:
                return 0

        while True:
            extra_headers = {}
            if next_key:
                extra_headers['next-key'] = next_key

            page_res = None
            page_headers = None
            for attempt in range(max_retries):
                page_res, page_headers = self._request(path=path, api_id=api_id, params=params, method="POST", extra_headers=extra_headers)
                if page_res and isinstance(page_res, dict) and "acnt_ord_cntr_prps_dtl" in page_res:
                    break

                # rate-limit 응답일 경우에만 재시도
                if (
                    page_res is not None and
                    isinstance(page_res, dict) and
                    "return_code" in page_res and
                    page_res.get("return_code") == 5 and
                    RATE_LIMIT_MSG in page_res.get("return_msg", "")
                ):
                    logger.warning(f"API rate limit exceeded for kt00007 (attempt {attempt+1}/{max_retries}), retrying after {retry_delay}s...")
                    time.sleep(retry_delay)
                    continue

                logger.error(f"Failed page request for kt00007 (attempt {attempt+1}): {page_res}")
                page_res = None
                break

            if not page_res or not isinstance(page_res, dict) or "acnt_ord_cntr_prps_dtl" not in page_res:
                logger.warning("Stopping retrieval of executions due to page request failure or empty response.")
                if status is not None:
                    status['complete'] = False
                break

            for item in page_res.get("acnt_ord_cntr_prps_dtl", []):
                # 가능한 여러 필드명을 시도하여 값 추출
                ord_no = item.get('ord_no', '') or item.get('ordNo', '')
                stk_cd = (item.get('stk_cd', '') or item.get('stkCd', '')).lstrip('A').rstrip()
                stk_nm = item.get('stk_nm', '') or item.get('stkNm', '')
                io_raw = (item.get('io_tp_nm') or item.get('ioTpNm') or item.get('trde_tp') or '').strip()
                # '현금매수', '시장가매도' 등 다양한 표현이 오므로 포함 검사로 정규화
                if '매수' in io_raw:
                    io_tp = '매수'
                elif '매도' in io_raw:
                    io_tp = '매도'
                else:
                    io_tp = io_raw
                ord_uv_raw = item.get('ord_uv', None)
                if ord_uv_raw is None:
                    ord_uv_raw = item.get('ordUv', None)
                try:
                    ord_uv = int(str(ord_uv_raw).replace('+', '').replace('-', '').strip())
                except (TypeError, ValueError):
                    ord_uv = None    # 주문단가 필드 없음/해석 불가 → 지정가 자동 종결 불가
                ord_qty = _to_int(item.get('ord_qty', '') or item.get('ordQty', '0'))
                cntr_qty = _to_int(item.get('cntr_qty', '') or item.get('cntrQty', '0'))
                cntr_uv = _to_int(item.get('cntr_uv', '') or item.get('cntrUv', '0'))
                ord_tm = item.get('ord_tm', '') or item.get('ordTm', '')
                cntr_tm = item.get('cntr_tm', '') or item.get('cntrTm', '')
                # 날짜 필드: ord_dt 또는 cntr_dt 등 가능
                # 날짜 정보는 응답에 없을 수 있으므로 여러 필드를 시도
                # 공식 명세(kt00007)의 응답 항목에는 주문/체결일자 필드가 없다. 응답에 일자가 없으면 None 으로 둔다.
                # 요청 필터(ord_dt) 값은 응답 증거가 아니므로 체결일자로 대입하지 않는다 (과거 주문 오확정 방지).
                dt = item.get('ord_dt') or item.get('ordDt') or item.get('cntr_dt') or item.get('cntrDt') or None
                dt_norm = dt[:8] if isinstance(dt, str) and len(dt) >= 8 and dt[:8].isdigit() else None

                results.append({
                    '주문번호': ord_no.strip() if isinstance(ord_no, str) else ord_no,
                    '종목코드': stk_cd,
                    '종목명': stk_nm.strip() if isinstance(stk_nm, str) else stk_nm,
                    '구분': io_tp,
                    '주문구분_원문': io_raw,
                    '주문단가': ord_uv,
                    '주문수량': ord_qty,
                    '체결수량': cntr_qty,
                    '체결단가': cntr_uv,
                    '주문시간': ord_tm,
                    '체결시간': cntr_tm,
                    '체결일자': dt_norm
                })

            # 페이징 헤더 업데이트
            if page_headers:
                cont_yn = page_headers.get('cont-yn', cont_yn)
                next_key = page_headers.get('next-key', '')
            if not first and cont_yn != 'Y':
                if status is not None:
                    status['complete'] = True      # 마지막 페이지(연속조회 없음)까지 정상 수신
                break
            loop_count += 1
            if loop_count >= max_loops:
                logger.info(f"Loop limit ({max_loops}) reached for kt00007, breaking")
                if status is not None:
                    status['complete'] = False     # 남은 페이지가 있을 수 있음
                break
            first = False
            if cont_yn == 'Y':
                time.sleep(0.2)

        return results

    @staticmethod
    def _build_reg_message(str_code_list, str_opt_type):
        """실시간 등록(REG) 메시지를 만듭니다. 최초 등록과 재연결 후 재등록이 같은 구독 집합을 쓰도록 공유합니다.

        '0B': 주식체결(시세), '00': 주문체결(계좌 전체, 종목코드 불필요)
        """
        codes = str_code_list.split(';')
        return {
            'trnm': 'REG',
            'grp_no': '1',  # 기본 그룹 번호 사용
            'refresh': str_opt_type,  # '0': 기존 해지 후 추가, '1': 기존 유지 후 추가
            'data': [
                {'item': codes, 'type': ['0B']},
                {'item': [], 'type': ['00']},
            ],
        }

    def set_real_reg(self, str_code_list, str_opt_type='0'):
        """
        WebSocket을 통해 실시간 데이터 구독을 등록합니다.

        인자:
            `str_code_list`: ';'로 구분된 종목코드 문자열 (예: '005930;000660')
            `str_opt_type`: '0' (기존 등록 항목 해지 후 추가), '1' (기존 등록 유지 후 추가). 기본값 '0'
        """
        codes = str_code_list.split(';')
        
        # 등록 정보 저장 (재연결 시 사용)
        self._real_reg_info = {
            'code_list': str_code_list,
            'opt_type': str_opt_type
        }
        
        if self.is_websocket_connected and self.asyncio_loop:
            # REG 전송 결정은 이벤트 루프에서 LOGIN 성공 핸들러와 함께 조정합니다.
            # (호출 스레드에서 직접 보내면 LOGIN 성공 처리와 경합해 같은 REG 가 두 번 전송될 수 있음)
            # - LOGIN 완료 전: 등록 정보만 저장된 상태로 두고, LOGIN 성공 시 한 번만 전송
            # - LOGIN 완료 후: 즉시 전송 (이미 같은 정보를 보냈다면 건너뜀)
            self.asyncio_loop.call_soon_threadsafe(self._schedule_reregister)
            logger.info(f"Real-time registration scheduled for codes: {str_code_list}")
        else:
            logger.warning("WebSocket is not connected. Cannot register for real-time data.")

    def _on_receive_real_data(self, s_code, real_type, real_data):
        """
        이 메서드는 이제 WebSocket 메시지 핸들러에서 호출됩니다.
        `real_type`은 체결 데이터의 경우 '0B'입니다.
        `real_data`는 FID와 값의 딕셔너리 형식입니다.
        """
        if real_type == "0B": # 주식체결
            if s_code not in self.universe_realtime_transaction_info:
                self.universe_realtime_transaction_info[s_code] = {}
            
            # 필요 시 원래의 const.py와 일관성을 위해 FID 문자열을 정수 키로 매핑할 수 있으나,
            # 현재는 수신된 문자열 키를 그대로 사용합니다.
            self.universe_realtime_transaction_info[s_code].update({
                "체결시간": real_data.get('20'),
                "현재가": int(real_data.get('10', '0').replace('+', '').replace('-', '')),
                "고가": int(real_data.get('17', '0').replace('+', '').replace('-', '')),
                "시가": int(real_data.get('16', '0').replace('+', '').replace('-', '')),
                "저가": int(real_data.get('18', '0').replace('+', '').replace('-', '')),
                "(최우선)매도호가": int(real_data.get('27', '0').replace('+', '').replace('-', '')),
                "(최우선)매수호가": int(real_data.get('28', '0').replace('+', '').replace('-', '')),
                "누적거래량": int(real_data.get('13', '0'))
            })
            logger.debug(f"Real-time update for {s_code}: {self.universe_realtime_transaction_info[s_code]}")
        
        elif real_type == "00":  # 주문체결
            # 주문체결 실시간 데이터를 처리하여 order와 balance를 동기화
            self._handle_order_execution(s_code, real_data)
            logger.info(f"Order execution received for {s_code}")
        
        # Add other real_type handlers if needed

    def _handle_order_execution(self, s_code, real_data):
        """
        주문체결 실시간 데이터를 처리하여 order와 balance를 업데이트합니다.
        
        주요 FID:
        - 9201: 계좌번호
        - 9203: 주문번호
        - 9001: 종목코드
        - 913: 주문상태 (접수/확인/체결/취소/거부)
        - 900: 주문수량
        - 911: 체결수량
        - 902: 미체결수량
        - 905: 주문구분 (+매수/-매도)
        - 10: 현재가
        """
        def safe_int(value, default=0):
            """빈 문자열이나 None을 안전하게 int로 변환"""
            if not value or (isinstance(value, str) and value.strip() == ''):
                return default
            try:
                return int(str(value).replace('+', '').replace('-', '').strip())
            except (ValueError, AttributeError):
                return default
        
        try:
            order_no = real_data.get('9203', '').strip()
            # 종목코드 정규화: REST/API 응답에서 'A' 접두사가 붙을 수 있으므로 제거
            code = real_data.get('9001', '').strip()
            if code:
                code = code.lstrip('A').strip()
            order_status = real_data.get('913', '').strip()  # 접수/확인/체결
            order_qty = safe_int(real_data.get('900', '0'))
            exec_qty = safe_int(real_data.get('911', '0'))  # 체결량
            unexec_qty = safe_int(real_data.get('902', '0'))  # 미체결수량
            order_type = real_data.get('905', '').strip()  # +매수/-매도; 매도정정, 매수정정, 매수취소, 매도취소
            current_price = safe_int(real_data.get('10', '0'))

            # 주문구분 정규화
            if '+매수' in order_type:
                order_type_normalized = '매수'
            elif '-매도' in order_type:
                order_type_normalized = '매도'
            else:
                order_type_normalized = order_type

            logger.info(f"주문체결: [{code}] {order_type_normalized} {order_status} - 주문:{order_qty}, 체결:{exec_qty}, 미체결:{unexec_qty}")

            # 1) 체결 우선 처리(잔고/DB 반영)
            if exec_qty > 0:
                # 매수 체결 처리
                if order_type_normalized == '매수':
                    today_str = get_korea_time().strftime('%Y%m%d')
                    if code in self.balance:
                        # 기존 보유 종목에 추가 매수
                        try:
                            old_qty = int(self.balance[code].get('보유수량', 0))
                        except Exception:
                            old_qty = 0
                        try:
                            old_price = int(self.balance[code].get('매입가', 0))
                        except Exception:
                            old_price = 0
                        new_qty = old_qty + exec_qty
                        # 평균 매입가 계산
                        try:
                            new_avg_price = ((old_qty * old_price) + (exec_qty * current_price)) // new_qty
                        except Exception:
                            new_avg_price = current_price
                        self.balance[code]['보유수량'] = new_qty
                        self.balance[code]['매입가'] = new_avg_price
                        self.balance[code]['현재가'] = current_price
                        logger.info(f"매수 체결로 balance 업데이트: {code} 수량 {old_qty}->{new_qty}, 평균가 {new_avg_price}")

                        # 매수일 보정: 메모리/DB에 없으면 오늘로 기록
                        try:
                            existing_pd = self.balance[code].get('매수일')
                        except Exception:
                            existing_pd = None

                        if not existing_pd:
                            try:
                                db_pd = get_purchase_date(code)
                            except Exception:
                                db_pd = None

                            if db_pd:
                                self.balance[code]['매수일'] = db_pd
                            else:
                                # DB에 없으면 체결 시점(한국시간)의 날짜로 기록
                                self.balance[code]['매수일'] = today_str
                                try:
                                    upsert_purchase_date(code, today_str)
                                except Exception:
                                    logger.exception("upsert_purchase_date 실패 (부분체결 신규 날짜 기록): %s", code)

                    else:
                        # 신규 매수
                        today_str = get_korea_time().strftime('%Y%m%d')
                        self.balance[code] = {
                            '종목명': real_data.get('302', '').strip(),
                            '보유수량': exec_qty,
                            '매입가': current_price,
                            '수익률': 0.0,
                            '현재가': current_price,
                            '매입금액': exec_qty * current_price,
                            '매매가능수량': exec_qty,
                            '매수일': today_str
                        }
                        # DB에 저장
                        try:
                            upsert_purchase_date(code, today_str)
                        except Exception:
                            logger.exception("upsert_purchase_date 실패 (신규): %s", code)
                        logger.info(f"신규 매수 체결로 balance 추가: {code} 수량 {exec_qty}, 가격 {current_price}")

                # 매도 체결 처리
                elif order_type_normalized == '매도':
                    if code in self.balance:
                        try:
                            old_qty = int(self.balance[code].get('보유수량', 0))
                        except Exception:
                            old_qty = 0
                        new_qty = old_qty - exec_qty
                        if new_qty <= 0:
                            # 전량 매도
                            try:
                                del self.balance[code]
                            except Exception:
                                pass
                            try:
                                delete_purchase_date(code)
                            except Exception:
                                logger.exception("delete_purchase_date 실패: %s", code)
                            logger.info(f"전량 매도 체결로 balance에서 제거: {code}")
                        else:
                            self.balance[code]['보유수량'] = new_qty
                            self.balance[code]['매매가능수량'] = new_qty
                            self.balance[code]['현재가'] = current_price
                            logger.info(f"일부 매도 체결로 balance 업데이트: {code} 수량 {old_qty}->{new_qty}")
                    else:
                        logger.warning("매도 체결이 왔지만 balance에 없음: %s", code)

            # 2) order 딕셔너리 업데이트(체결 처리 후 수행하여 DB 반영이 우선되도록 함)
            if unexec_qty > 0:
                # 미체결 수량이 있으면 order에 유지
                self.order[code] = {
                    '종목코드': code,
                    '주문번호': order_no,
                    '주문상태': order_status,
                    '주문수량': order_qty,
                    '현재가': current_price,
                    '주문구분': order_type_normalized,
                    '미체결수량': unexec_qty,
                    '체결량': exec_qty
                }
            else:
                # 완전 체결되면 order에서 제거
                if code in self.order:
                    del self.order[code]
                    logger.info(f"주문 완전 체결로 order에서 제거: {code}")

        except Exception as e:
            logger.error(f"주문체결 데이터 처리 중 오류: {e}")
            logger.debug(f"real_data: {real_data}")

    def _start_websocket_thread(self):
        """별도의 스레드에서 WebSocket 연결을 시작합니다. 중복 스레드 실행을 방지합니다."""
        if self.websocket_thread and self.websocket_thread.is_alive():
            logger.info("WebSocket thread already running.")
            return
        self._websocket_stop_event.clear()
        self.websocket_thread = threading.Thread(target=self._run_websocket_loop)
        self.websocket_thread.daemon = True
        self.websocket_thread.start()

    def _run_websocket_loop(self):
        """WebSocket용 asyncio 이벤트 루프를 실행합니다. 중지 이벤트와 루프 재사용을 처리합니다."""
        self.asyncio_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.asyncio_loop)
        # 이 루프에 바인딩된 asyncio 원시 객체들을 생성합니다
        try:
            self._login_send_lock = asyncio.Lock()
        except Exception:
            self._login_send_lock = None
        try:
            self.asyncio_loop.run_until_complete(self._websocket_main_loop())
        except asyncio.CancelledError:
            # Python 3.12에서는 CancelledError가 스레드까지 전파될 수 있으므로 정상 종료로 처리합니다.
            logger.info("WebSocket loop cancelled during shutdown.")
        except Exception as e:
            logger.exception(f"WebSocket loop error: {e}")
        finally:
            # 루프 종료 전 남아있는 태스크를 정리해 "Task was destroyed but it is pending" 경고를 방지합니다.
            try:
                pending_tasks = [t for t in asyncio.all_tasks(self.asyncio_loop) if not t.done()]
                for task in pending_tasks:
                    task.cancel()
                if pending_tasks:
                    self.asyncio_loop.run_until_complete(asyncio.gather(*pending_tasks, return_exceptions=True))
                self.asyncio_loop.run_until_complete(self.asyncio_loop.shutdown_asyncgens())
            except Exception as e:
                logger.debug(f"Error while finalizing websocket loop: {e}")
            finally:
                self.asyncio_loop.close()

    @notify_on_exception(fallback_return=None)
    async def _websocket_main_loop(self):
        """WebSocket 연결의 메인 루프입니다: 연결/재연결 및 메시지 처리 로직을 담당합니다."""
        try:
            while not self._websocket_stop_event.is_set():
                try:
                    async with websockets.connect(self.socket_url) as websocket:
                        self.websocket = websocket
                        self.is_websocket_connected = True
                        # 새 연결마다 LOGIN 재시도 예산을 초기화합니다 (이전 연결에서 소진돼도 복구 가능하도록)
                        self._websocket_login_retries = 0
                        logger.info("WebSocket connected.")
                        # Ensure token is valid before attempting LOGIN
                        refreshed = False
                        try:
                            refreshed = await self._ensure_valid_token_async()
                        except Exception as e:
                            logger.warning(f"Token refresh before websocket login failed: {e}")
                        if not refreshed:
                            # 유효한 토큰이 없으면 null/만료 토큰으로 LOGIN 하지 않고 재연결 루프에서 다시 시도
                            logger.warning("유효한 토큰이 없어 WebSocket LOGIN을 보류하고 재연결합니다.")
                            await self._drop_connection_for_reconnect()
                            await asyncio.sleep(2)
                            continue
                        # 다른 경로에서 `_send_websocket_message`를 호출하며 경쟁 상태가 발생하지 않도록
                        # 메인 루프의 연결 경로에서 직접 LOGIN을 전송합니다.
                        try:
                            if self._login_send_lock is not None:
                                async with self._login_send_lock:
                                    if not self._websocket_login_sent:
                                        await self.websocket.send(self._login_payload())
                                        self._websocket_login_sent = True
                                            # LOGIN 응답이 `_handle_websocket_message`에서 도착하면 logged_in이 설정됩니다
                                        self._websocket_logged_in = False
                            else:
                                # fallback: send without lock
                                if not self._websocket_login_sent:
                                    await self.websocket.send(self._login_payload())
                                    self._websocket_login_sent = True
                                    self._websocket_logged_in = False
                        except Exception as e:
                            logger.exception(f"Failed to send LOGIN directly: {e}")

                        # 실시간 데이터 재등록은 LOGIN 성공 응답을 받은 뒤(_handle_websocket_message)에 수행합니다.
                        # LOGIN 응답 전에 REG 를 보내면 거부될 수 있고, 전송을 기다리는 동안 LOGIN 응답 처리도 지연됩니다.

                        while self.is_websocket_connected and not self._websocket_stop_event.is_set():
                            try:
                                message = await self.websocket.recv()
                                await self._handle_websocket_message(message)
                            except websockets.ConnectionClosed:
                                logger.info("WebSocket connection closed.")
                                self.is_websocket_connected = False
                                # Reset login state on disconnect
                                self._websocket_logged_in = False
                                self._websocket_login_sent = False
                                break
                    # 연결이 끊어지면 재연결 대기 후 재시도
                    if not self._websocket_stop_event.is_set():
                        logger.info("Attempting to reconnect WebSocket in 2 seconds...")
                        await asyncio.sleep(2)
                except Exception as e:
                    # 일반적인 예외 처리: 로그 후 재시도
                    logger.exception(f"WebSocket connection error: {e}")
                    self.is_websocket_connected = False
                    self._websocket_logged_in = False
                    self._websocket_login_sent = False
                    if not self._websocket_stop_event.is_set():
                        logger.info("Retrying WebSocket connection in 2 seconds...")
                        await asyncio.sleep(2)
        except asyncio.CancelledError:
            # Task cancellation is used during shutdown; perform graceful cleanup and re-raise
            logger.info("WebSocket main loop cancelled: performing graceful shutdown.")
            try:
                if getattr(self, 'websocket', None):
                    try:
                        await self.websocket.close()
                    except Exception as _e:
                        logger.debug("Error closing websocket during cancellation: %s", _e)
            finally:
                self.is_websocket_connected = False
                self._websocket_logged_in = False
                self._websocket_login_sent = False
            raise
        finally:
            logger.info("WebSocket loop stopped.")

    @notify_on_exception(fallback_return=None)
    async def _reregister_real_data(self):
        """LOGIN 성공 후 이전에 등록했던 실시간 데이터(시세 '0B' + 주문체결 '00')를 재등록합니다."""
        if self._real_reg_info:
            logger.info("Re-registering real-time data after login...")
            info = dict(self._real_reg_info)
            message = self._build_reg_message(info['code_list'], info['opt_type'])
            await self._send_websocket_message(message)
            logger.info(f"Real-time data re-registered for codes: {info['code_list']}")

    def _reg_key(self):
        info = self._real_reg_info
        return (info['code_list'], info['opt_type']) if info else None

    def _reg_wanted(self):
        """지금 REG 를 (다시) 보내야 하는가: 로그인된 연결이고, 이 로그인 세션에서 같은 구독을 아직 보내지 않았을 때."""
        key = self._reg_key()
        return (key is not None and self.is_websocket_connected and self._websocket_logged_in
                and self._reg_sent != (self._login_gen, key))

    def _schedule_reregister(self):
        """실시간 재등록을 예약합니다 (이벤트 루프 스레드에서만 호출).

        단일 워커가 '지금 보낼 필요가 있는지(_reg_wanted)'를 매번 다시 판정하므로, LOGIN 성공·set_real_reg·
        REG 실패 재시도가 겹쳐도 같은 구독은 로그인 세션당 한 번만 전송되고, 전송 중 바뀐 구독/새 로그인
        세션은 유실되지 않습니다. 워커가 이미 실행 중이면 새 태스크를 만들지 않습니다.
        """
        if not self._real_reg_info:
            return
        task = self._reregister_task
        if task is None or task.done():
            self._reregister_task = asyncio.ensure_future(self._reregister_worker())

    async def _reregister_worker(self):
        # 반복은 외부 이벤트(구독 변경, 새 로그인 세션, REG 실패)로만 발생하며,
        # REG 실패는 핸들러의 재시도 한도(REG_MAX_RETRIES)로 제한됩니다.
        while True:
            # REG 실패 후 재시도 간격: 실패한 구독에만 적용하고, 짧은 단위로 대기하며 만료 시각을 다시 읽어
            # (백오프 연장·새 LOGIN 초기화·구독 변경이 대기 중에도 반영되도록 함)
            while True:
                wait = self._reg_backoff_until - time.monotonic()
                if wait <= 0 or self._reg_key() != self._reg_backoff_key:
                    break
                await asyncio.sleep(min(wait, REG_BACKOFF_TICK_SEC))
            if not self._reg_wanted():
                return
            gen, key, fail_gen = self._login_gen, self._reg_key(), self._reg_fail_gen
            if key != self._reg_last_key:
                self._reg_retry_count = 0       # 새 구독은 이전 구독이 소진한 재시도 예산을 물려받지 않음
            self._reg_last_key = key
            await self._reregister_real_data()
            # 전송하는 동안 새 로그인 세션이 시작됐거나 REG 실패가 도착했다면 '보낸 것'으로 기록하지 않음
            if gen == self._login_gen and fail_gen == self._reg_fail_gen:
                self._reg_sent = (gen, key)
            if not self._reg_wanted():
                return
            await asyncio.sleep(0)              # 다른 태스크에 양보

    @notify_on_exception(fallback_return=None)
    async def _websocket_connect(self):
        try:
            # 연결하기 전에 토큰이 유효한지 확인합니다
            refreshed = False
            try:
                refreshed = await self._ensure_valid_token_async()
            except Exception as e:
                logger.warning(f"Token refresh before single websocket connect failed: {e}")
            if not refreshed:
                logger.warning("유효한 토큰이 없어 WebSocket 연결을 보류합니다.")
                self.is_websocket_connected = False
                return
            self.websocket = await websockets.connect(self.socket_url)
            self.is_websocket_connected = True
            self._websocket_login_retries = 0
            # Reset login flags - LOGIN must be performed after connect
            self._websocket_logged_in = False
            self._websocket_login_sent = False
            logger.info("WebSocket connected (single connect).")
        except Exception as e:
            logger.error(f"WebSocket single connect error: {e}")
            self.is_websocket_connected = False
            self.websocket = None

    @notify_on_exception(fallback_return=None)
    async def _ensure_valid_token_async(self, force=False, stale_token=None):
        """`self.access_token`이 유효한지 확인하고, 필요하면 쓰레드풀에서 갱신합니다.

        블로킹 `_refresh_token`을 executor에서 실행해 asyncio 이벤트 루프를 차단하지 않습니다.
        force=True 는 서버가 토큰을 무효화한 경우(8005)로, 만료 시각과 무관하게 재인증합니다.
        반환값: 사용 가능한 토큰이 준비되었으면 True (인증 실패/쓰로틀 시 False).
        """
        try:
            stale = stale_token if stale_token is not None else self.access_token
            loop = asyncio.get_running_loop()
            return bool(await loop.run_in_executor(None, self._refresh_token, stale, force))
        except Exception as e:
            logger.exception(f"Token refresh failed in _ensure_valid_token_async: {e}")
            return False

    def stop_websocket(self):
        """WebSocket 스레드와 이벤트 루프를 안전하게 중지합니다."""
        self._websocket_stop_event.set()
        self.is_websocket_connected = False
        loop = getattr(self, 'asyncio_loop', None)
        # 안전 셧다운: 루프가 살아있다면 셧다운 코루틴을 해당 루프에서 실행하도록 요청
        if loop and not loop.is_closed():
            try:
                # _shutdown_websocket는 루프 내부에서 웹소켓을 닫고 관련 태스크를 정리합니다
                fut = asyncio.run_coroutine_threadsafe(self._shutdown_websocket(), loop)
                # 기본 대기시간은 5초
                try:
                    fut.result(timeout=5)
                except (asyncio.CancelledError, concurrent.futures.CancelledError):
                    logger.info("WebSocket shutdown coroutine cancelled during shutdown.")
                except concurrent.futures.TimeoutError:
                    logger.warning("WebSocket shutdown coroutine timed out after 5 seconds.")
                except Exception as e:
                    logger.warning(f"Exception while waiting for websocket shutdown: {e}")
            except Exception as e:
                logger.warning(f"Failed to schedule websocket shutdown on loop: {e}")

        # 스레드 종료 대기
        if self.websocket_thread and self.websocket_thread.is_alive():
            self.websocket_thread.join(timeout=5)
            if self.websocket_thread.is_alive():
                logger.warning("WebSocket thread did not stop within timeout")
            else:
                logger.info("WebSocket thread stopped.")

    @notify_on_exception(fallback_return=None)
    async def _shutdown_websocket(self):
        """루프 내부에서 실행되는 안전한 웹소켓 셧다운 코루틴.

        - 열린 웹소켓을 닫음
        - 웹소켓 관련 대기중인 태스크들을 취소하고 대기
        - 내부 상태 정리 후 루프 중지 신호를 냄
        """
        try:
            # 1) 웹소켓이 열려있다면 닫기 (recv 대기 해제)
            if getattr(self, 'websocket', None):
                try:
                    await self.websocket.close()
                except Exception as e:
                    logger.warning(f"websocket.close() failed during shutdown: {e}")

            # 2) 현재 루프의 모든 태스크를 취소하되, 현재 셧다운 태스크는 제외
            try:
                current = asyncio.current_task()
                tasks = [t for t in asyncio.all_tasks() if t is not current]
                if tasks:
                    for t in tasks:
                        try:
                            t.cancel()
                        except Exception:
                            pass
                    await asyncio.gather(*tasks, return_exceptions=True)
            except Exception as e:
                logger.debug(f"Error while cancelling tasks during websocket shutdown: {e}")

        finally:
            # 상태 정리
            try:
                self.websocket = None
                self.is_websocket_connected = False
                self._websocket_logged_in = False
                self._websocket_login_sent = False
            except Exception:
                pass

    @notify_on_exception(fallback_return=None)
    async def _send_websocket_message(self, message):
        """WebSocket 서버로 메시지를 전송합니다. 필요 시 재연결과 사전 LOGIN 처리를 합니다."""
        # 메시지가 문자열인지 확인하고, `trnm`을 검사하기 위해 파싱된 객체도 유지합니다
        if not isinstance(message, str):
            message = json.dumps(message)
        try:
            message_obj = json.loads(message)
        except Exception:
            message_obj = {}
        send_attempted = False
        for attempt in range(2):  # 최대 2회 시도(재연결 포함)
            if not self.is_websocket_connected or not self.websocket:
                logger.info("WebSocket is not connected. Reconnecting...")
                await self._websocket_connect()
            if self.is_websocket_connected and self.websocket:
                try:
                    # 아직 로그인되어 있지 않고, 요청 메시지가 명시적인 LOGIN이 아닌 경우,
                    # 서버가 다른 메시지를 거부하지 않도록 먼저 LOGIN을 한 번 전송합니다.
                    trnm = message_obj.get('trnm') if isinstance(message_obj, dict) else None
                    if trnm != 'LOGIN' and not self._websocket_logged_in:
                        try:
                            if self._login_send_lock is not None:
                                async with self._login_send_lock:
                                    if not self._websocket_login_sent:
                                        await self.websocket.send(self._login_payload())
                                        self._websocket_login_sent = True
                            else:
                                if not self._websocket_login_sent:
                                    await self.websocket.send(self._login_payload())
                                    self._websocket_login_sent = True
                            # 로그인 확인을 위해 최대 약 1초(0.1s * 10회) 까지 대기합니다
                            for _ in range(10):
                                if self._websocket_logged_in:
                                    break
                                await asyncio.sleep(0.1)
                        except Exception as e:
                            logger.warning(f"사전 LOGIN 전송 실패: {e}")

                    if trnm == 'LOGIN':
                        # 재연결 중 토큰이 갱신됐을 수 있으므로 전송 시점의 최신 토큰으로 다시 만듭니다
                        message = self._login_payload()
                    await self.websocket.send(message)
                    send_attempted = True
                    break
                except Exception as e:
                    logger.error(f"WebSocket send failed (attempt {attempt+1}): {e}")
                    self.is_websocket_connected = False
                    self.websocket = None
            else:
                logger.warning("재연결 시도 이후에도 WebSocket이 연결되지 않았습니다.")
        if not send_attempted:
            logger.error("재연결 시도 후에도 WebSocket으로 메시지 전송에 실패했습니다.")
            # 다음 연결에서 다시 LOGIN을 시도할 수 있도록 login_sent 플래그를 리셋합니다
            self._websocket_login_sent = False
    @notify_on_exception(fallback_return=None)
    async def _handle_websocket_message(self, message):
        """들어오는 WebSocket 메시지를 처리합니다."""
        try:
            data = json.loads(message)
            trnm = data.get('trnm')
            
            if trnm == 'LOGIN':
                if data.get('return_code') == 0:
                    logger.info("WebSocket login successful.")
                    # reset retry counter on success
                    self._websocket_login_retries = 0
                    # mark login success
                    self._websocket_logged_in = True
                    self._websocket_login_sent = True
                    # LOGIN 이 성공한 뒤에야 이전 실시간 구독을 복구합니다
                    self._reg_retry_count = 0
                    self._login_gen += 1        # 새 로그인 세션: 구독을 다시 보내야 함
                    self._reg_sent = None
                    self._reg_backoff_until = 0.0
                    self._reg_backoff_key = None
                    self._schedule_reregister()
                else:
                    msg = str(data.get('return_msg', ''))
                    logger.warning(f"WebSocket login failed: {msg}")
                    # detect token-related failures and try re-authenticate + relogin
                    lower = msg.lower()
                    # 8005(서버 측 무효화)만 강제 재인증하고, 그 외 토큰 관련 메시지는 기존처럼 만료 시에만 갱신
                    server_invalidated = self._is_token_invalid_message(msg)
                    token_issue = server_invalidated or (
                        '토큰' in msg or '만료' in msg or '인증' in msg or 'expired' in lower or 'invalid token' in lower
                    )
                    if token_issue and self._websocket_login_retries < self._websocket_max_login_retries:
                        try:
                            # 토큰이 서버에서 무효화됐을 수 있으므로 만료 시각과 무관하게 재인증
                            refreshed = await self._ensure_valid_token_async(
                                force=server_invalidated, stale_token=self._last_login_token)
                            if refreshed:
                                # 실제로 새 토큰을 받은 시도만 재시도 횟수에 포함
                                self._websocket_login_retries += 1
                                logger.info(f"Attempting to re-login with refreshed token (attempt {self._websocket_login_retries})...")
                                await asyncio.sleep(0.2)
                                await self._send_websocket_message({'trnm': 'LOGIN', 'token': self.access_token})
                            else:
                                # 인증 실패/쓰로틀: null 토큰으로 LOGIN 하지 않고 끊어 재연결 루프에서 다시 시도
                                logger.warning("토큰 재발급 불가(인증 실패 또는 쓰로틀): 연결을 종료하고 재연결 시 재시도합니다.")
                                await self._drop_connection_for_reconnect()
                        except Exception as e:
                            logger.exception(f"Re-login attempt failed: {e}")
                    else:
                        # unrecoverable: 연결을 끊고 재연결 루프에 맡김
                        await self._drop_connection_for_reconnect()
                    
            elif trnm == 'PING':
                # PING 메시지에 대한 PONG 응답
                await self._send_websocket_message(data)

            elif trnm == 'REG':
                if data.get('return_code') == 0:
                    logger.info(f"Real-time registration successful.")
                    self._reg_retry_count = 0
                else:
                    logger.warning(f"Real-time registration failed: {data}")
                    self._reg_fail_gen += 1
                    self._reg_sent = None       # 거부된 등록은 '보낸 것'으로 취급하지 않음
                    # 구독 실패 시 시세가 끊기므로 제한적으로 재등록을 시도합니다 (재연결·LOGIN 성공 시에는 다시 시도됨)
                    if self._real_reg_info and self._reg_retry_count < REG_MAX_RETRIES:
                        self._reg_retry_count += 1
                        logger.info(f"실시간 등록 재시도 예약 ({self._reg_retry_count}/{REG_MAX_RETRIES})")
                        self._reg_backoff_until = time.monotonic() + REG_RETRY_DELAY_SEC
                        self._reg_backoff_key = self._reg_last_key
                        self._schedule_reregister()
                    elif self._real_reg_info:
                        # 재시도 한도 소진: 이 로그인 세션에서는 같은 구독을 더 보내지 않음
                        # (구독 목록이 바뀌거나 새로 LOGIN 하면 다시 시도)
                        logger.error("실시간 등록 재시도 한도를 초과했습니다. 다음 LOGIN 또는 구독 변경 시 다시 시도합니다.")
                        # 포기 처리는 실패한 전송의 구독에 적용 (그 사이 바뀐 최신 구독은 계속 전송 대상)
                        self._reg_sent = (self._login_gen, self._reg_last_key)

            elif trnm == 'REMOVE':
                if data.get('return_code') == 0:
                    logger.info(f"Real-time removal successful.")
                else:
                    logger.warning(f"Real-time removal failed: {data}")
                    
            elif trnm == 'REAL':
                # 실시간 체결 데이터 처리
                real_data = data.get('data', [])
                for item in real_data:
                    self._on_receive_real_data(item.get('item'), item.get('type'), item.get('values'))
                    
            elif trnm == 'SYSTEM':
                # 시스템 공지/알림 메시지 처리 (거래정지, 시스템 점검 등)
                code = data.get('code', '')
                message_text = data.get('message', '')
                # 필요시 중요한 시스템 메시지만 출력하도록 필터링
                if code != 'R00000':  # R00000은 일반 공지
                    logger.warning(f"[SYSTEM] {code}: {message_text}")
                # else: 
                #     print(f"[SYSTEM-INFO] {message_text}")  # 디버깅이 필요한 경우 주석 해제
                    
            else:
                # 알 수 없는 메시지 타입 (디버깅용)
                logger.warning(f"Unknown message type '{trnm}': {data}")
                
        except json.JSONDecodeError:
            logger.warning(f"Failed to decode WebSocket message: {message}")
        except Exception as e:
            logger.exception(f"Error handling WebSocket message: {e}")

    def _login_payload(self):
        """LOGIN 메시지를 현재 토큰으로 만들고, 사용한 토큰을 기록합니다."""
        token = self.access_token  # 기록과 전송에 같은 값을 쓰기 위해 한 번만 읽습니다
        self._last_login_token = token
        return json.dumps({'trnm': 'LOGIN', 'token': token})

    async def _drop_connection_for_reconnect(self):
        """WebSocket 스레드 안에서 연결만 끊고 로그인 상태를 초기화해 재연결 루프가 다시 LOGIN 하도록 합니다.

        동기 `disconnect()`는 스레드 `join()`을 하므로 WebSocket 스레드 자신에서 호출하면
        RuntimeError(cannot join current thread)로 로그인 플래그 초기화가 누락됩니다.
        """
        self.is_websocket_connected = False
        self._websocket_logged_in = False
        self._websocket_login_sent = False
        ws = getattr(self, 'websocket', None)
        if ws is not None:
            try:
                await ws.close()
            except Exception as e:
                logger.debug(f"Error closing websocket for reconnect: {e}")

    def disconnect(self):
        """WebSocket 연결을 종료합니다."""
        if self.is_websocket_connected and self.asyncio_loop:
            self.is_websocket_connected = False
            self.asyncio_loop.call_soon_threadsafe(asyncio.create_task, self.websocket.close())
        if self.websocket_thread:
            self.websocket_thread.join()
        # Reset login state
        self._websocket_logged_in = False
        self._websocket_login_sent = False