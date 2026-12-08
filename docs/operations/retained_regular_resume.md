# 미국 정규 A부터 보충 재개 — 구현 및 Mac 작업지시서

## 결정 및 적용 범위

12월 8일 미국 정규 실패 실행의 Source와 MARKET 1회·CORE 5회 수락 응답을 다시 사용하고, **A 첫 배치부터 새 실행**으로 이어간다. A 원본까지 포함한 기존 7회 요청·응답·전송·worker 종료 증거를 모두 확인하되, A 원문은 실패 원인 검토 자료로 보존한다. 새 실행의 수락 응답으로 재분류하지 않는다.

새 Source Owner는 기존 Source 세대·기준일·완료장·원천 패킷·자료 적격성을 보존한다. 실행 세대와 현재 승인만 새로 발급한다. MARKET·CORE의 실제 모델 payload가 원본과 같아야 재사용한다. A의 `source_use_projection.execution_generation_id`는 새 실행 ID를 포함하므로 기존 A payload와 달라진다. 이 차이를 허용하는 예외나 원본 해시 교체는 구현하지 않았다.

예정 신규 모델 슬롯은 **A 5 + B 5 + B2 14 = 24회**다. 각 슬롯의 확정 타임아웃 재시도 최대 2회를 포함한 최대 신규 물리 호출은 **72회**이며, 실제 실행은 남은 시간과 기존 계획·300초·15초 간격·worker 여유 규칙에 제한된다. CORE 복구 예약 슬롯은 기존 계획에 존재하지만 재사용 CORE는 재호출할 수 없다. 실행 창의 `deadline - not_before`는 최대 4시간 30분(16,200초)이며, 실제 실행 시각은 `not_before <= now < deadline`이어야 한다. 실행 전과 공유 lease 획득 후 각각 `deadline - now >= 24 × 345 + 1,200 = 9,480초`(2시간 38분)를 검사한다. 최대 재시도 수가 그 시간 안에 모두 보장된다는 뜻은 아니다.

## 코드 연결

- `app/services/retained_regular_resume.py`: 원본 검증, Source 재입장 증명, 보존 응답 수락, 실행 계획/시간/현재 정책 검증, 단발 실행.
- `scripts/retained_regular_resume.py`: 무호출 `prepare`와 명시적 `execute` CLI.
- `scoped_monitoring_research.py`: 현재 승인과 원래 원천 검증을 결합한 새 Owner 생성.
- `production_model_profile.py`, `model_invocation_journal.py`, `selected_run_lifecycle.py`: `RETAINED_ACCEPT` / `MODEL_RETAINED` 별도 기록, 물리 호출 0회 집계, 보존 슬롯 재전송 금지.
- production runtime의 `bind_stage` 직후 재사용 hook과 cold render readback은 부모 통합 변경을 함께 배포해야 한다. 이 파일들만 단독 적용하면 안 된다.

기존 `configured_regular_backfill.py`는 새로운 전체 Source 수집용 판별식이다. 이 재개에 사용하지 않는다. `semantic_stop_recovery.py`는 Lane STOP 조사 경로이며, 이번 보충을 위해 Lane을 복구·초기화하지 않는다.

## 원본 검증 조건

Mac **마스킹 전 원본** 두 경로가 필요하다.

1. `intent.json`, `terminal.json`, `campaign.jsonl`, `source-seal.json`, `source/`, `results/`를 포함하는 원래 미국 정규 실행 root.
2. 7개 `local-us-...-<uuid>` 모델 시도 디렉터리와 `invocation-ledger/local-us-2026-12-07-consumer/events.jsonl`을 포함하는 원래 private-model-runtime root.

독립검토 ZIP은 검토용으로는 충분하지만 경로·민감값 마스킹 때문에 consumed Source SHA와 원래 campaign 체인 핀을 재현하지 못한다. 해당 ZIP을 실행 원본처럼 재서명하거나 원본 대신 배치하면 안 된다. 코드의 엄격 검사는 업로드된 검토본에서 `retained_resume_unmasked_consumed_source_hash_required`로 정상 차단됐다.

