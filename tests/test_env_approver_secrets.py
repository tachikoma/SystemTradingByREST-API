"""EnvApprover: 인증키 평문 비저장·지문 대조·TTL 검증 (합성 sentinel 값만 사용)."""
import json
import logging
import time

import pytest

import util.env_approver as ea
from util.env_approver import EnvApprover, fingerprint

OLD = "SENTINEL_OLD_APPKEY_zz9911aa"
NEW = "SENTINEL_NEW_APPKEY_qq7733bb"
SEC = "SENTINEL_SECRETKEY_ww5522cc"
BOT = "123456:SENTINEL_BOT_TOKEN_xx"
ALL = (OLD, NEW, SEC, BOT)


@pytest.fixture
def env(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(ea, "send_telegram_message", lambda t, *a, **k: sent.append(t))
    monkeypatch.setattr(ea, "send_message", lambda t, *a, **k: sent.append(t))
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"KIWOOM_MOCK_APPKEY={NEW}\nKIWOOM_MOCK_SECRETKEY={SEC}\nRSI_BUY_THRESHOLD=4\n")
    applied = []
    ap = EnvApprover(bot_token=BOT, approver_chat_id="42", approvals_dir=str(tmp_path / "ap"),
                     apply_callback=lambda d: applied.append(dict(d)), dotenv_path=str(dotenv))
    ap.approvals_dir.mkdir(exist_ok=True)
    return ap, dotenv, sent, applied, tmp_path


def _cmd(ap, cmd, rid):
    ap._handle_update({"message": {"chat": {"id": 42}, "text": f"{cmd} {rid}"}})


def _all_files_text(tmp_path):
    return "".join(p.read_text() for p in (tmp_path / "ap").glob("*") if p.is_file())


def test_request_json_has_no_plaintext(env, caplog):
    ap, _, sent, _, tmp = env
    caplog.set_level(logging.DEBUG)
    rid = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW), "KIWOOM_MOCK_SECRETKEY": (None, SEC)})
    txt = _all_files_text(tmp)
    data = json.loads((tmp / "ap" / f"{rid}.json").read_text())
    m = data["keys"]["KIWOOM_MOCK_APPKEY"]
    assert (m["old_fp"], m["new_fp"]) == (fingerprint(OLD), fingerprint(NEW))
    assert set(m) == {"old_fp", "new_fp", "new_digest"}
    for s in ALL:
        assert s not in txt and s not in "\n".join(sent) and s not in caplog.text
    assert (tmp / "ap" / f"{rid}.json").stat().st_mode & 0o777 == 0o600


def test_reject_and_approve_resave_no_plaintext(env, caplog):
    ap, _, sent, applied, tmp = env
    caplog.set_level(logging.DEBUG)
    r1 = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW)})
    _cmd(ap, "/reject", r1)
    r2 = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW), "KIWOOM_MOCK_SECRETKEY": (None, SEC)})
    _cmd(ap, "/approve", r2)
    assert json.loads((tmp / "ap" / f"{r1}.json").read_text())["status"] == "rejected"
    assert json.loads((tmp / "ap" / f"{r2}.json").read_text())["status"] == "approved"
    assert applied == []  # 인증키는 재시작 필요 키 → 자동 적용 없음
    for s in ALL:
        assert s not in _all_files_text(tmp) and s not in "\n".join(sent) and s not in caplog.text


def test_stale_when_env_changed(env):
    ap, dotenv, sent, applied, tmp = env
    rid = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW)})
    dotenv.write_text("KIWOOM_MOCK_APPKEY=SENTINEL_ANOTHER_VALUE_1234\n")
    _cmd(ap, "/approve", rid)
    d = json.loads((tmp / "ap" / f"{rid}.json").read_text())
    assert d["status"] == "rejected" and d["reason"] == "stale"
    assert "SENTINEL_ANOTHER_VALUE_1234" not in _all_files_text(tmp) + "\n".join(sent)
    assert applied == []


def test_ttl_expired(env):
    ap, _, _, applied, tmp = env
    rid = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW)})
    f = tmp / "ap" / f"{rid}.json"
    d = json.loads(f.read_text()); d["created_at"] = time.time() - 1801
    f.write_text(json.dumps(d))
    _cmd(ap, "/approve", rid)
    d = json.loads(f.read_text())
    assert d["status"] == "expired" and applied == []


