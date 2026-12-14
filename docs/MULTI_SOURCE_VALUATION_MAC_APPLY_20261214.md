# Codex Mac 적용 지시서 — 다중 출처 가치평가 P0–P3

## 목적과 이번 실행 범위

첨부 패치를 정기·장전과 연구의 격리 후보에 적용하고, Mac Python 환경에서
변경 경계의 무호출 검증을 수행한다. 코드 변경은 항상 Git 커밋으로 남긴다.
동일한 기능을 다시 설계·재구현하거나 원본을 다시 수집할 필요는 없다.

이번 인수 작업은 후보 적용·오프라인 검증·결과 제출까지다. 운영 전환,
예약 강제 실행, 금융·모델 호출, 신규 연구, 발송은 포함하지 않는다.
P4 독립 검증군과 P5 실모델 검증은 아래 후속 계획으로 분리돼 있다.

## 실제 Mac 기준과 첨부 Git 이력

| 역할 | 이 패치가 대조한 실제 Mac 후보 commit | tree |
|---|---|---|
| 정기·장전 | `8214e1a26087c44c07091111e97a857fbedf5bc1` | `4c1c612b11a03ffefbd7d4052a26c0cde2b7e236` |
| 연구 | `2a04bbf5a7cc27ccbd0ee784034902ea3a235e16` | `1bd93b101eaaa22c10b0b6ff94df5843928842c7` |

첨부의 로컬 commit은 제출된 소스에서 재구성한 후보의 이력이다. 위 Mac
commit과 같은 ancestry라고 취급하지 않는다. `metadata/commits.json`에는
역할별 실제 기준·로컬 기준·최종 SHA·tree·parent가 있으며,
`metadata/file_manifest.json`에는 변경 전후 파일 SHA-256이 있다.

1. 최신 Mac 결과와 현재 후보 위치를 확인한다. 이미 적용된 동일 변경은 재적용하지 않는다.
2. 각 역할의 해당 기준에서 격리 worktree/branch를 만든다. 사용자 작업 파일은 보존한다.
3. 변경 전 파일 해시를 manifest와 대조하고 역할별 `patches/regular` 또는
   `patches/research`의 번호 순서로 `git am --3way`를 적용한다.
4. 현재 후보에 별도 변경이 있으면 그 변경을 보존해 같은 기능을 병합한다.
   전체 파일 덮어쓰기로 충돌을 없애지 않는다. 기준이 다른 경우에는 실제
   차이와 병합 결과를 기록한다.
5. 추가 수정이 필요했다면 별도 commit으로 남긴다. 최종 commit/tree/parent와
   작업 트리 상태, 변경 파일 해시를 결과에 포함한다.

운영 핀, 네 예약의 LIVE_REPORT_SEND, MCP·Consumer, Stock, 연구 NO_SEND,
QC 발송 차단은 이 후보 인수 작업의 변경 대상이 아니다.

## 구현 내용 확인

`docs/MULTI_SOURCE_VALUATION_P0_P5.md`와
`docs/MULTI_SOURCE_VALUATION_VALIDATION_20261214.md`를 읽는다.

- 공식 EPS/BPS 검증기는 유지한다. 공급자 보고값을 공식 검증 완료로 바꾸지 않는다.
- Finnhub 직접 TTM EPS·분기 BPS를 기존 가치평가 Owner에 연결한다.
- Kiwoom의 기간 미상 직접 EPS·BPS는 민감도 입력으로 남긴다.
- 기존 KIS FY1 및 native PER/PBR/forwardPE 활용은 유지한다.
- `REPORTED_EPS_MULTIPLE`과 사업 설명을 갖춘 `BUSINESS_JUDGMENT`를 새 입력에서 사용한다.
- 현재가 비교 적격성과 독립 가치 범위의 유용성을 분리한다.
- 새 입력의 분모에 기존 Source 사용 제한을 적용하고 출처·기간을 표시한다.
- 역사적 밸류에이션과 Batch D 사용자 투자 가설 검증은 계속 제외한다.

## 필요한 검증

기존 Mac 가상환경에서 아래 11개 시험 파일을 실행한다. 이 집합은 이번
변경과 실제 연결 경계를 확인하기 위한 것으로 FULL QC가 아니다.

```text
tests/test_provider_reported_value_inputs.py
tests/test_valuation_method_scenarios.py
tests/test_multi_source_valuation_owner.py
tests/test_provider_value_presentation.py
tests/test_integrated_business_method_guidance.py
tests/test_integrated_investment_decision.py
tests/test_integrated_runtime.py
tests/test_integrated_valuation_policy.py
tests/test_regular_summary_v6.py
tests/test_regular_summary_v7.py
tests/test_model_input_projection.py
```