원본 실행은 `FAILED_NO_SEND`, 최초 A `SemanticReject`, 신규 모델 7회·수락 6회·타임아웃/재시도 0회여야 한다. 원본 A의 semantic PASS와 leakage FAIL을 별도로 확인한다. 원본 7개 transport에는 300초, CLI 재시도 0회, 정상 응답, 부모·worker group 회수 완료가 있어야 한다. 모든 금융 PHYSICAL_INTENT는 PHYSICAL_RESULT로 닫혀 있어야 한다. Source seal 전체와 원본 금융 자료를 다시 검증한다.

## Mac에서 수행할 순서

### 1. 누적 코드 적용과 동시 실행 상태 확인

현재 운영판을 기준으로 전체 누적 패치를 검토·적용하고 clean commit을 만든다. CLI는 그 checkout의 루트에서 실행하고, 사용하는 운영 Python도 기존 검증된 경로를 사용한다. 정기/장전 설정이 그 commit을 가리키게 하는 운영 전환은 기존 작업 절차로 처리한다. 기존 설정의 일정, model binding, `NO_SEND`, 공유 lease, 공급자 제한을 변경하지 않는다. 이 보충을 위한 기존 실패 실행의 terminal/intent/grant를 수정하거나 삭제하지 않는다.

실제 공유 lease, 실행 중인 정기·장전, 연구 Consumer 요청, Stock flock, 미확정 전송 상태를 읽기 전용으로 확인한다. 보호 일정 안으로 새 4시간 30분 실행을 강제로 밀어 넣지 않는다. 실제 여유 구간이 부족하면 실행하지 않고 다음 안전한 구간의 새로운 private config를 만든다. 기존 승인 범위 내 보충 단발 실행이며 같은 승인 재요청은 필요 없다. 보충의 실행 시각과 새 ID를 담은 private config를 명시적으로 작성한 뒤 실행해야 한다. `prepare`는 권한을 발급하지 않으며, `execute`가 현재 운영 설정·코드 핀·공유 lease·보호 정책을 검증한 후 새로운 `OperatorApproval`을 발급한다. 이 승인은 해당 config SHA·새 master ID·원래 14종목·새 만료시각에 묶인다. 이전 grant의 만료를 연장하거나 재활성화하지 않으며, `manual_no_send_source_seconds`와 `routine_us_no_send_source_seconds`는 모두 없는 모델 전용 승인이다.

### 2. 원본의 무호출 prepare

운영 Python과 누적 후보 checkout을 사용한다. 경로 자리표시는 실제 경로로 치환한다.

```bash
/path/to/reviewed/python scripts/retained_regular_resume.py prepare \
  --original-run /absolute/original/us-2026-12-07 \
  --original-runtime /absolute/original/private-model-runtime-root \
  --output /absolute/new-private-area/retained-manifest.json
```

manifest 출력 파일은 원본 run 및 runtime root 밖의 아직 사용하지 않은 새 경로여야 한다. 저장할 상위 디렉터리는 현재 사용자 소유의 private 디렉터리로 준비한다. `prepare`는 금융·모델·운영 DB를 열지 않는다. manifest의 `origin.models`는 MARKET 1개와 CORE 5개, `origin.original_rejected_a`는 기존 A 첫 배치, `origin.remaining_first_attempts=24`, `origin.remaining_timeout_attempt_ceiling=72`여야 한다. `source_file_count`와 모든 원본 SHA를 확인한다. 실패하면 해시를 수정해 통과시키지 말고 실제 원본 경로/파일/적격성 차이를 조사한다.

### 3. 현재 Consumer·보호 정책 증명

현재 단일 Consumer의 실제 CLI에서 다음을 확인한다.

- 실제 PID와 `/bin/ps -p PID -o command=`의 출력 바이트 SHA-256.
- `--shared-lease` 값이 정기 LocalScheduleConfiguration의 `shared_lease_path`와 같음.
- Consumer의 실제 정책 경로/SHA와 새 MCP가 읽는 정책 SHA가 같음.
- 현재 설치된 MCP checkout의 clean commit 및 `app/services/research_schedule_priority.py` SHA.
- 해당 MCP가 사용하는 운영 Python 절대 경로.

