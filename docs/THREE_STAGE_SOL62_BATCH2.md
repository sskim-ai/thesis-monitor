# 3단계 격리 분석: Sol 6.2 / high와 2종목 배치

이 변경은 보존 Source를 읽는 **명시적 격리 비교 경로**에 새 모델 실행 정책을 추가한다. 정기·장전·연구의 운영 기본값, 운영 핀, MCP 설정 또는 예약을 자동 전환하지 않는다. CLI 설정과 계정 모델 목록의 적합성은 실제 생성·TM 스키마 수락·문안 품질의 증거와 구분한다.

## 1. 분석 구조

`INTEGRATED_ANALYSIS_V1`의 모델 단계는 다음 세 개다. `VALIDATE`와 `RENDER`는 뒤따르는 기존 로컬 처리 단계다.

| 단계 | 입력과 책임 | 새 정책의 호출 단위 |
|---|---|---|
| `MARKET` | 해당 시장의 고정된 관측과 시장 맥락 | 시장당 1개 최초 슬롯 |
| `BUSINESS_CORE` | 가격·기술·개인 보유 판단과 분리된 사업 근거, CORE 판단, A 분류, 적격 가치평가 방법의 가정 | 최대 2종목 |
| 기존 수치 계산 | BUSINESS_CORE의 가정을 기존 계산 소유자가 검증하고 조건부 가치 시나리오를 산출 | 모델 호출 없음 |
| `INVESTMENT_DECISION` | 원 사업 근거, 수락된 분류, 계산된 가치·가격 구조, 선택 가능한 기술 시나리오를 함께 보고 회사·보유자·신규 진입 판단 작성 | 종목당 1개 최초 슬롯 |
| `VALIDATE` → `RENDER` | 원래 의미 검증, 제한·미발행 종목 구분, 최종 NO_SEND 문안 | 모델 호출 없음 |

CORE/A 및 B/B2 형태의 저장 뷰는 같은 통합 응답에서 파생한다. 별도의 A 또는 B2 모델 호출로 계산하지 않으며, 파생된 렌더 영수증은 새 전송 권한이 아니다. 실제 종목별 실패는 기존 분할 수락 경로로 구분하고, Source·원장 무결성 오류와 섞지 않는다.

일반 종목 8개를 모두 포함하면 최초 슬롯은 `MARKET 1 + BUSINESS_CORE 4 + INVESTMENT_DECISION 8 = 13`개다. 14개 중 한 종목이 제한 분석 대상이면 최초 슬롯은 `1 + 7 + 13 = 21`개다. 제한 종목은 BUSINESS_CORE 범위에 남지만 정상 투자 판단 슬롯을 인위적으로 만들지 않는다. 이 숫자는 최초 계획이며 실제 호출 수·재시도 상한·성공 건수와 다르다.

## 2. 한 곳에서 선언하고 실행별로 고정하는 정책

모델 신원은 `app/services/vnext_execution_profile.py`, 실행 정책은 `app/services/analysis_execution_policy.py`에 버전별로 선언한다.

| 항목 | 신규 선언 |
|---|---|
| 실행 프로필 | `SOL_62_HIGH_EXECUTION_V1` (`SOL_62_HIGH_V1`) |
| 실행 정책 | `SOL62_HIGH_BATCH2_V1` |
| 모델 / effort | `gpt-6.2-sol` / `high` |
| BUSINESS_CORE 배치 상한 | 2종목 |
| INVESTMENT_DECISION 배치 | 1종목 |
| 물리 호출 timeout | 300초 |
| 확정 timeout 외부 재시도 상한 | 2회 |
| 회수 후 다음 호출까지 최소 간격 | 15초 |
| worker 정리 여유 | 30초 |
| CLI 내부 retry | 0회 |

`runtime_policy_for_profile()`은 지원되는 정확한 프로필을 해당 불변 정책에 연결한다. 미등록 프로필을 6.1로 대체하거나 계정의 기본 모델을 자동 추종하지 않는다. 신규 ModelPlan은 `dynamic-cohort-model-execution-plan-v3`에 전체 `runtime_policy`를 직렬화한다. 재조회 시 정책 값·배치·슬롯·의존성·프로필이 원래 계획과 같아야 한다.

