# 2026-12-14 S2 수정: 판매자 API에 토큰 필수

## 배경
- 11-27 보안 실측에서 S2(높음)가 뚫림으로 판정됐다. `/admin/*`에 인증이 없어서 `PATCH /admin/products/1 {"price": 1}`이 200을 돌려주고, 이어서 1원 주문(201)이 성립했다.
- 12-02에는 S7·S22만 고쳤고, S2·S3는 "인증 방식 결정 후"로 미뤄 두었다.

## 결정
- 11-26 선택지: A안(인증은 범위에서 제외) / **B안(간이 인증 추가)** → **B안** 채택. 판매자/택배사 API에 `X-Admin-Token` 헤더 하나를 요구한다.
- 판매자/택배사 역할별 로그인은 화면까지 바꿔야 해서 보류했다. 그래서 S3는 익명 요청 차단까지만 했다.

## 변경
| 파일 | 내용 |
|---|---|
| `app/deps.py` | `require_admin_access`: `ADMIN_TOKEN` 환경변수(기본 `local-admin-token`)와 다르면 401 |
| `app/routers/service.py` | `GET /admin/orders`, `POST /admin/products`, `PATCH /admin/products/{id}`, `POST /orders/{id}/status`에 적용. 고객 API(주문·취소·반품·구매확정)는 그대로 |
| `app/main.py` | 데모 모드일 때만 `/config`에 `admin_token`을 넣는다 (QA 토큰과 같은 방식) |
| `app/static/admin.html` | 요청마다 `X-Admin-Token`을 보낸다. 데모면 자동으로 채우고, 아니면 입력칸을 보여준다 (QA 도구 화면과 같은 방식) |
| `render.yaml` | `ADMIN_TOKEN` 자동 생성 |
| `targets/qa-mall.yaml` | 상태 변경 호출에 `X-Admin-Token` 추가 |

## 테스트
- 전체 323건: 312 통과, 11 xfail (e2e 20건 포함).
- `test_s2_admin_api_requires_auth`: API 4개 × 토큰 5종(없음·빈 값·QA 토큰·추측 값 2개) = 20케이스 전부 401.
- `test_s2_one_won_attack_blocked`: 무인증 가격 변경 401 → 가격 그대로 → 주문 금액도 원래 가격. 토큰이 있으면 정상으로 수정된다.
- `test_s3_anonymous_cannot_change_status`: 익명으로 carrier 이력 남기기 401.
- 기존 xfail `test_s2_admin_api_requires_auth`와 `test_s3_actor_cannot_be_forged`가 XPASS(strict)로 실패해서 수정을 알려줬다. 그래서 xfail을 지우고 재발방지 테스트로 바꿨다.

## 남은 한계 (xfail로 기록)
- **데모 모드 토큰 노출**: 공개 데모는 `/admin` 화면을 쓸 수 있게 `/config`가 판매자 토큰을 내려준다. 데모에서는 화면을 통하면 여전히 가격을 바꿀 수 있다(S6 QA 토큰과 같은 구조). 데모 데이터는 무료 플랜 재시작 때 초기화된다.
- **S3 역할 구분**: 토큰이 하나라서 판매자 토큰으로 carrier 이름의 이력을 남길 수 있다.
