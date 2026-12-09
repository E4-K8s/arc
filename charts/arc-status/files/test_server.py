"""server.py 테스트. 실행: uv run --with pytest pytest -q -p no:cacheprovider charts/arc-status/files/test_server.py"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server

NS = "arc-runners-e4-python"
# 차트 기본값에는 환경 값(역할표)이 없으므로 예시 역할표를 테스트에 둔다.
SAMPLE_ROLES = json.dumps(
    {
        "default_namespace": NS,
        "roles": {
            "linux": {"candidates": [{"name": "arc-linux-low", "namespace": NS}], "fallback": "ubuntu-latest"},
            "linux-large": {"candidates": [{"name": "arc-linux-medium", "namespace": NS}], "fallback": "ubuntu-latest"},
            "windows": {"candidates": [], "fallback": "windows-latest"},
        },
    }
)


def pod(
    name: str,
    ns: str = NS,
    *,
    ready: bool = True,
    phase: str = "Running",
    deleting: bool = False,
) -> dict:
    meta: dict = {
        "labels": {server.SET_NAME_LABEL: name, server.SET_NAMESPACE_LABEL: ns}
    }
    if deleting:
        meta["deletionTimestamp"] = "2026-12-08T00:00:00Z"
    return {
        "metadata": meta,
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def roles(**spec: tuple[list[str], str]) -> dict:
    return {
        r: {"candidates": [(n, NS) for n in c], "fallback": f}
        for r, (c, f) in spec.items()
    }


# ---------- 판정 순수 함수 ----------


def test_sample_roles_parse_to_expected_initial_map():
    table = server.parse_roles(SAMPLE_ROLES)
    ready = server.ready_scale_sets([pod("arc-linux-low"), pod("arc-linux-medium")])
    assert server.pick_runners(table, ready, True) == {
        "linux": "arc-linux-low",
        "linux-large": "arc-linux-medium",
        "windows": "windows-latest",
    }
    assert list(table) == ["linux", "linux-large", "windows"]  # 응답 순서 = 역할표 순서


def test_listener_not_ready_falls_back():
    table = roles(linux=(["arc-linux-low"], "ubuntu-latest"))
    for p in (
        pod("arc-linux-low", ready=False),
        pod("arc-linux-low", phase="Pending"),
        pod("arc-linux-low", deleting=True),
    ):
        assert server.pick_runners(table, server.ready_scale_sets([p]), True) == {
            "linux": "ubuntu-latest"
        }


def test_second_candidate_used_when_first_dead():
    table = roles(linux=(["arc-linux-low", "arc-linux-medium"], "ubuntu-latest"))
    both = server.ready_scale_sets([pod("arc-linux-low"), pod("arc-linux-medium")])
    only_second = server.ready_scale_sets(
        [pod("arc-linux-low", ready=False), pod("arc-linux-medium")]
    )
    assert server.pick_runners(table, both, True) == {"linux": "arc-linux-low"}
    assert server.pick_runners(table, only_second, True) == {
        "linux": "arc-linux-medium"
    }


def test_api_error_or_controller_down_falls_back_everywhere():
    table = roles(
        linux=(["arc-linux-low"], "ubuntu-latest"), windows=([], "windows-latest")
    )
    ready = server.ready_scale_sets([pod("arc-linux-low")])
    fallback = {"linux": "ubuntu-latest", "windows": "windows-latest"}
    assert server.pick_runners(table, None, True) == fallback  # listener 조회 실패
    assert server.pick_runners(table, ready, False) == fallback  # 컨트롤러 없음·죽음


def test_no_resources_falls_back():
    table = roles(linux=(["arc-linux-low"], "ubuntu-latest"))
    assert server.pick_runners(table, server.ready_scale_sets([]), True) == {
        "linux": "ubuntu-latest"
    }
    assert server.deployment_ready(None) is False
    assert server.deployment_ready({"status": {}}) is False
    assert server.deployment_ready({"status": {"readyReplicas": 1}}) is True


def test_same_name_in_other_runner_namespace_does_not_match():
    table = roles(linux=(["arc-linux-low"], "ubuntu-latest"))
    other_org = server.ready_scale_sets([pod("arc-linux-low", ns="arc-runners-other")])
    assert server.pick_runners(table, other_org, True) == {"linux": "ubuntu-latest"}


def test_pod_missing_namespace_label_ignored():
    p = pod("arc-linux-low")
    del p["metadata"]["labels"][server.SET_NAMESPACE_LABEL]
    assert server.ready_scale_sets([p]) == frozenset()


def test_parse_roles_default_namespace_and_errors():
    text = json.dumps(
        {
            "default_namespace": NS,
            "roles": {
                "linux": {"candidates": [{"name": "a"}], "fallback": "ubuntu-latest"}
            },
        }
    )
    assert server.parse_roles(text) == {
        "linux": {"candidates": [("a", NS)], "fallback": "ubuntu-latest"}
    }
    bad = [
        "not json",
        "{}",
        json.dumps({"roles": {"linux": {"candidates": []}}}),
        json.dumps(
            {"roles": {"linux": {"candidates": [{"name": "a"}], "fallback": "x"}}}
        ),  # namespace 도 기본값도 없음
        json.dumps({"roles": {"linux": {"candidates": "a", "fallback": "x"}}}),
    ]
    for t in bad:
        with pytest.raises(server.RolesError):
            server.parse_roles(t)


# ---------- RunnerMap(캐시·역할표 재읽기·조회 실패) ----------


class FakeKube:
    def __init__(
        self,
        pods=None,
        *,
        controller_missing: bool = False,
        error: Exception | None = None,
    ):
        self.pods = pods if pods is not None else []
        self.deploy = (
            None if controller_missing else {"status": {"readyReplicas": 1}}
        )  # None = 404
        self.error = error
        self.calls = 0

    def get(self, path, query=None):
        self.calls += 1
        if self.error:
            raise self.error
        if path.endswith("/pods"):
            assert query == {"labelSelector": server.SET_NAME_LABEL}
            return {"items": self.pods}
        return self.deploy


def write_roles(path: Path, first: str) -> None:
    path.write_text(
        json.dumps(
            {
                "roles": {
                    "linux": {
                        "candidates": [{"name": first, "namespace": NS}],
                        "fallback": "ubuntu-latest",
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def make_map(tmp_path: Path, kube: FakeKube, ttl: float = 10.0) -> server.RunnerMap:
    roles_path = tmp_path / "roles.json"
    if not roles_path.exists():
        write_roles(roles_path, "arc-linux-low")
    return server.RunnerMap(
        roles_path, kube, "arc-systems", "arc-gha-rs-controller", ttl=ttl
    )


def test_runner_map_api_error_answers_fallback(tmp_path):
    rm = make_map(tmp_path, FakeKube(error=OSError("connection refused")))
    assert json.loads(rm.body()) == {"linux": "ubuntu-latest"}


def test_runner_map_controller_missing_answers_fallback(tmp_path):
    rm = make_map(
        tmp_path, FakeKube(pods=[pod("arc-linux-low")], controller_missing=True)
    )
    assert json.loads(rm.body()) == {"linux": "ubuntu-latest"}


def test_runner_map_caches_then_rereads_roles(tmp_path):
    kube = FakeKube(pods=[pod("arc-linux-low"), pod("arc-linux-medium")])
    rm = make_map(tmp_path, kube, ttl=10.0)
    assert json.loads(rm.body()) == {"linux": "arc-linux-low"}
    calls = kube.calls
    write_roles(tmp_path / "roles.json", "arc-linux-medium")
    assert json.loads(rm.body()) == {"linux": "arc-linux-low"}  # 캐시 안
    assert kube.calls == calls
    rm._at -= 11  # 캐시 만료
    assert json.loads(rm.body()) == {"linux": "arc-linux-medium"}  # 재시작 없이 새 표


def test_runner_map_invalid_roles_keeps_previous(tmp_path):
    rm = make_map(tmp_path, FakeKube(pods=[pod("arc-linux-low")]), ttl=0)
    assert json.loads(rm.body()) == {"linux": "arc-linux-low"}
    (tmp_path / "roles.json").write_text("{broken", encoding="utf-8")
    assert json.loads(rm.body()) == {"linux": "arc-linux-low"}


def test_runner_map_invalid_roles_from_start_returns_none(tmp_path):
    (tmp_path / "roles.json").write_text("{broken", encoding="utf-8")
    rm = make_map(tmp_path, FakeKube())
    assert rm.body() is None


def test_runner_map_concurrent_requests_refresh_once(tmp_path):
    kube = FakeKube(pods=[pod("arc-linux-low")])
    entered, release = threading.Event(), threading.Event()
    real_get = kube.get

    def held_get(path, query=None):
        # 첫 조회를 붙잡아 다른 요청이 갱신 중에 겹치게 함(잠금이 없으면 그 요청들도 조회)
        if kube.calls == 0:
            entered.set()
            release.wait(5)
        return real_get(path, query)

    kube.get = held_get
    rm = make_map(tmp_path, kube)
    first = threading.Thread(target=rm.body)
    first.start()
    assert entered.wait(5)
    others = [threading.Thread(target=rm.body) for _ in range(7)]
    for t in others:
        t.start()
    time.sleep(0.3)  # 잠금이 없으면 이 사이 나머지 요청이 모두 조회까지 감
    release.set()
    for t in [first, *others]:
        t.join(5)
    assert kube.calls == 2  # pods 1 + deployment 1


# ---------- HTTP ----------


@pytest.fixture
def http_base(tmp_path):
    rm = make_map(tmp_path, FakeKube(error=OSError("down")))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rm))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_http_runners_and_healthz(http_base):
    with urllib.request.urlopen(http_base + "/runners", timeout=5) as r:
        assert r.status == 200
        assert r.headers["Cache-Control"] == "no-store"
        assert r.headers["Content-Type"] == "application/json"
        assert json.loads(r.read()) == {"linux": "ubuntu-latest"}
    with urllib.request.urlopen(http_base + "/healthz", timeout=5) as r:
        assert r.status == 200 and r.read() == b"ok\n"


def test_http_unknown_path_404(http_base):
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(http_base + "/nodes", timeout=5)
    assert e.value.code == 404


def test_http_runners_503_when_roles_invalid_from_start(tmp_path):
    (tmp_path / "roles.json").write_text("{broken", encoding="utf-8")
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), server.make_handler(make_map(tmp_path, FakeKube()))
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(
                f"http://127.0.0.1:{srv.server_address[1]}/runners", timeout=5
            )
        assert e.value.code == 503
        assert e.value.headers["Cache-Control"] == "no-store"
        assert json.loads(e.value.read()) == {"error": "roles.json invalid"}
    finally:
        srv.shutdown()
        srv.server_close()
