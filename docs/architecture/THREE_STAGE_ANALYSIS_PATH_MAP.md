# MARKET → BUSINESS CORE → INVESTMENT DECISION 함수 연결 지도

이 문서는 새 `INTEGRATED_ANALYSIS_V1` 경로의 책임과 기존 함수 재사용 경계를 설명한다. 함수 이름을 바꾸고 옛 호출 횟수를 감추는 방식이 아니다. 실제 모델 슬롯은 MARKET, BUSINESS_CORE, INVESTMENT_DECISION으로 구분하고, 기존 CORE/A/B/B2 자료형은 한 응답에서 코드가 도출한 검증·렌더용 뷰로 사용한다.

이번 후보의 새 topology 진입은 격리 품질 비교 실행기의 명시적 선택에만 열린다. 기존 정기·장전과 exact 연구의 실행 설정은 바꾸지 않는다. 공통 Source·판단·수치 owner를 재사용하되, 새 경로를 운영 기본값으로 전환하는 작업은 실제 비교 결과 이후의 별도 단계다.

## 전체 함수 목록의 범위

`scripts/analysis_path_inventory.py`는 저장소 `app/`, `scripts/`의 모든 Python 파일을 AST로 읽는다. 실행하지 않고 클래스 메서드·중첩 함수·lambda를 포함한 모든 함수의 qualname, 줄 위치, 파일 해시, import, 정적 호출을 기록한다. 특정 단계로 직접 분류되지 않은 오래된 코드와 공유 유틸리티도 전체 목록에 남는다.

```bash
python scripts/analysis_path_inventory.py \
  --output docs/architecture/three_stage_function_inventory
```

결과는 `ALL_FUNCTIONS.csv`, `ALL_FUNCTIONS.json.gz`, `UNRESOLVED_CALLS.json.gz`, `README.md`다. CSV는 모든 함수와 호출 수를 보여주고 압축 JSON은 모든 import와 호출 위치를 생략 없이 담는다. 압축은 파일 크기를 줄일 뿐 목록을 축약하지 않는다. 새 코드나 수정사항이 반영된 뒤 다시 생성해야 한다. `parse_errors=0`이고 모든 지정 진입점이 존재할 때만 구문 분석 누락이 없다고 말할 수 있다.

import closure는 함수 안의 조건부 import도 포함하는 보수적인 상위 집합이다. 한 회차에서 이 모든 함수가 실행된다는 뜻이 아니다. 콜백, 인스턴스 메서드, 동적 import와 subprocess는 미확정 호출로 따로 기록하며 실제 Mac 영수증과 시험으로 확인해야 한다. 이 목록만으로 모든 동적 호출을 증명했다고 말하지 않는다.

## 진입점과 공통 실행

| 경계 | 실제 함수/클래스 | 연결과 책임 |
|---|---|---|
| 운영·정규 진입 | `app.jobs.unified_market_snapshot` | 기존 Source·설정·잠금 경로. 이번 후보에서 운영 설정을 새 topology로 전환하지 않는다. |
| 연구 진입 | `app.jobs.exact_research` | 기존 요청·Source·개인 문맥을 읽으며 현재 실행 경로를 유지한다. Stock 자료는 독립 Source의 필수 선행조건이 아니다. |
| 격리 시험 | `quality_comparison_run.prepare_live`, `_read_live`, `_prepared_source`, `_source_preflight`, `_execute_prepared` | 새 시험 출력과 원장만 별도 경로에 쓴다. 종료된 실행의 전송 권한을 승계하지 않는다. |
| 단계 순서 | `analysis_topology.model_stages`, `research_stages`, `binding_topology`, `request_topology` | 새 경로와 기존 5단계 경로를 구분한다. marker가 없는 보존본은 기존 의미를 유지한다. |
| 계획·종목 범위 | `model_execution_plan.compile_model_plan`, `validate_slot_scope`, `verify_mixed_render` | 실제 새 슬롯, 선행 수락 hash, 제한 종목, 최종 문안 수를 검증한다. |
| 공통 실행 | `research_no_send_run.run_prepared_research`, `_run`; `integrated_runtime.stage`, `_session` | 기존 pacing·timeout·worker·lease 처리를 사용하고 같은 실행의 단계 상태를 이어준다. |
| 전송 | `production_runtime_bridge._invoke`; `production_model_transport`; `production_model_worker.main` | 새 stage 명칭을 가진 실제 요청을 기존 모델 전송기로 실행한다. 가짜 A/B/B2 호출은 만들지 않는다. |

## 모델 단계와 코드 계산의 연결

### 1. MARKET

`IntegratedMonitoringSession.build('MARKET')` → `ProductionMonitoringSession.build` → 기존 `market_owner.market_schema` / `prompt_for` → 공통 capture·전송·수락 경로를 사용한다. 시장 분석 계약은 기업·투자 판단 통합을 이유로 다시 정의하지 않는다. MARKET이 선행 완료된다는 사실과 각 후속 모델 입력에 시장 문맥이 얼마나 들어가는지는 별도 확인 대상이다.