과거 `SOL_61_HIGH_EXECUTION_V1`과 `SOL_61_HIGH_EXECUTION_V2`의 모델·timeout·배치 및 직렬화는 그대로 유지한다. 새 기본 선언을 바꾸어 과거 3종목 계획을 2종목으로 재구성하지 않는다. 후속 변경은 새 프로필/정책 버전을 추가한 뒤 그 선언과 계약 연결을 검증하는 방식으로 진행한다.

일반 슬롯의 확정 timeout 재시도 최대 2회는 최초 시도를 포함해 최대 3회라는 뜻이다. 다종목 BUSINESS_CORE는 기존 `SPLIT_SINGLETON_V2`를 유지한다. 부모 배치의 최초 호출이 확정 timeout으로 끝나면 종목별 복구 슬롯으로 나누며, 각 복구 슬롯은 기존 한도 안에서 실행한다. 의미 거절이나 종료 미확정을 timeout으로 바꾸어 재시도하지 않는다.

공용 pacing 파일은 계속 `model-call-spacing-v2.json`과 `model-call-spacing-v2.lock`을 사용한다. 6.2 전용으로 별도 pacing 원장을 만들지 않는다. Source 수집 예산, 전체 실행 시간창, 프롬프트/스키마 바이트 제한은 모델 변경과 함께 늘리지 않는다.

## 3. 실행 경로의 핵심 함수

아래는 변경 경계의 연결 지도다. 전체 정적 함수·호출 목록은 `scripts/analysis_path_inventory.py`의 `inventory()`와 `write_inventory()`로 생성한다. 정적 연결 지도는 실제 모델 실행의 증명이 아니다. 기존 구조 설명은 [THREE_STAGE_ANALYSIS_PATH_MAP.md](architecture/THREE_STAGE_ANALYSIS_PATH_MAP.md)를 함께 참고한다.

| 경계 | 파일과 실제 함수·클래스 |
|---|---|
| 정책 선택 | `analysis_execution_policy.py`: `runtime_policy_for_profile()`, `is_modern_sol_profile()`, `validate_runtime_policy()` |
| 모델 신원 | `vnext_execution_profile.py`: `ExecutionProfile`, `profile_from_contract()`, `require_profile()` |
| 배치·슬롯 | `canonical_monitoring_helpers.py`: `_batch_topology()`; `model_execution_plan.py`: `compile_model_plan()`, `ModelExecutionPlan.to_dict()`, `from_dict()`, `validate()`, `validate_slot_scope()` |
| 호출 예산 | `model_timeout_retry.py`: `roster_model_ceiling()`, `retry_policy_limits()`, `b2_retry_binding()`, `slot_attempt_limit()` |
| 원본 확인 | `quality_comparison_origin.py`: `inspect_origin()`, `verify_origin()`; `quality_comparison_run.py`: `inspect_to_file()` |
| 격리 구성 | `quality_comparison_run.py`: `prepare_live()`, `_execution_choice()`, `_read_live()` |
| 기존 운영 보호 | `quality_comparison_run.py`: `capture_schedule()`, `_queue_idle()`, `_window()`, `execute()` |
| 새 Source 인수와 계획 | `quality_comparison_run.py`: `_prepared_source()`, `_source_preflight()`, `_execute_prepared()` |
| 공통 실행 | `research_no_send_run.py`: `MarketResearchChild`, `build_research_no_send_adapter()`, `run_prepared_research()`; `integrated_runtime.py`: `stage()` |
| 단계 캡처·수락 | `integrated_monitoring_session.py`: `IntegratedMonitoringSession.build()`, `_capture_integrated()`, `accept()`, `_accept_business()`, `_accept_decision()` |
| BUSINESS_CORE | `integrated_business_core.py`: `build_request_parts()`, `require_business_input_isolation()`, `bind_classification()`, `materialize_subject()` |
| wire 투영 | `model_input_projection.py`: `project_context()`, `projection_prompt()`, `projection_receipt()` |
| 가치 계산 연결 | `integrated_investment_decision.py`: `prepare_business_valuation()`, `validate_business_valuation()`, `_bind_method_bundle()` |
| 통합 투자 판단 | `integrated_investment_decision.py`: `prepare_decision_context()`, `_buyer_request()`, `_integrated_prompt()`, `build()`, `accept()`, `verify_derivation()` |
| 신규 설명 지침 | `integrated_decision_guidance.py`: `prompt_guidance()`, `with_reason_descriptions()` |
| CLI 바인딩 | `codex_runtime_binding.py`: `freeze_current_binding()`, `_review()`, `validate_binding()`; `scripts/prepare_model_policy_v2.py`: `prepare()` |
| 전송·pacing | `production_model_transport.py`: `request_profile()`, `request_from_frame()`, `OfficialProductionModelTransport.request()`, `_wait_spacing()`, `_release_spacing()`, `_request_once_spaced()` |
| 실제 worker | `app/jobs/production_model_worker.py`: `main()`; `official_codex_production_executor.py`: `invoke_official_bound()` |
| timeout·원장 | `model_timeout_retry.py`: `confirmed_timeout()`, `validate_timeout()`; `production_model_profile.py`: `SolHighCallBudget.confirmed_timeout()`; `model_invocation_journal.py`: `ModelInvocationJournal` |
| 저장 검증·비교 | `integrated_readback.py`: `read_integrated_partition()`; `integrated_render_receipt.py`: `verify_render_receipt()`; `quality_comparison_report.py`: `write_comparison_report()` |