def test_ttl_env_override(env, monkeypatch):
    monkeypatch.setenv("ENV_APPROVAL_TTL", "60")
    assert EnvApprover(bot_token=BOT, approvals_dir=str(env[4] / "ap")).ttl_sec == 60.0
    monkeypatch.delenv("ENV_APPROVAL_TTL")
    assert EnvApprover(bot_token=BOT, approvals_dir=str(env[4] / "ap")).ttl_sec == 1800.0


def test_strategy_setting_regression(env):
    """일반 전략 설정 승인: 승인 시점에 .env 값을 재조회해 콜백에 (old,new) 형태로 전달."""
    ap, _, _, applied, tmp = env
    rid = ap.create_request({"RSI_BUY_THRESHOLD": ("3", "4")})
    _cmd(ap, "/approve", rid)
    assert applied == [{"RSI_BUY_THRESHOLD": (None, "4")}]
    assert json.loads((tmp / "ap" / f"{rid}.json").read_text())["applied"] is True


def test_legacy_plaintext_file_not_resaved(env):
    ap, _, sent, applied, tmp = env
    f = tmp / "ap" / "deadbeef.json"
    legacy = json.dumps({"id": "deadbeef", "changed": {"K_APPKEY": [OLD, NEW]}, "created_at": time.time(), "status": "pending"})
    f.write_text(legacy)
    _cmd(ap, "/approve", "deadbeef")
    assert f.read_text() == legacy and applied == []
    assert not any(s in "\n".join(sent) for s in (OLD, NEW))


def test_rid_path_traversal_rejected(env):
    ap, _, sent, _, _ = env
    _cmd(ap, "/approve", "../../etc/passwd")
    assert any("형식" in m for m in sent)


def test_exception_paths_do_not_leak(env, caplog, monkeypatch):
    ap, _, sent, _, tmp = env
    caplog.set_level(logging.DEBUG)
    # 콜백 예외 메시지에 값이 들어 있어도 로그/전송문에 남지 않아야 함
    def boom(d):
        raise ValueError(f"bad value {d}")
    ap.apply_callback = boom
    rid = ap.create_request({"RSI_BUY_THRESHOLD": ("3", "4")})
    _cmd(ap, "/approve", rid)
    # 네트워크 예외(URL에 봇 토큰 포함) 마스킹
    import requests
    class S:
        def mount(self, *a, **k): pass
        def get(self, url, **k): raise requests.exceptions.ConnectionError(f"HTTPSConnectionPool url: /bot{BOT}/getUpdates")
    monkeypatch.setattr(ea.requests, "Session", lambda: S())
    ap._get_updates()
    out = caplog.text + "\n".join(sent)
    assert BOT not in out and "bad value" not in out
    assert "Traceback" not in caplog.text


# ---- Codex 리뷰 반영 ----
def test_real_notifier_send_failure_does_not_leak_token(monkeypatch, caplog):
    """발송 함수를 stub 하지 않고 requests.post 만 합성 예외로 대체."""
    import requests
    import util.notifier as nt
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    caplog.set_level(logging.DEBUG)

    def post(url, **k):
        raise requests.exceptions.ConnectionError(f"HTTPSConnectionPool: /bot{BOT}/sendMessage {NEW}")
    monkeypatch.setattr(nt.requests, "post", post)
    assert nt.send_telegram_message("hello") is False
    assert nt.send_telegram_traceback("x" * 3000) is False

    class R:
        status_code = 400
        text = f"bad /bot{BOT}/ {NEW}"
        def json(self): return {"ok": False, "description": BOT}
    monkeypatch.setattr(nt.requests, "post", lambda *a, **k: R())
    nt.send_telegram_message("hello")
    nt.send_telegram_traceback("x" * 3000)

    def post2(url, **k):
        raise RuntimeError(f"boom {BOT} {NEW}")
    monkeypatch.setattr(nt.requests, "post", post2)
    nt.send_telegram_message("hello")
    for s in (BOT, NEW):
        assert s not in caplog.text
    assert "Traceback" not in caplog.text


