#!/usr/bin/env python3
"""GitHub Actions 역할 → 러너 라벨 응답 서버(arc-status).

워크플로는 역할(linux·linux-large·windows)만 말하고, 실제 runs-on 라벨은 이 서버가 클러스터 상태로 정한다.
역할마다 roles.json 의 후보 scale set 을 앞에서부터 보고 "listener 파드 Ready + ARC 컨트롤러 Ready" 인 첫 이름, 없으면 fallback
(GitHub 러너 라벨)을 답한다. 오프라인 ARC 로 보낸 job 은 실패하지 않고 24시간 queued 로 남으므로 보내기 전에 묻는 용도.

- GET /runners: {"<역할>": "<라벨>", ...}(roles.json 의 역할 순서). 노드·파드 이름은 담지 않음(로그인 없는 공개 주소)
- GET /healthz: 자기 자신만(k8s API 상태와 무관)
- 후보는 scale set(`{name, namespace}`) 또는 외부 상태 URL(`{status_url, label}`) 두 종류.
  status 후보는 그 URL 의 GET 응답 `{usable, state, age_s, warn}` 에서 usable 이 불리언 true 이고 age_s 가 0~60 일 때만 쓴다
  (응답 4KB 상한, timeout 3초, 30초 캐시, 오류·형식 불일치는 fallback). `warn` 은 로그에만 남기고 공개 응답에 내지 않음
- 결과 10초 캐시, 갱신은 잠금으로 한 번만. 갱신 때 roles.json 도 다시 읽음(ConfigMap 폴더 마운트라 재시작 없이 반영)
- k8s API 오류·리소스 없음: 죽지 않고 해당 후보를 없음으로 보아 fallback
- 표준 라이브러리만 사용(이미지 빌드 없이 python slim 이미지 + ConfigMap)

실행: python3 server.py --roles /etc/arc-status/roles.json
"""

from __future__ import annotations

import argparse
import json
import math
import logging
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

LOG = logging.getLogger("arc-status")

SET_NAME_LABEL = "actions.github.com/scale-set-name"
SET_NAMESPACE_LABEL = "actions.github.com/scale-set-namespace"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
API_TIMEOUT_S = 3.0
CACHE_TTL_S = 10.0
STATUS_TTL_S = 30.0
STATUS_TIMEOUT_S = 3.0
STATUS_MAX_BYTES = 4096
STATUS_MAX_AGE_S = 60.0

# (scale set 이름, 러너 네임스페이스)
ScaleSet = tuple[str, str]


@dataclass(frozen=True)
class StatusSource:
    """외부 상태 URL 후보: usable 이면 label 을 답한다."""

    url: str
    label: str


Candidate = ScaleSet | StatusSource


class RolesError(ValueError):
    """roles.json 형식 오류."""


# ---------- 순수 함수 ----------