MCP 정책에 `shared_lease_path`라는 새 키를 임의로 추가하지 않는다. 실제 정책에는 이 키가 없고 Consumer CLI에 있다. 읽기 전용 확인 결과를 아래 0600 파일로 저장한다. `command_sha256`은 줄바꿈을 포함한 위 ps 출력 원본 바이트의 SHA다.

```json
{
  "contract": "tm-consumer-runtime-observation-v1",
  "pid": 12345,
  "shared_lease_path": "/actual/shared/lease",
  "policy_path": "/actual/current/mcp-policy.json",
  "policy_sha256": "ACTUAL_64_HEX",
  "command_sha256": "ACTUAL_PS_STDOUT_64_HEX"
}
```

실제 CLI를 확인한 뒤 다음과 같이 영수증을 만들 수 있다. 명령 원문을 출력하거나 영수증에 저장하지 않고 SHA만 남긴다. 값과 경로를 현장 관측으로 치환한 후 실행한다.

```python
import hashlib
import json
import os
from pathlib import Path
import subprocess

observed_pid = 12345  # 실제 단일 Consumer PID
policy_path = Path("/actual/current/mcp-policy.json")
lease_path = Path("/actual/shared/lease")
output_path = Path("/absolute/new-private-area/consumer-observation.json")
command = subprocess.check_output(["/bin/ps", "-p", str(observed_pid), "-o", "command="])
assert command.strip()
receipt = {
    "contract": "tm-consumer-runtime-observation-v1",
    "pid": observed_pid,
    "shared_lease_path": str(lease_path),
    "policy_path": str(policy_path),
    "policy_sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
    "command_sha256": hashlib.sha256(command).hexdigest(),
}
fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as stream:
    stream.write((json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n").encode())
```

이 예시는 CLI 관측을 대신하지 않는다. 기재한 lease/정책 경로가 실제 Consumer 명령과 맞는지는 Codex가 현장에서 확인해야 한다. 기존 `protected_boundary`의 Stock 보호는 Stock 실행 원장 SQLite를 `mode=ro`로 읽는다. 보충 실행 원장의 `operating_db_accesses=0`은 **TM 운영 DB 접근 0회**를 뜻한다. 기존 Stock 보호에 필요한 읽기 전용 확인까지 모든 DB 호출이 0회라고 보고하지 않는다.

이 파일은 실제 관측 영수증이다. PID·경로를 예제대로 쓰면 안 된다. runner는 PID가 계속 살아 있고 명령 SHA가 그대로인지 확인한다. 현재 MCP의 `protected_boundary`를 읽기 전용 하위 프로세스로 호출해 요청한 전체 시간 구간이 보호 구간과 겹치지 않는지도 확인한다. 정책을 복사해서 보호 항목을 제거하는 방식은 허용하지 않는다.

### 4. 새 제한 config 준비

0600·현재 사용자 소유·65,536바이트 미만의 새 JSON을 원본 밖에 만든다. 이 단계에서 기존 운영 설정 파일은 변경하지 않는다. 예제와 코드가 요구하는 키 집합은 같으며 임의 키를 추가하지 않는다. `regular_configuration`은 현재 enabled 상태의 미국 `LIVE_NO_SEND` 설정이고 `all_stage_timeout_retry=true`, `ALL_MODEL_STAGE_TWO_RETRY_V2`, `SPLIT_SINGLETON_V2`를 유지해야 한다. 이 파일의 `code_commit`은 실행 중인 누적 checkout의 clean commit과 일치해야 한다. 파일의 모든 경로는 절대 경로, SHA는 실제 바이트 SHA, commit은 실제 clean commit이어야 한다.

```json
{
  "contract": "retained-regular-a-resume-v1",
  "enabled": true,
  "regular_configuration": "/actual/current/us-regular-config.json",
  "regular_configuration_sha256": "ACTUAL_64_HEX",
  "manifest": "/absolute/new-private-area/retained-manifest.json",
  "manifest_sha256": "ACTUAL_64_HEX",
  "new_master_id": "us-20261207-a-resume-unique-master",
  "new_execution_id": "us-20261207-a-resume-unique-consumer",
  "output_root": "/absolute/new-unused-output-root",
  "not_before": "ACTUAL_AWARE_ISO_DATETIME",
  "deadline": "ACTUAL_AWARE_ISO_DATETIME",
  "schedule": {
    "source": "/actual/current/mcp-checkout",
    "commit": "ACTUAL_CLEAN_COMMIT",
    "python": "/actual/current/mcp-python",
    "policy": "/actual/current/mcp-policy.json",
    "policy_sha256": "ACTUAL_64_HEX",
    "module_sha256": "ACTUAL_64_HEX",
    "consumer_observation": "/absolute/new-private-area/consumer-observation.json",
    "consumer_observation_sha256": "ACTUAL_64_HEX"
  }
}
```

