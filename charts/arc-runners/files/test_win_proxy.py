"""win-proxy.py 테스트. 실행: uv run --with pytest pytest -q -p no:cacheprovider charts/arc-runners/files/test_win_proxy.py"""

from __future__ import annotations

import os
import signal
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util

spec = importlib.util.spec_from_file_location("winproxy", Path(__file__).resolve().parent / "win-proxy.py")
assert spec and spec.loader
wp = importlib.util.module_from_spec(spec)
sys.modules["winproxy"] = wp
spec.loader.exec_module(wp)

JIT = "PROXY-JIT-SECRET-0123456789"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent: list[tuple[str, str, str]] = []

    def post_request(self, runner, size, jit):
        self.sent.append((runner, size, jit))
        r = self.replies.pop(0) if self.replies else (200, {"state": "running", "position": 0, "slot": "s"})
        if isinstance(r, Exception):
            raise r
        return r


def go(client, clock=None, poll=10, runner="pod-a"):
    clock = clock or Clock()
    return wp.run(client, runner, "low", JIT, poll, sleep=clock.sleep, clock=clock), clock


def test_given_done_when_polling_then_exit_zero_and_jit_only_while_queued(capsys) -> None:
    c = FakeClient([(200, {"state": "queued", "position": 2}), (200, {"state": "booting", "slot": "s"}), (200, {"state": "running"}), (200, {"state": "done", "result": "finished"})])
    code, _ = go(c)
    assert code == 0
    assert [s[2] for s in c.sent] == [JIT, JIT, "", ""]  # 큐에서 나간 뒤에는 JIT 를 다시 보내지 않음
    assert JIT not in capsys.readouterr().err


def test_given_network_errors_when_polling_then_retries_and_never_exits_early() -> None:
    c = FakeClient([OSError("x")] * 5 + [(200, {"state": "done"})])
    code, clock = go(c)
    assert code == 0 and len(c.sent) == 6 and clock.t > 0  # 신호가 끊긴 동안(창구 장애)에도 계속 시도하고, 끝나면 정상 종료


def test_given_unreachable_broker_when_life_exceeded_then_exit_zero() -> None:
    c = FakeClient([OSError("x")] * 100000)
    code, clock = go(c)
    assert code == 0 and clock.t > wp.MAX_LIFE_S


@pytest.mark.parametrize(("value", "expected"), [(None, 6.5 * 3600), ("72", 72 * 3600), ("0.5", 1800.0)])
def test_given_max_life_env_when_starting_then_seconds_passed_to_run(tmp_path, monkeypatch, value, expected) -> None:
    seen = {}
    monkeypatch.setattr(wp, "run", lambda *a, **k: seen.update(k) or 0)
    env = _env(tmp_path) if value is None else _env(tmp_path, MAX_LIFE_HOURS=value)
    assert wp.main(env) == 0 and seen["max_life_s"] == expected


@pytest.mark.parametrize("value", ["0", "-1", "abc", "nan", "inf"])
def test_given_invalid_max_life_when_starting_then_exit_one(tmp_path, monkeypatch, value) -> None:
    monkeypatch.setattr(wp, "run", lambda *a, **k: 0)  # 검증이 빠져도 실제 대기 루프에 들어가지 않게
    assert wp.main(_env(tmp_path, MAX_LIFE_HOURS=value)) == 1


def test_given_longer_max_life_when_broker_unreachable_then_waits_that_long() -> None:
    clock = Clock()
    assert wp.run(FakeClient([OSError("x")] * 100000), "pod-a", "2xlarge", JIT, 10,
                  sleep=clock.sleep, clock=clock, max_life_s=72 * 3600) == 0
    assert clock.t > 72 * 3600


def test_given_auth_failure_when_three_times_then_exit_one_without_secrets(capsys) -> None:
    c = FakeClient([(401, {})] * 5)
    with pytest.raises(wp.Fatal) as e:
        go(c)
    assert "인증 실패" in str(e.value) and JIT not in str(e.value)
    assert len(c.sent) == 3


def test_given_one_transient_401_when_then_continues() -> None:
    c = FakeClient([(401, {}), (200, {"state": "done"})])
    assert go(c)[0] == 0


def test_given_bad_request_when_rejected_then_fatal_with_short_message() -> None:
    with pytest.raises(wp.Fatal) as e:
        go(FakeClient([(400, {"error": "size 는 low 또는 large"})]))
    assert "400" in str(e.value)


def test_given_server_error_when_polling_then_retries() -> None:
    assert go(FakeClient([(500, {}), (200, {"state": "done"})]))[0] == 0


def test_given_same_runner_name_when_restarted_then_same_name_sent() -> None:
    a, b = FakeClient([(200, {"state": "done"})]), FakeClient([(200, {"state": "done"})])
    go(a, runner="pod-x")
    go(b, runner="pod-x")
    assert a.sent[0][0] == b.sent[0][0] == "pod-x"


def test_given_fingerprint_when_pem_then_sha256_hex() -> None:
    import hashlib

    der = b"\x30\x03\x02\x01\x05"
    assert wp.cert_fingerprint(ssl.DER_cert_to_PEM_cert(der)) == hashlib.sha256(der).hexdigest()


