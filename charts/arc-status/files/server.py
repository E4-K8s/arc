#!/usr/bin/env python3
"""GitHub Actions 역할 → 러너 라벨 응답 서버(arc-status).

워크플로는 역할(linux·linux-large·windows)만 말하고, 실제 runs-on 라벨은 이 서버가 클러스터 상태로 정한다.
역할마다 roles.json 의 후보 scale set 을 앞에서부터 보고 "listener 파드 Ready + ARC 컨트롤러 Ready" 인 첫 이름, 없으면 fallback
(GitHub 러너 라벨)을 답한다. 오프라인 ARC 로 보낸 job 은 실패하지 않고 24시간 queued 로 남으므로 보내기 전에 묻는 용도.

- GET /runners: {"<역할>": "<라벨>", ...}(roles.json 의 역할 순서). 노드·파드 이름은 담지 않음(로그인 없는 공개 주소)
- GET /healthz: 자기 자신만(k8s API 상태와 무관)
- 결과 10초 캐시, 갱신은 잠금으로 한 번만. 갱신 때 roles.json 도 다시 읽음(ConfigMap 폴더 마운트라 재시작 없이 반영)
- k8s API 오류·리소스 없음: 죽지 않고 해당 후보를 없음으로 보아 fallback
- 표준 라이브러리만 사용(이미지 빌드 없이 python slim 이미지 + ConfigMap)

실행: python3 server.py --roles /etc/arc-status/roles.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

LOG = logging.getLogger("arc-status")

SET_NAME_LABEL = "actions.github.com/scale-set-name"
SET_NAMESPACE_LABEL = "actions.github.com/scale-set-namespace"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
API_TIMEOUT_S = 3.0
CACHE_TTL_S = 10.0

# (scale set 이름, 러너 네임스페이스)
ScaleSet = tuple[str, str]


class RolesError(ValueError):
    """roles.json 형식 오류."""


# ---------- 순수 함수 ----------


def parse_roles(text: str) -> dict[str, dict[str, Any]]:
    """roles.json 본문 → {역할: {"candidates": [(이름, ns), ...], "fallback": 라벨}}. 형식이 틀리면 RolesError."""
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
        candidates: list[ScaleSet] = []
        for c in raw:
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
) -> dict[str, str]:
    """역할표 + 조회 결과 → {역할: 라벨}. ready 가 None(조회 실패)이거나 컨트롤러가 죽었으면 모두 fallback."""
    usable = ready if (ready is not None and controller_ok) else frozenset()
    result: dict[str, str] = {}
    for role, spec in roles.items():
        result[role] = next(
            (name for name, ns in spec["candidates"] if (name, ns) in usable),
            spec["fallback"],
        )
    return result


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

    def body(self) -> bytes | None:
        """캐시된 JSON 응답 본문. 올바른 역할표가 한 번도 없으면 None."""
        with self._lock:
            now = time.monotonic()
            if self._body is not None and now - self._at < self.ttl:
                return self._body
            roles = self._load_roles()
            if roles is None:
                return None
            ready, controller_ok = self._observe()
            mapping = pick_runners(roles, ready, controller_ok)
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
