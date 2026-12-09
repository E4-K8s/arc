# AGENTS.md

ARC(GitHub Actions Runner Controller) Helm 차트 3개(`charts/arc-controller`, `charts/arc-runners`, `charts/arc-status`)의 원본이다.
환경 값(조직 URL, 내부 주소, 노드 이름, 호스트 이름, 역할표)은 이 저장소에 넣지 않고 사용하는 쪽(k8s-gitops)의 values 에만 둔다.

## 변경 절차

1. 차트를 고친다. 서브차트(`gha-runner-scale-set*`)는 버전을 정확히 고정한다. 올릴 때는 세 차트를 함께 올린다.
2. `helm dependency build`·`helm lint`·`helm template`(arc-runners 는 `-f charts/arc-runners/ci/test-values.yaml`)로 렌더링하고,
   클러스터가 있으면 `kubectl diff`·`apply --dry-run=server` 로 운영 리소스 이름과 맞는지 본다. 이 PC 에 helm 이 없으면 kubectl 이 있는 호스트로 차트를 묶어 보낸다. 실제 적용은 하지 않는다.
3. arc-status 를 고쳤으면 `uv run --with pytest pytest -q charts/arc-status/files/test_server.py`.
4. 이름이 운영과 같아야 제자리 교체되는 값은 바꾸지 않는다: Deployment·ServiceAccount `arc-gha-rs-controller`,
   `arc-status` 의 리소스 이름·selector 라벨 `app: arc-status`, 역할표 ConfigMap 고정 이름 `arc-status-roles`, 러너 `runnerScaleSetName`.
5. 커밋은 Conventional Commits, 제목은 한국어, scope 는 차트 이름. `Co-authored-by` 줄은 넣지 않는다.
6. 릴리스: 세 차트의 `Chart.yaml` `version` 을 같은 판으로 올리고 `v<판>` 태그를 push 하면 `oci://ghcr.io/e4-k8s/charts` 로 올라간다.

태그는 main 에서 CI 가 통과한 커밋에만 단다(릴리스 워크플로는 lint·package·push 만 하고 전체 검사를 다시 돌리지 않는다).
