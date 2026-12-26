#!/usr/bin/env python3
"""Windows 공용 풀 대리 파드. ARC 가 job 마다 만드는 파드에서 돌며 job 을 직접 돌리지 않고, VM 풀 창구에서 VM 을 빌려 JIT 를 넘긴 뒤 끝날 때까지 기다린다.

표준 라이브러리만 쓴다. 입력(환경 변수 또는 마운트 파일, 저장소에는 값이 없음):
  ACTIONS_RUNNER_INPUT_JITCONFIG  ARC 가 넣는 일회용 러너 등록 정보(JIT). 로그·예외·명령줄 어디에도 남기지 않는다
  RUNNER_NAME                     러너 이름(파드 이름). 같은 이름으로 다시 요청하면 쓰던 VM 에 이어 붙는다
  WIN_SIZE                        등급 이름(low | medium | large | xlarge | 2xlarge | 새 등급). 있으면 이것을 쓴다
  WIN_SCALE_SET_NAME              WIN_SIZE 가 없을 때: 파드 라벨 actions.github.com/scale-set-name(vm-windows-<등급>)에서 등급을 읽는다
  BROKER_URL                      https://<창구 주소>:<포트>
  BROKER_TOKEN_FILE               전용 토큰 파일(기본 /etc/win-broker/token)
  BROKER_CERT_FILE                창구의 고정 인증서 PEM(기본 /etc/win-broker/broker.crt, SHA-256 으로 고정)
  POLL_SECONDS                    창구에 신호를 보내는 간격(기본 10)
  MAX_LIFE_HOURS                  파드 최대 수명(기본 6.5). 창구의 작업 상한보다 길게
동작: 창구에 POST /v1/request 를 주기적으로 보낸다(신호). state 가 done 이면 종료 코드 0. SIGTERM 도 0 으로 끝낸다(ARC 가 정상 종료로 봄).
창구에 닿지 않아도 계속 재시도하고(VM 안 job 은 창구와 무관하게 돈다), 인증 실패·요청 거절만 1 로 끝낸다.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import os
import signal
import ssl
import sys
import time
import urllib.parse

MAX_LIFE_S = 6.5 * 3600


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Fatal(Exception):
    """다시 해도 소용없는 오류(인증 실패·요청 거절). 메시지에 요청·응답 본문을 넣지 않는다."""


def cert_fingerprint(pem: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


class PinnedConnection(http.client.HTTPSConnection):
    """서버 인증서의 SHA-256 이 고정값과 같을 때만 요청을 보낸다(자체 서명 인증서)."""

    def __init__(self, host: str, port: int, fingerprint: str, timeout: float = 30):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host, port, timeout=timeout, context=ctx)
        self.fingerprint = fingerprint.lower()

    def connect(self) -> None:
        super().connect()
        der = self.sock.getpeercert(binary_form=True)
        if not der or not hmac.compare_digest(hashlib.sha256(der).hexdigest().encode(), self.fingerprint.encode()):
            self.close()
            raise ssl.SSLError("창구 인증서가 고정한 것과 다름")


class Client:
    def __init__(self, url: str, token: str, fingerprint: str, connect=None):
        u = urllib.parse.urlparse(url)
        self.host, self.port = u.hostname or "", u.port or 443
        self.token, self.fp = token, fingerprint
        self.connect = connect or (lambda: PinnedConnection(self.host, self.port, self.fp))

    def post_request(self, runner: str, size: str, jit: str) -> tuple[int, dict]:
        body = json.dumps({"runner": runner, "size": size, "jit": jit}).encode()
        conn = self.connect()
        try:
            conn.request("POST", "/v1/request", body=body,
                         headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            r = conn.getresponse()
            raw = r.read(1 << 20)
            try:
                d = json.loads(raw)
            except ValueError:
                d = {}
            return r.status, d if isinstance(d, dict) else {}
        finally:
            conn.close()


def run(client: Client, runner: str, size: str, jit: str, poll_s: float,
        sleep=time.sleep, clock=time.monotonic, max_life_s: float = MAX_LIFE_S) -> int:
    """창구와 대화한다. 반환값이 종료 코드. 취소(SIGTERM)는 SystemExit(0) 로 빠져나간다."""
    start = clock()
    last = None
    last_key = None
    auth_fail = 0
    net_fail = 0
    while True:
        if clock() - start > max_life_s:
            log("최대 수명 초과: 정상 종료(0)")
            return 0
        try:
            status, d = client.post_request(runner, size, jit if last in (None, "queued") else "")
        except (OSError, ssl.SSLError, http.client.HTTPException) as e:
            net_fail += 1
            if net_fail in (1, 10) or net_fail % 60 == 0:
                log(f"창구에 닿지 못함({type(e).__name__}) — 계속 재시도")
            sleep(min(60, poll_s * min(net_fail, 6)))
            continue
        net_fail = 0
        if status in (401, 403):
            auth_fail += 1
            if auth_fail >= 3:
                raise Fatal(f"창구 인증 실패({status}): 토큰·인증서 Secret 을 확인하세요")
            sleep(poll_s)
            continue
        auth_fail = 0
        if status != 200:
            if status >= 500:
                sleep(poll_s)
                continue
            raise Fatal(f"창구가 요청을 거절함({status}): {str(d.get('error', ''))[:80]}")
        state = d.get("state")
        key = (state, d.get("position"), d.get("slot"))
        if key != last_key:
            log(f"상태 {state}" + (f", 대기 {d['position']}번째" if d.get("position") else "") + (f", 슬롯 {d['slot']}" if d.get("slot") else ""))
        last, last_key = state, key
        if state == "done":
            log(f"배정 끝({d.get('result')}): 종료(0)")
            return 0
        sleep(poll_s)


SET_PREFIX = "vm-windows-"


def tier_from_env(env: dict[str, str]) -> str:
    """WIN_SIZE 가 있으면 그대로, 없으면 WIN_SCALE_SET_NAME 의 vm-windows- 뒤. 둘 다 없거나 접두어가 아니면 ValueError."""
    size = env.get("WIN_SIZE", "").strip()
    if size:
        return size
    name = env.get("WIN_SCALE_SET_NAME", "").strip()
    if not name:
        raise ValueError("등급을 알 수 없음: WIN_SIZE 도 WIN_SCALE_SET_NAME 도 없음")
    if not name.startswith(SET_PREFIX) or len(name) == len(SET_PREFIX):
        raise ValueError(f"WIN_SCALE_SET_NAME 이 {SET_PREFIX}<등급> 형식이 아님: {name[:40]}")
    return name[len(SET_PREFIX):]


def main(env: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    jit = env.pop("ACTIONS_RUNNER_INPUT_JITCONFIG", "")
    os.environ.pop("ACTIONS_RUNNER_INPUT_JITCONFIG", None)
    try:
        runner = env["RUNNER_NAME"]
        size = tier_from_env(env)
        url = env["BROKER_URL"]
        token = open(env.get("BROKER_TOKEN_FILE", "/etc/win-broker/token"), encoding="utf-8").read().strip()
        fp = cert_fingerprint(open(env.get("BROKER_CERT_FILE", "/etc/win-broker/broker.crt"), encoding="utf-8").read())
        poll = float(env.get("POLL_SECONDS", "10"))
        life_h = float(env.get("MAX_LIFE_HOURS", "6.5"))
        if not (math.isfinite(life_h) and life_h > 0):
            raise ValueError
    except (KeyError, OSError, ValueError) as e:
        log(f"설정 오류: {type(e).__name__} {e if isinstance(e, (KeyError, ValueError)) else ''}".rstrip())
        return 1
    if not jit:
        log("ACTIONS_RUNNER_INPUT_JITCONFIG 가 비어 있음")
        return 1

    def on_term(signum, frame):  # noqa: ARG001
        log("SIGTERM: 정상 종료(0). VM 은 창구가 job 상태를 보고 거둔다")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    try:
        return run(Client(url, token, fp), runner, size, jit, poll, max_life_s=life_h * 3600)
    except Fatal as e:
        log(str(e))
        return 1
    except Exception as e:  # noqa: BLE001 — 예외 문자열에 JIT 가 섞일 수 있어 종류만 남긴다
        log(f"예상 못한 오류: {type(e).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