def _env(tmp_path, **extra):
    tok, crt = tmp_path / "token", tmp_path / "broker.crt"
    tok.write_text("tok\n")
    crt.write_text(ssl.DER_cert_to_PEM_cert(b"\x30\x03\x02\x01\x05"))
    env = {"RUNNER_NAME": "pod-a", "WIN_SIZE": "low", "BROKER_URL": "https://127.0.0.1:9", "BROKER_TOKEN_FILE": str(tok),
           "BROKER_CERT_FILE": str(crt), "ACTIONS_RUNNER_INPUT_JITCONFIG": JIT}
    env.update(extra)
    return env


def test_given_missing_jit_when_starting_then_exit_one_and_no_value_logged(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    env.pop("ACTIONS_RUNNER_INPUT_JITCONFIG")
    assert wp.main(env) == 1
    assert JIT not in capsys.readouterr().err


def test_given_missing_setting_when_starting_then_exit_one(tmp_path, capsys) -> None:
    env = _env(tmp_path)
    del env["BROKER_URL"]
    assert wp.main(env) == 1
    assert JIT not in capsys.readouterr().err


def test_given_unexpected_error_when_running_then_only_exception_type_logged(tmp_path, capsys, monkeypatch) -> None:
    def boom(*a, **k):
        raise ValueError(f"내부 오류 {JIT}")

    monkeypatch.setattr(wp, "run", boom)
    assert wp.main(_env(tmp_path)) == 1
    assert JIT not in capsys.readouterr().err


def test_given_sigterm_when_running_then_exit_code_zero(tmp_path) -> None:
    """실제 프로세스에 SIGTERM: 종료 코드 0. 창구가 없어도(연결 거부) 재시도 중에 받는다. 출력에 JIT 없음."""
    env = {**os.environ, **_env(tmp_path), "POLL_SECONDS": "0.2"}
    p = subprocess.Popen([sys.executable, str(Path(wp.__file__)), ], env=env, stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    import time

    time.sleep(1.0)
    p.send_signal(signal.SIGTERM)
    out, err = p.communicate(timeout=10)
    assert p.returncode == 0
    assert JIT not in out + err


def test_given_pinned_tls_when_posting_then_wrong_fingerprint_refused_and_right_one_works(tmp_path) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    r = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                        "-subj", "/CN=t", "-keyout", str(key), "-out", str(crt)], capture_output=True)
    if r.returncode != 0:
        pytest.skip("openssl 없음")
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers["Content-Length"])
            seen["body"] = json.loads(self.rfile.read(n))
            seen["auth"] = self.headers["Authorization"]
            data = b'{"state": "done", "result": "finished"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"https://127.0.0.1:{srv.server_address[1]}"
    good = wp.cert_fingerprint(crt.read_text())
    bad = wp.Client(url, "tok", "0" * 64)
    with pytest.raises((ssl.SSLError, OSError)):
        bad.post_request("pod-a", "low", JIT)
    assert "body" not in seen  # 인증서가 다르면 JIT·토큰을 보내지 않는다
    ok = wp.Client(url, "tok", good)
    assert ok.post_request("pod-a", "low", JIT) == (200, {"state": "done", "result": "finished"})
    assert seen["auth"] == "Bearer tok" and seen["body"]["jit"] == JIT
    srv.shutdown()


@pytest.mark.parametrize("env,expected", [
    ({"WIN_SCALE_SET_NAME": "vm-windows-gpu"}, "gpu"),
    ({"WIN_SCALE_SET_NAME": "vm-windows-2xlarge"}, "2xlarge"),
    ({"WIN_SIZE": "low", "WIN_SCALE_SET_NAME": "vm-windows-gpu"}, "low"),
    ({"WIN_SIZE": "low"}, "low"),
])
def test_given_env_when_reading_tier_then_win_size_first_else_label(env, expected) -> None:
    assert wp.tier_from_env(env) == expected


@pytest.mark.parametrize("env", [{}, {"WIN_SIZE": " "}, {"WIN_SCALE_SET_NAME": "linux-low"}, {"WIN_SCALE_SET_NAME": "vm-windows-"}])
def test_given_no_tier_when_reading_then_value_error(env) -> None:
    with pytest.raises(ValueError):
        wp.tier_from_env(env)


def test_given_tier_only_in_label_when_starting_then_label_tier_sent(tmp_path, monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(wp, "run", lambda client, runner, size, *a, **k: seen.setdefault("size", size) and 0)
    env = _env(tmp_path, WIN_SCALE_SET_NAME="vm-windows-gpu")
    del env["WIN_SIZE"]
    assert wp.main(env) == 0
    assert seen["size"] == "gpu"


def test_given_bad_label_when_starting_then_exit_one_with_clear_message(tmp_path, capsys) -> None:
    env = _env(tmp_path, WIN_SCALE_SET_NAME="other")
    del env["WIN_SIZE"]
    assert wp.main(env) == 1
    err = capsys.readouterr().err
    assert "WIN_SCALE_SET_NAME" in err and JIT not in err