## 4. Mac에서 별도의 6.2 바인딩 준비

아래 명령은 후보 저장소 루트에서 기존 역할에 맞는 Python으로 실행한다. `/path/to/...` 및 꺾쇠로 표시한 값은 해당 Mac에서 확인한 실제 값으로 대체한다. 예시는 개인 경로나 운영값을 포함하지 않는다.

```bash
"/path/to/role-python" -m scripts.prepare_model_policy_v2 \
  --binding "/path/to/existing-private-binding.json" \
  --binding-sha256 "<EXISTING_BINDING_SHA256>" \
  --output "/path/to/new-private-sol62-binding-directory" \
  --execution-profile SOL_62_HIGH_EXECUTION_V1
```

이 도구는 기존 설치·로그인 inspection 근거와 기존 freeze 경로를 사용한다. 기존 binding/qualification 바이트를 유지한 채 새 디렉터리에 `runtime-review-sol62-high-v1.json`, `model-binding-sol62-high-v1.json`, `MODEL_POLICY_PREPARATION.json`을 만든다. `--output`은 아직 존재하지 않는 전용 디렉터리여야 한다. 결과의 `model_binding.path`와 `model_binding.sha256`을 다음 단계에 사용한다.

결과의 `installed=false`, `actual_model_calls=0`, `actual_generation_compatibility=UNOBSERVED`는 정상적인 준비 결과다. 이 명령으로 운영에 설치되거나 실제 생성이 검증되지는 않는다. 비공개 바인딩 산출물은 Git에 넣지 않는다.

## 5. 격리 비교 CLI

### 5.1 원본 inspection

이미 확인된 유효 inspection manifest가 있으면 그것을 사용한다. 새 inspection이 필요한 경우 다음 읽기 경로가 있다.

```bash
"/path/to/role-python" -m scripts.quality_comparison inspect \
  --original-run "/path/to/preserved-run" \
  --original-runtime "/path/to/preserved-model-runtime" \
  --snapshot "/path/to/consumed-snapshot.json" \
  --output "/path/to/isolated-controls/origin-manifest.json"
```

`--snapshot`은 선택 항목이다. 보유 문맥이 있는 보존 연구는 필요한 경우 기존 `--request-path`, `--stock-receipt`, `--common-transport` 인자를 함께 사용한다. 새 금융 수집으로 원본을 보충하지 않는다. 마스킹된 검토 ZIP은 원본 읽기·새 모델 전송 권한을 대신하지 않는다.

### 5.2 새 FULL 계획 준비

```bash
"/path/to/role-python" -m scripts.quality_comparison prepare-live \
  --manifest-path "/path/to/isolated-controls/origin-manifest.json" \
  --configuration-path "/path/to/isolated-controls/sol62-full.json" \
  --regular-configuration "/path/to/existing-regular-configuration.json" \
  --output-root "/path/to/isolated-results/qc-example-sol62-001" \
  --test-id qc-example-sol62-001 \
  --not-before "<NOT_BEFORE_ISO8601_WITH_OFFSET>" \
  --deadline "<DEADLINE_ISO8601_WITH_OFFSET>" \
  --mcp-source "/path/to/existing-mcp-checkout" \
  --mcp-python "/path/to/existing-mcp-python" \
  --policy "/path/to/existing-host-policy.json" \
  --consumer-pid "<OBSERVED_CONSUMER_PID>" \
  --job-root "/path/to/existing-research-job-root" \
  --base-catalog "/path/to/existing-base-catalog.json" \
  --analysis-topology INTEGRATED_ANALYSIS_V1 \
  --execution-profile SOL_62_HIGH_EXECUTION_V1 \
  --model-binding "/path/to/new-private-sol62-binding-directory/model-binding-sol62-high-v1.json" \
  --model-binding-sha256 "<NEW_BINDING_SHA256>" \
  --mode FULL
```

