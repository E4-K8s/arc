# arc

[Actions Runner Controller(ARC)](https://github.com/actions/actions-runner-controller)를 GitOps 로 운영하기 위한 Helm 차트 3개입니다.
차트는 `oci://ghcr.io/e4-k8s/charts` 로 배포되고, 환경 값은 사용하는 쪽 values 에서 넣습니다. 세 차트는 같은 판 번호로 함께 나갑니다(태그 `v<판>`).

| 차트 | 용도 |
|---|---|
| `arc-controller` | `gha-runner-scale-set-controller` 0.14.2 래퍼. Deployment·ServiceAccount 이름을 `arc-gha-rs-controller` 로 고정 |
| `arc-runners` | `gha-runner-scale-set` 0.14.2 를 Linux 4벌(`low`·`medium`·`large`·`xlarge`)과 Windows 공용 풀 대리 파드 5벌(`winlow`·`winmedium`·`winlarge`·`winxlarge`·`win2xlarge`)과 예비 5벌(`winextra1`~`winextra5`, 기본 꺼짐)로 설치 |
| `arc-status` | 워크플로의 역할(linux 등)을 지금 쓸 수 있는 러너 라벨로 바꿔 답하는 서비스 |

권장 배치(폴더 이름 = 네임스페이스 = 릴리스 이름): 컨트롤러는 `arc-systems`, 러너는 `arc-runners-<조직>`, 상태 서비스는 `arc-status`.

helm 으로 따로 설치한 ARC 를 이 차트로 옮길 때: 컨트롤러 Deployment selector 에 릴리스 이름(`app.kubernetes.io/instance`)이 들어가 불변이라,
릴리스 이름이 다르면 제자리 교체가 되지 않습니다. 기존 릴리스를 러너 → 컨트롤러 순으로 uninstall 한 뒤 새로 설치하거나, 릴리스 이름을 기존과 같게 줍니다.
`priorityClassName` 은 기본값이 비어 있습니다. 우선순위 등급은 사용하는 쪽이 만들고 values 에서 줍니다.

## arc-controller

주요 values(`gha-runner-scale-set-controller` 아래): `fullnameOverride`(기본 `arc-gha-rs-controller`) 외 서브차트 값 전부.
`arc-runners` 와 `arc-status` 가 이 이름을 기본값으로 가정합니다.

```yaml
# Chart.yaml
dependencies:
  - {name: arc-controller, version: 0.1.0, repository: oci://ghcr.io/e4-k8s/charts}
# values.yaml (서브차트 이름 아래)
arc-controller:
  gha-runner-scale-set-controller: {}
```

## arc-runners

별칭마다 서브차트 값이 따로입니다. 기본값에 들어 있는 것: 크기(low 2CPU/4Gi, medium 4/8Gi,
large CPU 요청 6·상한 8·메모리 9Gi, xlarge CPU 요청 10·상한 14·메모리 12Gi), `runnerScaleSetName`(`arc-linux-<별칭>`), 컨트롤러 ServiceAccount(`arc-gha-rs-controller`/`arc-systems`),
dind 사이드카가 든 파드 템플릿, `priorityClassName: optional`.

사용하는 쪽에서 넣을 값:

- `<별칭>.githubConfigUrl`(필수), `<별칭>.githubConfigSecret`(기본 `arc-github-token`, 토큰 Secret 은 저장소 밖에서 만듭니다).
- 안 쓰는 크기는 `<별칭>.enabled: false`.
- `priorityClassName`·`nodeSelector` 는 `<별칭>.template.spec.*`.

공통 값 전달: Helm 서브차트는 부모 템플릿에서 값을 받지 못하므로 4벌에 같은 값을 넣어야 합니다. 사용하는 쪽 values 파일의
YAML 앵커로 중복을 없앱니다. 레지스트리 미러(`--registry-mirror`·`--insecure-registry`)도 dind 의 `args` 에 들어가므로
`initContainers` 를 앵커로 한 번 적고 별칭 4곳에서 재사용합니다. 리스트는 병합이 아니라 통째로 교체됩니다.
전체 dind 정의는 `charts/arc-runners/values.yaml` 의 `low.template.spec.initContainers` 를 복사해 `args` 만 고칩니다.

```yaml
arc-runners:
  common: &common
    githubConfigUrl: https://github.com/<조직>
    githubConfigSecret: arc-github-token
  dindInit: &dindInit            # values.yaml 의 initContainers 를 복사하고 dockerd 에 미러 인자를 더한다
    - {name: init-dind-externals, ...}
    - name: dind
      args:
        - |
          ...
          exec dockerd-entrypoint.sh dockerd ... \
            --registry-mirror=http://<미러>:5000 --insecure-registry=<미러>:5000 \
            --mtu="$mtu" --default-network-opt=bridge=com.docker.network.driver.mtu="$mtu" "$@"
  low:    {<<: *common, template: {spec: {initContainers: *dindInit}}}
  medium: {<<: *common, template: {spec: {initContainers: *dindInit}}}
  large:
    <<: *common
    template:
      spec:
        initContainers: *dindInit
        priorityClassName: ci-high
        nodeSelector: {example.com/node-group: big}
  xlarge: {enabled: false}
```

앵커 이름(`common`·`dindInit`)처럼 별칭이 아닌 최상위 키는 서브차트가 무시합니다.
주의: `template.spec` 를 별칭에서 다시 적으면 기본값의 `resources` 등 나머지 키가 유지됩니다(맵은 병합). 리스트만 통째 교체됩니다.

### Windows 공용 풀 대리 파드(`winlow`·`winmedium`·`winlarge`·`winxlarge`·`win2xlarge`, 기본 꺼짐)

기본값은 `enabled: false` 라 켜지 않은 사용자의 렌더링은 그대로입니다. 켜면 scale set `vm-windows-low`·`vm-windows-medium`·`vm-windows-large`·`vm-windows-xlarge`·`vm-windows-2xlarge` 가 생기고, ARC 가 Windows job 마다 만드는 파드가 job 을 직접 돌리지 않고
**대리**로 VM 풀 창구에 VM 을 요청합니다(JIT 는 파드 환경 변수 `ACTIONS_RUNNER_INPUT_JITCONFIG` 로 받아 창구로만 보내고 로그·명령줄에 남기지 않음). 스크립트는 `files/win-proxy.py`(표준 라이브러리 파이썬,
dind 없음, 파드는 CPU 50m·메모리 64Mi 요청=상한). SIGTERM 에는 종료 코드 0 으로 끝나고(ARC 가 정상 종료로 봄), 같은 러너 이름(파드 이름)의 재요청은 쓰던 VM 에 이어 붙습니다.
배정의 끝은 VM 안 러너가 정하므로 파드가 없어져도 job 이 도는 VM 은 꺼지지 않습니다. 환경 값은 저장소에 없고 사용하는 쪽에서 줍니다.

- `winProxy.brokerUrl`(필수), `winProxy.pollSeconds`(기본 10), `winProxy.maxLifeHours`(기본 6.5, 창구의 작업 상한보다 길게), `winlow.enabled`·`winmedium.enabled`·`winlarge.enabled`·`winxlarge.enabled`·`win2xlarge.enabled`, 각 별칭의 `githubConfigUrl`(필수).
- 같은 네임스페이스에 Secret `win-broker`(키 `token`: 창구 전용 토큰, `broker.crt`: 창구 인증서 PEM — SHA-256 으로 고정)를 저장소 밖에서 만듭니다.
- 선점되지 않는(`preemptionPolicy: Never`) 우선순위 등급을 사용하는 쪽이 만들어 `win*.template.spec.priorityClassName` 으로 줍니다. descheduler 제외 주석은 기본값에 들어 있습니다.
- 값 이름에 하이픈을 피하려 별칭은 `winlow`·`winmedium`·`winlarge`·`winxlarge`·`win2xlarge`, scale set 이름(`runnerScaleSetName`)은 `vm-windows-low`·`vm-windows-medium`·`vm-windows-large`·`vm-windows-xlarge`·`vm-windows-2xlarge` 입니다. ConfigMap `win-proxy-script`·`win-proxy-config` 이름은 고정입니다.
- 새 등급은 차트 새 판 없이 예비 별칭 `winextra1`~`winextra5`(기본 꺼짐)로 더합니다(Helm 별칭은 정적이라 미리 5개를 둡니다). 사용하는 쪽 values 에 `winextraN: {enabled: true, githubConfigUrl: ..., runnerScaleSetName: vm-windows-<등급>}` 만 주면 됩니다. 대리 파드는 `WIN_SIZE` 가 없으면 파드 라벨 `actions.github.com/scale-set-name`(downward API 로 `WIN_SCALE_SET_NAME` 에 주입)의 `vm-windows-` 뒤를 등급으로 씁니다. 기존 5개 별칭은 이름·`WIN_SIZE` 를 그대로 둡니다(바꾸면 scale set 이 다시 만들어집니다).

## arc-status

`GET /runners` 가 `{"linux": "arc-linux-low", ...}` 처럼 역할 → `runs-on` 라벨을 답합니다. 역할마다 후보 scale set 을 앞에서부터
보고 listener 파드와 컨트롤러가 Ready 인 첫 이름, 없으면 `fallback` 입니다. 리소스 이름은 모두 `arc-status`, selector 라벨은 `app: arc-status` 로 고정입니다.
`server.py` 가 바뀌면 `checksum/server` 주석으로 롤링되고, 역할표 ConfigMap(`arc-status-roles`)은 이름이 고정이라 파드 재시작 없이 갱신됩니다.

| values | 기본 | 설명 |
|---|---|---|
| `roles` | `{roles: {}}` | roles.json 내용 전체(환경 값) |
| `arcNamespace` / `controller` | `arc-systems` / `arc-gha-rs-controller` | Role 이 생길 네임스페이스, 컨트롤러 Deployment |
| `replicaCount`, `image`, `resources`, `nodeSelector`, `tolerations` | | 일반 값 |
| `ingressRoute.enabled` / `.host` / `.entryPoints` | `false` / 비움 / `[websecure]` | Traefik IngressRoute |

## k8s-gitops 쪽 사용 예

폴더마다 `Chart.yaml`(의존성)과 `values.yaml`(서브차트 이름 아래)을 둡니다.

```yaml
# services/arc-systems/Chart.yaml            → values.yaml 은 arc-controller: {} 정도
# services/arc-runners-<조직>/Chart.yaml     → values.yaml: 위 arc-runners 예시
# services/arc-status/values.yaml
arc-status:
  roles:
    default_namespace: arc-runners-<조직>
    roles:
      linux:
        candidates: [{name: arc-linux-low, namespace: arc-runners-<조직>}]
        fallback: ubuntu-latest
  ingressRoute: {enabled: true, host: arc-status.example.com}
```

후보는 scale set(`{name, namespace}`)과 외부 상태 URL(`{status_url, label}`) 두 종류다. 상태 URL 후보는
`GET <status_url>` 응답 `{usable, state, age_s, warn}` 에서 `usable` 이 불리언 `true` 이고 `age_s` 가 0 이상 60 이하일 때만
`label` 을 답한다(응답 4KB 상한, timeout 3초, 30초 캐시, 조회 실패·형식 오류는 fallback, `warn` 은 파드 로그에만 남김).
예: `candidates: [{status_url: "http://<노드>:<포트>/status", label: win-vm}]`
usable 판정 뒤 응답에 드러나기까지 지연은 최대 약 100초입니다(age 60 + status 캐시 30 + body 캐시 10).

## 개발

[AGENTS.md](AGENTS.md) 참고. arc-status 테스트: `uv run --with pytest pytest -q charts/arc-status/files/test_server.py`, 대리 파드 테스트: `uv run --with pytest pytest -q charts/arc-runners/files/test_win_proxy.py`.
라이선스: [MIT](LICENSE).