### 2. BUSINESS CORE: 기존 CORE와 A

`IntegratedMonitoringSession._capture_core`가 `integrated_business_core.build_request_parts`를 호출한다.

| 순서 | 함수 | 유지하는 의미 |
|---|---|---|
| 기업 근거 입력 | `classification_input` → `build_pass_a_subject_context` → `build_r1_pass_a_context` → `pass_a_filing_context` | 원래 기업 근거의 사용 범위를 지키며 가격·차트·개인 보유 문맥을 배제한다. |
| 입력 격리 | `require_business_input_isolation`, `require_direction_isolation` | 기업 분류에 매수가격·진입 구조를 섞지 않는다. |
| 출력 스키마 | `_slots`, `classification_row_schema`, `build_request_parts` | 동일 응답 안의 실제 CORE claim 위치를 분류 근거로 참조한다. |
| 사업 가정 준비 | `integrated_investment_decision.prepare_business_valuation` | 적격 FY1/장부가 분모와 사업 근거로 가치법 가정을 제안한다. 현재 거래가격·목표가·투자 행동을 먼저 결론내리지 않는다. |
| 동일 응답 검증 | `materialize_subject` → 기존 `materialize_core` → `bind_classification` → `pre.a_input` → 기존 Pass A materializer/validator/leak scan | 실제 수락된 claim ID로 같은 응답의 슬롯을 연결한다. 별도 A 실행이나 과거 A 수락본으로 위장하지 않는다. |
| 가치 가정 검증 | `validate_business_valuation` → `valuation_method_owner.compile_review_bundle` | 가정을 검증하고 기존 계산기로 가격 시나리오를 계산한다. 여기서 새 모델을 부르지 않는다. |

기업 분류 설명은 기존 600자 상한 안에서 350–500자를 목표로 완결된 문장을 요구한다. 마지막 문장을 코드로 잘라 맞추거나 그 이유만으로 전체 실행을 재시작하지 않는다.

### 3. 모델 호출 사이의 backend 계산

기존 B는 가치평가 가정을 제안하고, 코드가 계산한 뒤 B2가 그 결과를 읽었다. 이를 한 번의 투자 판단으로 합치려면 가정 생성과 숫자 계산을 투자 판단 호출 전에 마쳐야 한다.

새 경로는 BUSINESS CORE에서 가격을 보지 않은 사업 가정을 받고, `validate_business_valuation` → 기존 `compile_method_catalog` 계산으로 넘긴다. `prepare_decision_context`는 원본 Source 변환을 먼저 검증한 뒤 별도 작업 복사본에 현재 배수 정책을 적용한다. 지지·저항·무효화·RR 후보는 기존 수치 owner의 결과를 재사용한다. 모델이 숫자를 새로 계산해서 기존 숫자 owner를 대신하지 않는다.

`_bind_method_bundle`은 투자 판단의 실제 회사·보유자 판단과 묶는 과정에서도 사전 계산 catalog와 감사 기록이 바뀌지 않았는지 확인한다.

### 4. INVESTMENT DECISION: 기존 B와 B2

`IntegratedMonitoringSession.build('INVESTMENT_DECISION')` → `integrated_investment_decision.build` → `_buyer_request` → 공통 전송으로 종목별 한 번의 모델 응답을 받는다.

출력은 회사·보유자 판단과 최종 신규매수 경제 판단을 함께 포함한다. `_schema_sample`은 허용되는 출력 분기를 구성하기 위한 코드 내부 표본이며, 이전에 수락한 모델 판단이 아니다. 표본값으로 투자 판단을 고정하지 않고 실제 응답으로 다시 검증한다.

`accept`는 기존 B 의미 검증, 실제 선택 구조·기업 방향에 맞춘 B2 검증을 실행한다. `verify_derivation`은 B/B2 호환 결과가 같은 신규 응답에서 나온 것인지 확인한다. 가격 구조 선택 이유, 사업 근거·반대 근거, HOLD/선제 축소/방어적 축소의 차이, WAIT 해소 조건을 한 판단 안에서 설명한다.

### 5. VALIDATE와 RENDER

`integrated_runtime._bind_render_rows` → `IntegratedDecisionRenderReceipt` → `verify_render_receipt`가 실제 INVESTMENT_DECISION 슬롯의 수락과 파생 뷰를 연결한다. 이는 종료된 옛 B2 전송 권한을 재사용하는 절차가 아니다.

`integrated_runtime._messages` → `production_message_renderer.prepare_stock_message` / `finish_stock_message` → `detailed_stock_message_v2.build_detailed_plan_v2` / `render_detailed_v2`가 기존 숫자·근거 검증과 문안을 재사용한다. Summary는 `accepted_stock_summary` → `project_regular_summary` → `summary_message` → `render_v6` 경로로 연결한다. VALIDATE 이후 저장된 문안 hash가 일치해야 RENDER가 같은 문안을 내보낸다.