def parse_roles(text: str) -> dict[str, dict[str, Any]]:
    """roles.json 본문 → {역할: {"candidates": [(이름, ns) | StatusSource, ...], "fallback": 라벨}}. 형식이 틀리면 RolesError."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as e:
        raise RolesError(f"roles.json JSON 해석 실패: {e}") from e
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("roles"), dict)
        or not doc["roles"]
    ):
        raise RolesError(
            'roles.json 형식 오류: 최상위에 비어 있지 않은 "roles" 객체 필요'
        )
    default_ns = doc.get("default_namespace")
    if default_ns is not None and (not isinstance(default_ns, str) or not default_ns):
        raise RolesError(
            'roles.json 형식 오류: "default_namespace" 는 비어 있지 않은 문자열'
        )
    roles: dict[str, dict[str, Any]] = {}
    for role, spec in doc["roles"].items():
        if not isinstance(spec, dict):
            raise RolesError(f"역할 {role!r} 형식 오류: 객체 필요")
        fallback = spec.get("fallback")
        if not isinstance(fallback, str) or not fallback:
            raise RolesError(f'역할 {role!r} 형식 오류: "fallback" 라벨(문자열) 필요')
        raw = spec.get("candidates", [])
        if not isinstance(raw, list):
            raise RolesError(f'역할 {role!r} 형식 오류: "candidates" 는 목록')
        candidates: list[Candidate] = []
        for c in raw:
            if isinstance(c, dict) and "status_url" in c:
                url, label = c.get("status_url"), c.get("label")
                if (
                    set(c) - {"status_url", "label"}
                    or not isinstance(url, str)
                    or urllib.parse.urlsplit(url).scheme not in ("http", "https")
                    or not isinstance(label, str)
                    or not label
                ):
                    raise RolesError(
                        f'역할 {role!r} 후보 형식 오류: {c!r} — {{"status_url": http(s) URL, "label": ...}} 필요'
                    )
                candidates.append(StatusSource(url, label))
                continue
            name = c.get("name") if isinstance(c, dict) else None
            ns = c.get("namespace", default_ns) if isinstance(c, dict) else None
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(ns, str)
                or not ns
            ):
                raise RolesError(
                    f'역할 {role!r} 후보 형식 오류: {c!r} — {{"name": ..., "namespace": ...}} 필요'
                    '(namespace 를 빼려면 "default_namespace" 지정)'
                )
            candidates.append((name, ns))
        roles[role] = {"candidates": candidates, "fallback": fallback}
    return roles


def _pod_ready(pod: Mapping[str, Any]) -> bool:
    """Running·종료 중 아님·Ready 조건 True."""
    meta = pod.get("metadata") or {}
    status = pod.get("status") or {}
    if meta.get("deletionTimestamp") or status.get("phase") != "Running":
        return False
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or []
    )


def ready_scale_sets(pods: Iterable[Mapping[str, Any]]) -> frozenset[ScaleSet]:
    """listener 파드 목록 → Ready 인 (scale set 이름, 러너 네임스페이스) 집합. 두 라벨이 다 있어야 셈."""
    ready: set[ScaleSet] = set()
    for pod in pods:
        labels = (pod.get("metadata") or {}).get("labels") or {}
        name, ns = labels.get(SET_NAME_LABEL), labels.get(SET_NAMESPACE_LABEL)
        if name and ns and _pod_ready(pod):
            ready.add((name, ns))
    return frozenset(ready)


def deployment_ready(deploy: Mapping[str, Any] | None) -> bool:
    """Deployment 의 Ready 복제본이 1 이상."""
    if not deploy:
        return False
    return int((deploy.get("status") or {}).get("readyReplicas") or 0) >= 1


def pick_runners(
    roles: Mapping[str, Mapping[str, Any]],
    ready: frozenset[ScaleSet] | None,
    controller_ok: bool,
    status_ok: Mapping[str, bool] | None = None,
) -> dict[str, str]:
    """역할표 + 조회 결과 → {역할: 라벨}.

    scale set 후보: ready 가 None(조회 실패)이거나 컨트롤러가 죽었으면 fallback(이 규칙은 scale set 에만 적용).
    status 후보: status_ok[url] 이 True 일 때만 그 label(없거나 False 면 건너뜀).
    """
    usable = ready if (ready is not None and controller_ok) else frozenset()
    status_ok = status_ok or {}
    result: dict[str, str] = {}
    for role, spec in roles.items():
        label = spec["fallback"]
        for c in spec["candidates"]:
            if isinstance(c, StatusSource):
                if status_ok.get(c.url) is True:
                    label = c.label
                    break
            elif c in usable:
                label = c[0]
                break
        result[role] = label
    return result


def evaluate_status(raw: bytes) -> tuple[bool, str]:
    """상태 응답 본문 → (usable, warn). usable 은 불리언 true 이고 age_s 가 0~60 인 수일 때만 True. 형식 오류는 (False, "")."""
    if len(raw) > STATUS_MAX_BYTES:
        return False, ""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError·JSONDecodeError 포함
        return False, ""
    if not isinstance(doc, dict):
        return False, ""
    warn = doc.get("warn")
    warn_text = warn if isinstance(warn, str) else ""
    age = doc.get("age_s")
    ok = (
        doc.get("usable") is True
        and isinstance(age, int | float)
        and not isinstance(age, bool)
        and (isinstance(age, int) or math.isfinite(age))  # 거대 정수는 float 변환 없이 비교
        and 0 <= age <= STATUS_MAX_AGE_S
    )
    return ok, warn_text


def fetch_status(url: str, timeout: float = STATUS_TIMEOUT_S) -> tuple[bool, str]:
    """상태 URL GET → (usable, warn). 연결 실패·timeout·4KB 초과·형식 오류는 (False, "")."""
    deadline = time.monotonic() + timeout  # urlopen timeout 은 소켓 연산 단위라 전체 마감을 따로 둠
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            chunks: list[bytes] = []
            total = 0
            while total <= STATUS_MAX_BYTES:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"전체 {timeout}초 초과")
                chunk = resp.read1(512)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
    except Exception as e:  # noqa: BLE001 — 어떤 조회 오류든 fallback
        LOG.warning("상태 조회 실패(%s): %s", url, e)
        return False, ""
    return evaluate_status(raw)


# ---------- k8s API ----------


class KubeClient:
    """서비스어카운트 토큰으로 k8s API GET(호출마다 timeout)."""

    def __init__(self, timeout: float = API_TIMEOUT_S) -> None:
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if not host:
            raise RuntimeError(
                "k8s API 주소 확인 실패: KUBERNETES_SERVICE_HOST 없음(클러스터 안에서 실행 필요)"
            )
        self.base = (
            f"https://{host}:{port}" if ":" not in host else f"https://[{host}]:{port}"
        )
        self.timeout = timeout
        self.ctx = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))

    def get(
        self, path: str, query: Mapping[str, str] | None = None
    ) -> dict[str, Any] | None:
        """GET 결과 JSON. 404 는 None, 그 밖의 오류는 예외."""
        token = (
            (SA_DIR / "token").read_text(encoding="utf-8").strip()
        )  # 토큰 회전 대비 매번 읽음
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(
                req, timeout=self.timeout, context=self.ctx
            ) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise


class RunnerMap:
    """역할표 읽기 + 클러스터 조회 + 10초 캐시."""

    def __init__(
        self,
        roles_path: Path,
        kube: KubeClient,
        arc_namespace: str,
        controller: str,
        ttl: float = CACHE_TTL_S,
        status_fetch: Callable[[str], tuple[bool, str]] = fetch_status,
        status_ttl: float = STATUS_TTL_S,
    ) -> None:
        self.roles_path = roles_path
        self.kube = kube
        self.arc_namespace = arc_namespace
        self.controller = controller
        self.ttl = ttl
        self._lock = threading.Lock()
        self._roles: dict[str, dict[str, Any]] | None = None
        self._body: bytes | None = None
        self._at = 0.0
        self._last_note = ""
        self.status_fetch = status_fetch
        self.status_ttl = status_ttl
        self._status: dict[str, tuple[float, bool]] = {}  # url → (조회 시각, usable)
        self._status_guard = threading.Lock()  # 딕셔너리 접근만(조회 중에는 잡지 않음)
        self._status_inflight: dict[str, threading.Event] = {}
        self._last_warn: dict[str, str] = {}

    def _note(self, msg: str) -> None:
        """같은 내용이 이어지면 한 번만 로그."""
        if msg != self._last_note:
            LOG.info("%s", msg)
            self._last_note = msg

    def _load_roles(self) -> dict[str, dict[str, Any]] | None:
        try:
            self._roles = parse_roles(self.roles_path.read_text(encoding="utf-8"))
        except (OSError, RolesError) as e:
            # 틀린 표를 올려도 직전의 올바른 표로 계속 답함
            LOG.error("역할표 읽기 실패(직전 표 유지): %s", e)
        return self._roles

    def _observe(self) -> tuple[frozenset[ScaleSet] | None, bool]:
        ns = urllib.parse.quote(self.arc_namespace)
        try:
            pods = self.kube.get(
                f"/api/v1/namespaces/{ns}/pods", {"labelSelector": SET_NAME_LABEL}
            )
            ready = ready_scale_sets((pods or {}).get("items") or [])
        except Exception as e:  # noqa: BLE001 — 어떤 조회 오류든 fallback 으로 답해야 함
            LOG.warning("listener 조회 실패: %s", e)
            ready = None
        try:
            deploy = self.kube.get(
                f"/apis/apps/v1/namespaces/{ns}/deployments/{urllib.parse.quote(self.controller)}"
            )
            controller_ok = deployment_ready(deploy)
        except Exception as e:  # noqa: BLE001
            LOG.warning("컨트롤러 조회 실패: %s", e)
            controller_ok = False
        return ready, controller_ok

    def _status_urls(self) -> list[str]:
        """역할표 파일에서 status 후보 URL 목록(잠금 밖에서 읽기만 함, 오류면 직전 표)."""
        try:
            roles = parse_roles(self.roles_path.read_text(encoding="utf-8"))
        except (OSError, RolesError):
            roles = self._roles
        urls: list[str] = []
        for spec in (roles or {}).values():
            for c in spec["candidates"]:
                if isinstance(c, StatusSource) and c.url not in urls:
                    urls.append(c.url)
        return urls

    def _refresh_status(self) -> dict[str, bool]:
        """status URL 별 usable(30초 캐시). 조회는 body() 의 잠금 밖. 다른 스레드가 조회 중이면 직전 값을 씀."""
        out: dict[str, bool] = {}
        for url in self._status_urls():
            now = time.monotonic()
            wait_for: threading.Event | None = None
            mine: threading.Event | None = None
            with self._status_guard:
                entry = self._status.get(url)
                at, usable = entry if entry else (-math.inf, False)
                if now - at >= self.status_ttl:
                    inflight = self._status_inflight.get(url)
                    if inflight is None:
                        mine = self._status_inflight[url] = threading.Event()
                    elif entry is None:
                        wait_for = inflight  # 콜드: 값이 없으니 조회가 끝나길 기다림
            if wait_for is not None:
                wait_for.wait(STATUS_TIMEOUT_S + 1)
                with self._status_guard:
                    usable = self._status.get(url, (0.0, False))[1]
            if mine is not None:
                try:
                    usable, warn = self.status_fetch(url)
                except Exception as e:  # noqa: BLE001
                    LOG.warning("상태 조회 실패(%s): %s", url, e)
                    usable, warn = False, ""
                with self._status_guard:
                    self._status[url] = (time.monotonic(), usable)
                    self._status_inflight.pop(url, None)
                    changed = self._last_warn.get(url) != warn
                    self._last_warn[url] = warn
                mine.set()
                if warn and changed:
                    LOG.warning("상태 경고(%s): %s", url, warn)  # 공개 응답에는 내지 않음
            out[url] = usable
        return out

    def body(self) -> bytes | None:
        """캐시된 JSON 응답 본문. 올바른 역할표가 한 번도 없으면 None."""
        with self._lock:
            if self._body is not None and time.monotonic() - self._at < self.ttl:
                return self._body
        status_ok = self._refresh_status()  # 잠금 밖: 느린 상태 서버가 다른 요청을 막지 않음
        with self._lock:
            now = time.monotonic()
            if self._body is not None and now - self._at < self.ttl:
                return self._body
            roles = self._load_roles()
            if roles is None:
                return None
            ready, controller_ok = self._observe()
            mapping = pick_runners(roles, ready, controller_ok, status_ok)
            self._note(
                f"역할 배정: {mapping} (컨트롤러 Ready={controller_ok}, 조회 실패={ready is None})"
            )
            self._body = json.dumps(
                mapping, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            self._at = now
            return self._body


def make_handler(runner_map: RunnerMap) -> type[BaseHTTPRequestHandler]:
    """RunnerMap 을 쓰는 요청 처리기 클래스."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "arc-status"
        sys_version = ""

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/healthz":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
            elif path == "/runners":
                body = runner_map.body()
                if body is None:
                    self._send(
                        503, b'{"error":"roles.json invalid"}', "application/json"
                    )
                else:
                    self._send(200, body, "application/json")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        do_HEAD = do_GET

        def log_message(self, format: str, *args: Any) -> None:
            pass  # probe·요청마다 남기지 않음(배정 변화만 RunnerMap 이 남김)

    return Handler