def test_approver_flow_with_real_notifier_no_leak(env, monkeypatch, caplog):
    import requests
    import util.notifier as nt
    ap, _, _, _, tmp = env
    monkeypatch.setattr(ea, "send_telegram_message", nt.send_telegram_message)
    monkeypatch.setattr(ea, "send_message", nt.send_message)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(nt.requests, "post", lambda url, **k: (_ for _ in ()).throw(
        requests.exceptions.ConnectionError(f"/bot{BOT}/sendMessage")))
    caplog.set_level(logging.DEBUG)
    rid = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW)})
    _cmd(ap, "/approve", rid)
    assert BOT not in caplog.text and NEW not in caplog.text + _all_files_text(tmp)


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-5", "abc", ""])
def test_ttl_invalid_values_fall_back(bad):
    assert EnvApprover(bot_token=BOT, ttl_sec=bad).ttl_sec == 1800.0


@pytest.mark.parametrize("bad", ["nan", "inf", -1, 0, None, "x", "FUTURE"])
def test_created_at_invalid_rejected(env, bad):
    ap, _, _, applied, tmp = env
    rid = ap.create_request({"RSI_BUY_THRESHOLD": ("3", "4")})
    f = tmp / "ap" / f"{rid}.json"
    d = json.loads(f.read_text())
    d["created_at"] = time.time() + 3600 if bad == "FUTURE" else bad
    f.write_text(json.dumps(d).replace('"nan"', 'NaN').replace('"inf"', 'Infinity'))
    _cmd(ap, "/approve", rid)
    assert json.loads(f.read_text())["status"] == "rejected" and applied == []


def test_single_snapshot_on_multikey_race(env, monkeypatch):
    """승인 중 .env 가 바뀌어도 한 번 읽은 스냅샷으로만 대조/적용한다."""
    ap, dotenv, _, applied, tmp = env
    dotenv.write_text("RSI_BUY_THRESHOLD=4\nCASH_RESERVE_RATIO=0.3\n")
    rid = ap.create_request({"RSI_BUY_THRESHOLD": ("3", "4"), "CASH_RESERVE_RATIO": ("0.2", "0.3")})
    calls = {"n": 0}
    orig = ea.dotenv_values

    def racing(*a, **k):
        calls["n"] += 1
        r = orig(*a, **k)
        dotenv.write_text("RSI_BUY_THRESHOLD=9\nCASH_RESERVE_RATIO=0.9\n")  # 읽은 뒤 교체
        return r
    monkeypatch.setattr(ea, "dotenv_values", racing)
    _cmd(ap, "/approve", rid)
    assert calls["n"] == 1
    assert applied == [{"RSI_BUY_THRESHOLD": (None, "4"), "CASH_RESERVE_RATIO": (None, "0.3")}]


def test_snapshot_retry_then_give_up(env, monkeypatch):
    ap, dotenv, sent, applied, tmp = env
    rid = ap.create_request({"RSI_BUY_THRESHOLD": ("3", "4")})
    n = {"i": 0}
    real = type(dotenv).stat

    def flip(self, *a, **k):
        r = real(self, *a, **k)
        if self == dotenv:
            n["i"] += 1
            dotenv.write_text("RSI_BUY_THRESHOLD=4\n" + "#" * n["i"])  # 읽는 동안 계속 변경
        return r
    monkeypatch.setattr(type(dotenv), "stat", flip)
    _cmd(ap, "/approve", rid)
    monkeypatch.undo()
    assert applied == [] and json.loads((tmp / "ap" / f"{rid}.json").read_text())["status"] == "pending"


def test_integrity_uses_full_salted_digest(env):
    ap, _, _, _, tmp = env
    rid = ap.create_request({"KIWOOM_MOCK_APPKEY": (OLD, NEW)})
    d = json.loads((tmp / "ap" / f"{rid}.json").read_text())
    m = d["keys"]["KIWOOM_MOCK_APPKEY"]
    assert len(m["new_digest"]) == 64 and m["new_digest"] != m["new_fp"]
    assert m["new_digest"] == ea.salted_digest(d["salt"], NEW)