저장 결과의 독립 읽기는 `model_timeout_retry.read_no_send_partition` → `integrated_readback.read_integrated_partition`으로 분기한다. `_read_stages`가 단계별 저장 입력·수락 응답과 최종 문안을, `_read_journal`이 실제 새 ModelPlan과 호출 원장을, `_verify_attempts`가 각 물리 호출의 원응답·타임아웃·종목별 거절 기록을 확인한다. `_verify_derived`는 실제 전송 입력과 하나의 투자판단 응답을 파생 B/B2 뷰 및 렌더 영수증에 연결한다. 이 읽기는 실행 권한이나 B2 승인 객체를 만들지 않는다. 당시 worker·공급자의 현재 상태를 새로 확인하는 절차도 아니다.

`scripts/quality_comparison.py readback`은 기존 격리 실행기의 하위 명령이다. `--cycle`, `--comparison-plan`, `--invocation-journal`을 읽고 `--output`의 별도 검토 결과만 만든다. MARKET의 확정 타임아웃 재시도는 기존 transport 내부에서 처리하므로 stage 폴더의 `attempt-1`은 한 논리 요청의 최종 응답이다. 실제 시도 수와 각 타임아웃은 물리 호출 원장에서 확인한다. BUSINESS CORE와 INVESTMENT DECISION의 단계 말미 재시도는 물리 ordinal별 stage 폴더를 사용한다. 둘을 같은 폴더 구조라고 가정하지 않는다.

## 역사 PER/PBR 제외 경계

새 경로에만 `valuation_history_policy=CURRENT_MULTIPLES_ONLY_V1`을 명시한다. 기존 Source 파일·영수증·과거 결과를 바꾸지 않는다.

| 기존 함수 경로 | 새 경로에서의 처리 |
|---|---|
| `freeze_kr_history`, `read_frozen_kr_history`, `retain_kr_observations` | 과거 기록·현재 관측 보존 기능은 남긴다. 이 경로는 별도의 신규 provider 호출을 만들지 않는다. |
| `derive_current_valuation` → `attach_retained_history` | 기존 Source 준비·검증을 유지하되 새 판단 입력의 필수조건으로 역사 배수를 삼지 않는다. |
| `eligible_range_inputs` → `valuation_policy` | 원본 변환 검증 후 작업 복사본에서 `without_historical_candidates`로 역사 배수 기반 후보를 제외한다. |
| `historical_price_context`, `append_native_reference_candidates`, `append_official_history_candidates` | 새 current-only 입력에서는 역사 후보를 만들지 않는다. 기존 5단계·보존본 경로는 유지한다. |
| `current_only_projection` | provider 직접값과 현재 분모를 보존하고 역사 분포·표본·미선택 항목만 제외한다. 회사 재무·이익·현금흐름 과거자료와 Native 기술자료는 지우지 않는다. |
| `new_buyer_v2_contract.prompt_for` | 새 marker에만 현재 배수·현재 분모 지침을 사용한다. 옛 역사 방법 검토를 의무화하는 지침을 제거한다. |
| `_economic_price_projection`, `_economic_price_lines`, `_historical_price_row` | 현재 공시 분모와 현재 가격 비교 한계를 독립적으로 표시한다. 역사 표본 부족을 현재 분모 오류로 바꾸지 않는다. |
| `accepted_stock_summary`, `_historical_method_lines`, `_independent_method_lines` | 새 row marker를 전달한다. 역사배수 미확보 반복은 제외하고 현재 PER/PBR/fPER·독립 FY1/장부가법의 실제 판단 근거는 유지한다. |

현재 배수만으로 매력·고평가를 자동 판정하지 않는다. 역사 분포를 제외했다고 신규 WAIT를 자동 BUY로 변경하거나, 실제 분모·기간·주식·통화 기준 검증을 생략하지 않는다.

## 동적 경계와 필요한 실제 시험

정적 함수 목록은 다음을 대신하지 않는다.

- 실제 출력 스키마가 종목별 근거·제한 범위에서 정상 생성되는지.
- source owner와 worker/lease fd가 실제 Mac에서 연결되는지.
- 300초 확정 타임아웃·최대 2회 재시도·15초 pacing과 종목 격리가 유지되는지.
- 동일 응답에서 파생된 기업·보유자·신규 판단이 의미 검증과 렌더를 통과하는지.
- 보존 Source로 시험한 새 문안이 옛 결과보다 근거·대안 비교를 잘 보존하는지.

운영 pin이나 예약 전환 여부는 이 문서가 증명하지 않는다. 별도 후보의 무호출 검사와 모델 비교 결과, 실제 운영 readback을 구분해 기록한다.