`--execution-profile`, `--model-binding`, `--model-binding-sha256`은 함께 지정한다. 새 override는 통합 topology에서만 받는다. 셋을 생략하면 기존 설정의 프로필을 유지하며, 생략을 6.2 전환으로 해석하지 않는다. `--subjects`를 생략하면 보존 회차의 전체 등록군을 사용한다. 특정 검토 범위를 지정할 경우에는 같은 옵션에 해당 종목 ID들을 나열한다.

기존 Consumer wrapper 관측이 필요한 환경에서는 `--consumer-wrapper-observation "/path/to/existing-wrapper-observation.json"`을 추가한다. `STAGE` 시험은 `--mode STAGE --through-stage BUSINESS_CORE` 또는 해당 topology의 다른 모델 단계를 사용한다. FULL에는 `--through-stage`를 지정하지 않는다. 중간 단계 시험은 이후 실행을 재개하는 권한을 만들지 않는다.

준비 결과는 `PREPARED_NOT_EXECUTED`이며 `configuration`과 `configuration_sha256`을 반환한다. 후보의 실제 Git commit/tree와 기존 설정 파일의 hash도 이 시점에 고정된다. 준비 후 코드를 바꾸면 같은 계획으로 실행하지 않는다.

### 5.3 무호출 preflight와 실제 실행

```bash
"/path/to/role-python" -m scripts.quality_comparison preflight \
  --configuration "/path/to/isolated-controls/sol62-full.json" \
  --configuration-sha256 "<PREPARED_CONFIGURATION_SHA256>"
```

`PREFLIGHT_PASS_NOT_EXECUTED`는 Source 인수·새 계획·기존 보호 경계가 그 시점에 확인됐다는 뜻이다. 실제 6.2 응답 또는 투자 분석 성공을 뜻하지 않는다. 실행은 새 미소모 시험 ID와 유효한 기존 시간창을 사용한다.

```bash
"/path/to/role-python" -m scripts.quality_comparison execute \
  --configuration "/path/to/isolated-controls/sol62-full.json" \
  --configuration-sha256 "<PREPARED_CONFIGURATION_SHA256>" \
  --enable-model-calls
```

기존 shared lease, 실제 예약·Stock 보호 구간, Queue/Consumer 관측, 공용 pacing을 재사용한다. 준비와 실행 사이에 경계가 달라질 수 있으므로 실행 진입에서도 관측한다. 전체 최악 재시도 시간 모두가 확보돼야 시작하는 방식으로 바꾸지 않으며, 다음 호출·회수·마무리에 필요한 실제 잔여 시간은 계속 확인한다. 소모된 ID를 재개하거나 과거 수락·전송 권한을 새 권한으로 사용하지 않는다.

### 5.4 저장 결과 readback

```bash
"/path/to/role-python" -m scripts.quality_comparison readback \
  --cycle "/path/to/new-cycle-root" \
  --comparison-plan "/path/to/isolated-results/qc-example-sol62-001/comparison-plan.json" \
  --invocation-journal "/path/to/new-invocation-journal/events.jsonl" \
  --output "/path/to/isolated-controls/readback.json"
```

실제 cycle·journal 경로는 실행 산출물에서 읽는다. `readback`은 기록된 슬롯, 물리 호출, 응답·파생본·문안의 일치를 검사하며 모델을 호출하지 않는다. 별도 비교 보고서는 `compare --baseline-root ... --candidate-root ... --output-root ... --metadata ...`로 만들 수 있다. `render`는 기존 수락 결과의 로컬 렌더만 수행하므로 새 프롬프트의 생성 품질 검증으로 계산하지 않는다.

별도 `compare`에서 실제 CLI 모델 관측을 대조하려면 `--baseline-model-runtime-root`와 `--candidate-model-runtime-root`에 각 결과의 보존 runtime 경로를 지정한다. 각 단계 영수증으로 연결된 호출만 읽는다. runtime 증거가 없으면 모델 변경을 추정하지 않고 `UNOBSERVED`로 남긴다.