제출 환경에서는 역할별 232 PASS, 1 SKIP였다. 기존
`test_core_projection_keeps_full_authority_and_binds_actual_prompt` 1건은
기준판과 후보에서 `_core_recovery_specs` fixture 누락으로 같게 실패했다.
그 근거를 `audit/projection_baseline_existing_failure.xml`과
`audit/projection_focus.xml`에 기록하고 최종 집합에서 해당 1건만 제외했다.
Mac에서 같은 문제가 나오면 이번 패치 회귀로 잘못 합산하지 않는다.
Mac 원래 fixture로 통과한다면 실제 결과를 그대로 기록한다.

선택 P0 fixture가 없어 생긴 SKIP는 통과로 집계하지 않는다. 제출 환경에서
추가 연결한 과거 helper/recipe는 원본 SHA가 확인된 시험 의존성이다.
Mac의 기존 정상 의존성을 사용하며 fake recipe·영수증을 만들지 않는다.

이미 받은 BG6와 한국 12/11 정규 원본을 각각 `retained/bg6`, `retained/kr`에
읽기 전용으로 풀어 두고 새 CLI를 사용할 수 있다. 원본을 재수집하지 않는다.
아래 경로 변수는 실제 로컬 경로로 지정하며 Python은 프로젝트 환경을 사용한다.

```bash
PYTHONPATH=. python scripts/review_multi_source_retained.py \
  --retained-root "$TM_RETAINED_ROOT" --output "$TM_REVIEW_OUT/retained.json"

PYTHONPATH=. python scripts/review_multi_source_presentation.py \
  --retained-root "$TM_RETAINED_ROOT" --output "$TM_REVIEW_OUT/presentation.json" \
  --baseline-ref "$TM_MAC_BASE"

PYTHONPATH=. python scripts/review_multi_source_prompt_budget.py \
  --retained-root "$TM_RETAINED_ROOT" --output "$TM_REVIEW_OUT/prompt_budget.json"

PYTHONPATH=. python scripts/review_multi_source_proposal_stress.py \
  --retained-root "$TM_RETAINED_ROOT" --output "$TM_REVIEW_OUT/proposal_stress.json"
```

CLI 결과는 새 경로에 쓴다. 기존 원문·실패·수락 영수증은 변경하지 않는다.
동일 코드·원본으로 이미 충분히 확인된 결과는 해시 일치 시 재사용할 수 있다.
단순히 시험 횟수를 늘리기 위해 같은 실행을 반복하지 않는다.

## 확인 범위와 미확인 범위

- 공급자 helper는 9종목/18필드, 저장 semantic/accepted는 9쌍을 확인했다.
- 한국 6종목의 전체 view 영수증 오류는 기준판과 같다. 별도 원문 조회 없이
  영수증을 재생성해 없애지 않는다.
- BG 새로운 전체 Source는 이 패키지의 수락 범위가 아니다. 실제 저장
  prepared context와 합성 방법 제안을 사용한 입력 크기 측정으로 구분한다.
- BG 두 합성 제안의 최대 계약 설명 입력은 522,416바이트였다. 512KiB보다
  1,872바이트 작지만, 다른 실제 응답까지 보증하지 않는다.
- 기존 코드의 전송 한도는 바꾸지 않는다. 신규 입력은 512KiB 설계 기준으로
  계측한다. 자료·분모·문안을 조용히 잘라 맞추지 않는다.
- 공급자 입력의 사용 가능, 방법 계산, 모델의 실제 선택, 생산 Source 수락,
  최종 RENDER는 서로 다른 결과로 기록한다.

## P4·P5 후속 계획

**P4:** 이번 후보를 고정한 후 기존 선정표의 holdout 24종목으로 일반성을
확인한다. 종목별 성공률만 보지 말고 공급자·증권 종류·기간·통화·양수/0/음수·
공식/공급자 불일치·가격 부재별로 사용과 제한이 맞는지 확인한다. 판정을
확인한 뒤 맞춤 티커 예외를 추가하지 않는다. 결함 수정 시 해당 검증군이
개발에 노출됐다는 사실을 기록하고 독립 검증 상태를 재평가한다.

**P5:** 4–6종목의 실제 모델 결과로 사업 이유와 반대 근거, 방법 선택·미선택,
배수별 가정, 출처 표시, 신규/보유자 분리와 최종 문안을 확인한다. 공식값만,
공급자값만, 혼재/불일치, 기간 미상을 포함한다. 최신 승인 범위에서 실행하며
이미 승인된 동일 범위를 반복 확인 요청으로 지연하지 않는다.

이번 인수에서는 P4 금융자료를 열거나 P5 모델 실행을 시작하지 않는다.

## 제출 결과

역할별 실제 Mac commit/tree/parent, 적용 diff, 시험 XML, 변경 경계와 보존
원본 대조표, 프롬프트 바이트 수, 확인하지 못한 단계와 원인을 한 묶음으로
제출한다. 공식 분모 적격 수 증가를 이번 변경의 성공 조건으로 삼지 않는다.
공급자 입력이 올바른 용도로 사용되고 그 한계가 판단·표시에 일관되게
전달되는지를 보고한다. 결과 코드·도구 변경은 모두 Git 커밋에 포함한다.