def build_parser() -> argparse.ArgumentParser:
    """명령행 인자 정의."""
    p = argparse.ArgumentParser(
        description="GitHub Actions 역할 → 러너 라벨 응답 서버",
        epilog="예: python3 server.py --roles /etc/arc-status/roles.json --port 8080",
    )
    p.add_argument("--roles", type=Path, required=True, help="역할표 JSON 경로")
    p.add_argument("--port", type=int, default=8080, help="수신 포트(기본 8080)")
    p.add_argument(
        "--arc-namespace",
        default="arc-systems",
        help="ARC 컨트롤러·listener 네임스페이스",
    )
    p.add_argument(
        "--controller",
        default="arc-gha-rs-controller",
        help="ARC 컨트롤러 Deployment 이름",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    """서버 실행."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        kube = KubeClient()
    except (RuntimeError, OSError) as e:
        LOG.error("%s", e)
        return 1
    runner_map = RunnerMap(args.roles, kube, args.arc_namespace, args.controller)
    server = ThreadingHTTPServer(("", args.port), make_handler(runner_map))
    server.daemon_threads = True
    LOG.info("수신 시작: :%d, 역할표 %s", args.port, args.roles)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _utf8_streams() -> None:
    """stdin·stdout·stderr UTF-8 고정, 자식 파이썬 출력도 UTF-8. 한글 Windows(cp949)의 인코딩 오류·글자 깨짐 방지."""
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _utf8_streams()
    sys.exit(main())