기간은 `+09:00` 또는 `+00:00` 등 시간대가 있는 ISO 시각으로 기재하며 최대 4시간 30분이다. 준비 시각과 실제 실행 시각 사이에 시간이 지나도 실행 시점에 최소 9,480초가 남아 있어야 한다. `new_master_id`와 `new_execution_id`는 서로 다르고 원래 run/source ID와도 달라야 한다. `output_root`는 기존 원본 밖의 아직 존재하지 않는 새 디렉터리여야 하며 상위 디렉터리는 미리 준비한다. 기존 마켓 기준시각을 새로운 실행 허용시각으로 재사용하지 않는다. Source 분석 기준은 기존 완료장 그대로이고 실행 허용 시간만 새로 정한다. 현재 MCP의 보호 정책에는 20:00 미국 종목 마스터의 독립 보호가 없다. 이번 보충의 전체 실행 창은 실제 20:00 작업과 겹치지 않게 정하거나 그 작업 종료와 실제 유휴를 확인한 이후로 정한다. 해당 정책 누락을 보충 runner가 해결한 것으로 보고하지 않는다. runner가 기존 정책에 없는 예약을 추측하여 보호를 생략하거나 자동 허용하는 기능은 없다.

### 5. 단발 실행

```bash
/path/to/reviewed/python scripts/retained_regular_resume.py execute \
  --configuration /absolute/new-private-area/resume.json \
  --configuration-sha256 ACTUAL_64_HEX
```

runner는 기존 TM lease를 획득한 상태에서 현재 보호 정책을 확인한다. 새 private-model-runtime과 새 Source Owner를 만들고, 먼저 원본 MARKET/CORE의 정확히 동일한 payload·schema·raw를 현재 검사기로 재수락한다. 여기서 하나라도 달라지거나 거절되면 신규 모델 호출 전에 멈춘다. 기존 응답은 새 run의 `retained-response.raw`에 복사하고 `retained-revalidation.json`과 두 원장에 재사용 사실을 남긴다. 원래 응답이나 원래 수락 상태는 수정하지 않는다.

그다음 A1부터 A/B/CODE/B2/VALIDATE/RENDER의 기존 생산 경로를 사용한다. CODE는 로컬 단계이며 모델 호출에 포함하지 않는다. 금융 요청·TM 운영 DB에는 이 새 campaign이 가진 권한 자체가 없다. 기존 Stock 보호가 수행하는 SQLite 읽기 전용 판독은 앞서 구분한 운영 보호 확인이다. 전송/시간/해시/권한 위반은 전체 중단하며, 허용된 종목별 출력 거절만 누적 패치의 부분 결과 규칙을 따른다. 같은 output root나 journal을 삭제해 재시작하지 않는다.

### 6. 종료 후 검증 및 보존

- 원래 실패 root의 terminal/intent/campaign 및 Source seal·원본7개 요청/응답의 SHA가 그대로인지 확인.
- 새 결과의 `retained_resume.retained_responses=6`, `new_financial_calls=0`, `operating_db_accesses=0` 확인.
- 새 물리 모델 호출은 재사용 6개를 포함하지 않아야 함. 정상 첫 시도만 있으면 24회.
- 14종목 모두 수락될 경우 시장1·요약1·상세14 = 16개. 종목별 거절이 있으면 원장·미발행 사유·요약에 정확히 표시된 PARTIAL이어야 함.
- production cold reader로 Source/plan/스키마/보존 raw/재검증 receipt/B2 accepted/rendered messages 해시 및 UTF-16 분할 복원을 확인.
- 금융0·모델 실제 시도수·확정 재시도수·lease 해제·원본불변·NO_SEND를 결과 ZIP에 기록.
- 기존 FAILED를 정상 완료로 소급 변경하지 않는다. 이번 산출물은 정상 정규 카탈로그나 장전 기준본에 자동 편입되지 않는다. 아래의 산출물 소비 경계를 결과 보고에 함께 적는다.

