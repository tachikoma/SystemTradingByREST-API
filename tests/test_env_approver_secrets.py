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
    assert data["keys"]["KIWOOM_MOCK_APPKEY"] == {"old_fp": fingerprint(OLD), "new_fp": fingerprint(NEW)}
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