전송 전 입력 오류가 난 경우에도 앞서 완료된 물리 호출의 worker 관측은 별도로 남긴다. 마지막 패널에 실행 관측이 없다는 사실만으로 이전 worker 회수 증거를 지우거나 정리 성공을 새로 만들지 않는다. 비교 보고서는 표시용 모델 문자열만으로 변경을 단정하지 않고 보존된 실제 호출 영수증과 실행별 provenance를 함께 확인한다.

## 6. 새 요청의 설명 개선과 과거 호환

`integrated_decision_guidance.py`는 새 통합 요청에만 프롬프트와 기존 reason 필드의 설명을 더한다. 응답 enum, 필수 행동, 기존 의미 검증을 변경하지 않는다.

- Native 지표명은 기존 38개 registry에서 가져온다. 숫자가 포함된 이름은 기간·승수·MID/UPPER/LOWER까지 정확하게 사용한다. `BB50` 같은 모호한 축약명을 수락하는 예외를 만들지 않는다. 숫자 없는 계열 설명은 실제 사용한 observation의 exact evidence ref와 연결한다.
- 회사 설명은 구체적인 사업 원인, 이익·현금·주당가치와의 관계 및 중요한 반대 근거를 남긴다.
- 보유자 설명은 개인 목적·기간·노출 미확인을 유지하면서 조건부 유지와 선제 축소의 보상·위험·기회비용을 비교할 수 있다. 회사의 기본 Holder predicate는 유지하며, 가격·차트만으로 그 REDUCE 상태를 만들지 않는다.
- 방법 설명은 입력 부재, 검토 후 미제안, 백엔드 제외를 구분한다. 독립 가치범위 미산출이 현재 경제적 매력을 자동 부정하지 않도록, 적격 현재 배수와 이익·현금의 우호 근거 및 반복성·재투자·조달의 반대 근거를 비교한다. 낮은 배수만으로 ATTRACTIVE를 강제하지도 않는다.

기존 B2 요청 생성기와 Native 의미 검증은 그대로다. 원응답을 이름 치환으로 고치거나 옛 거절을 새 수락으로 바꾸지 않는다. 저장된 통합 요청은 당시 prompt/schema를 보존하고, 파생 B2의 기존 freeze·readback을 사용한다. `CURRENT_MULTIPLES_ONLY_V1`은 현재 PER/PBR 및 기간이 표시된 fPER를 유지하면서 역사 PER/PBR 분포를 신규 판단의 필수조건에서 제외한다. 재무 시계열과 기술 가격 이력을 없애는 정책은 아니다.

## 7. 검증 범위와 다음 판정

변경 경계 시험은 `test_sol62_runtime_policy.py`, `test_sol62_transport_binding.py`, `test_sol62_integration.py`, `test_sol62_b2_compatibility.py`, `test_integrated_native_reason_guidance.py` 및 관련 기존 통합 readback 시험을 사용한다. 과거 6.1 계획 hash, 새 batch2 슬롯과 예산, 명시 프로필 바인딩, 실제 모델 identity에 맞는 timeout 증거, 공용 spacing 및 기존 수락 조회를 확인한다. 과거 전체 시험을 불필요하게 반복하는 절차는 추가하지 않는다.

Mac의 첫 6.2 실물 비교에서는 모델·effort가 실제 dispatch에 반영됐는지, TM wire schema를 수락하는지, 2종목 BUSINESS_CORE 및 개별 투자 판단의 크기·시간·수락 범위가 맞는지 확인한다. timeout이 발생하면 해당 6.2 프로필의 증거로 회수·재시도·pacing을 검증한다. timeout 시험을 만들기 위해 실제 분석을 일부러 실패시키지 않는다.

최종 품질 판정은 전체 종목의 설명·반대 근거·경제적 판단·조건부 보유 대안·Native 이름·문안 완결성을 원본과 대조한 뒤 내린다. 실제 생성이 아직 없으면 미검증으로 남긴다. 코드 지원·무호출 preflight·정적 시험·실제 모델 품질·운영 전환은 별도 결과이며, 이 문서나 격리 실행의 성공이 운영 핀 변경을 자동 수행하지 않는다.