## 후속 장전 기준본·정상 카탈로그 경계

**이 보충 runner의 성공은 별도 보충 문안 생성 성공이며, 후속 장전의 기준본으로 자동 채택되는 성공은 아니다.** 현재 `preopen_backfill._candidate`가 받는 것은 전체 Source 수집부터 수행한 scheduled backfill 형식이다. 해당 경로는 `LOCAL_OPERATOR_SCHEDULED_NO_SEND`의 실제 로컬 실행 출처, `one_shot_tag`와 `one_shot_date` 및 디렉터리 이름, `max_http_basis=PENDING_FROZEN_SOURCE_PLAN`, 그 tag에서 파생한 실행 ID, 실제 등록 캡처 적격성 원본, 수집일과 일정일의 관계 등을 함께 검증한다.

이번 runner는 `retained-regular-a-resume-v1` 출처와 `origin_sha256`을 가진 별도 실행이다. Source는 이전 회차 원본을 다시 검증해 사용하고 등록 DB를 새로 캡처하지 않는다. 따라서 이 결과를 기존 `one-shot` 폴더에 복사하거나 이름만 바꿔도 현재 `_candidate`의 출처·수집·등록 계약을 충족하지 못한다. 정상 연구 카탈로그를 쓰는 코드도 이 runner에 없다.

다음 행위로 자동 채택을 만들면 안 된다.

- 원본 또는 보충 intent에 기존 scheduled 실행의 `basis`, `consent_basis`, `one_shot_tag`, `max_http_basis`를 사실과 다르게 붙이기.
- 예전 등록 캡처나 Source 허용 권한을 신규 실행에서 새로 발급·수집한 것처럼 복사하기.
- 기존 실패 terminal을 PASS로 덮거나 기존 `child_binding`, 소비된 Source SHA, 모델 수락 원장을 재서명하기.

보충 결과를 후속 장전 기준본으로 사용하려면 **retained-resume 출처 자체를 검증하는 별도 소비 계약 및 선택 경로 개발·검증**이 필요하다. 원래 실패 기록과 새 보충 lineage를 연결하고, 동일 완료장·14종목·시장/요약/상세 문안·Source 및 모델 원문·새 Owner·수락 원장·cold readback을 검증해야 한다. 이번 전달에는 그 자동 등록 기능을 포함하지 않는다. 이 연결이 추가되기 전에는 장전이 기존 선택 정책에 따라 고른 기준본을 사용하며, 이번 보충 성공이 장전 자료 갱신으로 이어졌다고 보고하지 않는다.

## 여기서 수행한 검증과 남은 한계

- 재개 집중 시험 14건 PASS: 새 Source Owner와 새 승인, 원본 Source/기준시각 보존, MARKET·CORE 요청 동일성, A 요청의 새 execution ID 구분, 금융/DB 진입 거절, 원본 변조 거절, 보존 raw 복사, 6 재사용+24 신규 계수 및 원장 재열기.
- 최종 partition 검증: 실제 regular-action-summary-v2 owner와 `verify_render_partition`에 16개 합성 문안 통과. inherited를 신규 호출로 위장하거나 실행 ID를 바꾸면 거절.
- 기존 300초/최대2회 재시도 및 단계 말미 재시도 회귀 시험 35건 PASS. 합계 49/49이며 JUnit은 `audit/dec08_review/retained_resume_tests.xml`에 저장했다.
- 실제 독립검토본의 7개 auth/transport/worker 회수 필드는 모두 대조했다. 마스킹 전 Mac Source 재입장과 실제 모델 후속 실행은 여기서 수행하지 않았다.
- 합성 검증은 투자 내용의 정확성이나 실제 14종목 최종 문안 수락을 입증하지 않는다. 이 부분은 Mac 단발 실행과 종료 후 원문 검증으로 확인한다.
