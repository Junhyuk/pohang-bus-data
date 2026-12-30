# 포항 버스 정적 데이터

[국토교통부 (TAGO) 버스노선정보 · 공공데이터포털](https://www.data.go.kr/data/15098529/openapi.do)의 포항시 자료를 정렬하고 시간과 좌표를 정규화한 비공식 SQLite 데이터입니다. 원자료 제공 기관은 국토교통부입니다. 재사용 시 원자료의 출처와 가공 사실을 밝혀 주세요.

포항시 코드 `37010`의 노선, 기점과 종점, 첫차와 막차, 평일 배차간격, 노선별 경유 정류소를 담습니다. 실시간 버스 위치나 도착 예측은 수집하지 않습니다. 운행 정보는 수집 시점의 안내 값이므로 실제 운행과 다를 수 있습니다.

## 다운로드와 검증

1. [latest.json](https://raw.githubusercontent.com/Junhyuk/pohang-bus-data/main/latest.json)의 `schema_version`이 1인지 확인하고 `cities.pohang`을 읽습니다. 최초 배포 전에는 `cities`가 비어 있습니다.
2. `namespace`가 `tago`, `city_code`가 문자열 `37010`인지 확인합니다. `tag`는 UTC 시각을 나타내는 `vYYYYMMDD-HHMMSS` 형식입니다. 아래 주소의 `{tag}`를 해당 값으로 바꿉니다.

   ```text
   https://github.com/Junhyuk/pohang-bus-data/releases/download/{tag}/pohang.sqlite
   ```

3. 파일 크기 `size_bytes`와 파일 전체의 SHA-256 `sha256`을 대조합니다. SQLite `PRAGMA user_version`은 1이어야 하고 `PRAGMA quick_check`가 성공해야 합니다. `metadata`의 도시, 코드, 네임스페이스, `content_sha256`과 `route_count`, `occurrence_count`도 확인합니다. 검증 실패 시 기존 파일을 유지합니다.

`changed_at`은 데이터 내용이 바뀐 수집 시각이고 `verified_at`은 마지막 정상 수집 시각입니다. 두 값은 Unix 초 단위입니다. 원자료의 실제 시행일과는 다를 수 있습니다. 동일한 내용을 다시 수집하면 이전 릴리스 파일과 태그를 유지하고 `verified_at`만 갱신합니다.

## SQLite 형식

| 테이블 | 열 순서 |
| --- | --- |
| `metadata` | `city, namespace, content_sha256, city_code` |
| `route` | `route_index, route_id, number, name, start_name, end_name, first_time, last_time, interval_minutes, route_type, stop_count` |
| `occurrence` | `route_id, position, variant_id, sequence, stop_id, name, latitude, longitude` |

- 노선 번호가 같아도 `route_id`가 다르면 별도 노선입니다. `route_index`와 노선 내 `position`은 0부터 시작합니다. `sequence`는 TAGO의 `nodeord`, `variant_id`는 `route_id`입니다. 같은 정류소를 반복 경유하면 각 경유 기록을 모두 보존합니다.
- 첫차와 막차는 `HH:mm`입니다. 첫차와 동일한 막차 표기, 0분 배차간격, 제공되지 않은 값은 `NULL`입니다. 좌표는 위도와 경도 순서를 교정하고 포항 권역 밖의 값은 두 열 모두 `NULL`로 둡니다.
- `content_sha256`은 정렬·검증한 논리 레코드의 SHA-256입니다. 정규화 방식과 해시 입력은 [catalog.py](catalog.py)의 `records`에서 확인할 수 있습니다.

## 노선별 변경 기록

예약 수집과 수동 `publish`가 성공하면 [route-changes.json](route-changes.json)에 직전 검증본과 비교한 결과를 씁니다. [이전 기록](https://github.com/Junhyuk/pohang-bus-data/commits/main/route-changes.json)은 파일의 커밋 이력에서 확인할 수 있습니다. 매번 `latest.json`과 같은 커밋으로 발행합니다. 앱에서 SQLite를 갱신할 때 비교 파일을 내려받을 필요는 없습니다.

- `previous_tag`, `previous_verified_at`은 비교 기준이고 `tag`, `verified_at`은 이번 검증 결과입니다. 별도 요청으로 받은 두 JSON의 시점이 같은지 확인할 때는 태그와 검증 시각을 함께 대조합니다.
- `summary`는 상태별 노선 수입니다. `routes`는 양쪽의 모든 `route_id`별로 번호, 이전·현재 경유 수(`previous_stop_count`, `stop_count`), 상태(`status`)를 담습니다. 최초 배포는 `initial`, 이후는 `added`, `removed`, `changed`, `unchanged`입니다. 삭제는 TAGO 목록에서 사라졌다는 뜻이며 폐선 여부는 별도로 확인해야 합니다.
- 변경·추가·삭제된 노선은 `fields`에 번호, 이름, 기종점, 운행 시간·간격, 유형 중 달라진 값의 `before`와 `after`를 기록합니다. `stop_changes`에는 달라진 경유별 상태와 전후 위치, 순번, 정류소명, 좌표를 담습니다. 추가 경유는 `before`, 삭제 경유는 `after`가 `null`입니다.
- 같은 정류소의 경유 횟수가 달라지면 양쪽의 `stop_id` 순서에서 최장 공통 부분 수열을 찾아 유지된 방문을 우선 식별합니다. 남은 방문은 같은 정류소끼리 경유 순서대로 짝짓습니다. 구분할 수 없는 연속 방문은 앞선 방문을 우선합니다.
- `before.visit`과 `after.visit`은 각 시점의 정류소별 방문 차례로 1부터 시작합니다. 기존 `visit`은 변경 후 차례이며 삭제된 경우에는 이전 차례입니다. 공통 경유의 상대 순서가 바뀌면 `stop_order_changed`가 참이고 해당 경유의 `fields`에 `order`가 표시됩니다. TAGO 순번만 바뀌면 `sequence`로 표시합니다. 경유 추가·삭제로 위치나 방문 차례만 밀리면 순서 변경으로 세지 않습니다.
- 모든 노선이 동일해도 전체 노선의 판정을 기록하고 `latest.json`에서는 `verified_at`만 갱신합니다. 수집이나 검증이 실패하면 두 파일 모두 직전 성공 시점에 머뭅니다.

## 운영

[Actions](https://github.com/Junhyuk/pohang-bus-data/actions/workflows/catalog.yml)에서 매주 화요일 15시 7분 KST에 한 번 수집과 검증을 예약합니다. 실제 실행 시각은 GitHub Actions 대기열에 따라 달라질 수 있습니다. 저장소의 Actions secret `TAGO_SERVICE_KEY`에 공공데이터포털의 디코딩 인증키를 설정합니다. 키가 없으면 예약 및 수동 실데이터 수집 작업은 `MissingKey`로 실패합니다.

| 수동 실행 모드 | 동작 |
| --- | --- |
| `offline` | 기본값. 키와 네트워크 없이 단위 테스트 실행 |
| `smoke` | 전체 실데이터 수집 및 SQLite 재검증 후 폐기 |
| `publish` | 검증한 기존 배포본과 비교 후 변경된 경우에만 새 릴리스 생성 |

수집기는 `getRouteNoList`와 `getRouteAcctoThrghSttnList`를 페이지 끝까지 읽고 `getRouteInfoIem`에서 운행 정보를 보완합니다. 노선별 경유 목록이 한 페이지 안에 들어가면 전체 호출 수는 노선 목록 페이지 수와 노선 수의 두 배를 더한 값입니다. 추가 페이지와 재시도는 별도로 계산합니다.

- 모든 작업은 `ubuntu-24.04`에서 실행합니다. 첫 노선 목록 요청이 5번 모두 통신 오류로 끝나면 `smoke`와 발행 작업은 새 Ubuntu 실행기에서 한 번만 다시 수집합니다. 첫 실행기는 이때 발행을 건너뜁니다. 예비 실행기도 실패하면 작업은 실패로 끝나며 기존 배포본을 유지합니다. HTTP 오류·인증 거부·자료 검증 실패나 첫 페이지를 받은 이후의 오류로는 실행기를 바꾸지 않습니다.
- 통신 실패는 DNS 조회(`DNS`), 연결·요청 전송(`TimeoutRequest`), 응답 헤더 대기(`TimeoutHeaders`), 본문 수신(`TimeoutBody`), 기타 통신 오류(`Network`)로 구분합니다.
- HTTPS 요청을 순차 실행하며 최소 0.5초 간격을 둡니다. 일시적인 연결 오류(`Network`)와 HTTP 408·500·502·503·504(`HTTPUnavailable`)는 2초, 8초, 25초, 60초 후 최대 4회 재시도합니다. TLS 오류와 인증 거부는 즉시 중단합니다. HTTP 429에는 `Retry-After`를 반영하고 60초를 넘으면 중단합니다. TAGO 99는 최대 4회 재시도합니다. 한 실행의 총 재시도 한도는 32회입니다.
- 페이지 누락, 노선별 상세 응답이 정확히 1건이 아닌 경우, 식별자 오류, 중복 순번, 비정상적인 감소가 있으면 갱신을 중단합니다. 기존 노선 중 80% 미만만 남거나 전체 경유 건수가 80% 미만, 공통 노선의 경유 건수가 기존의 50% 미만이면 원자료를 확인합니다.
- 릴리스 태그와 파일은 덮어쓰지 않습니다. [GitHub의 릴리스 변경 방지 설정](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)을 켜면 GitHub에서도 게시된 태그와 파일을 보호합니다. 새 릴리스를 다시 다운로드해 검증한 뒤에만 `latest.json`을 갱신합니다. 중간 실패 시 기존 포인터를 유지합니다. 이미 올린 동일 태그는 파일을 재검증한 경우에만 사용할 수 있습니다.
- 발행 작업에는 `contents: write` 권한과 `main`에 대한 GitHub Actions의 커밋 권한이 필요합니다. 인증키는 수집 단계에만 전달합니다. 원본 응답, 인증키, 요청 URL은 저장소와 로그에 남기지 않습니다.

## 로컬 실행

Python 3.10 이상과 표준 라이브러리를 사용합니다. 다음 명령은 저장소 루트에서 실행합니다.

```sh
python3 -B -m unittest -v
```

`TAGO_SERVICE_KEY`를 환경변수로 제공한 상태에서 아래 명령을 실행하면 새 디렉터리에 검증된 두 파일을 만듭니다. 기존 경로를 덮어쓰지 않으며 로컬에서는 발행을 지원하지 않습니다.

```sh
python3 -B delivery.py collect "build/$(date -u +%Y%m%d-%H%M%S)"
```
