"""보안 점검 시나리오 실측 (docs/security/attack-scenarios.md S1~S22).

규칙
- 모든 테스트는 "안전하다면 이래야 한다"를 assert 한다.
- 실제로 뚫린 것은 xfail(strict=True)로 표시하고 reason 맨 앞에 판정을 적는다.
  → 앱을 고치면 XPASS 가 나서 strict 때문에 실패함 = xfail 을 지우라는 신호.
- 11-27은 판정만. 12-02에 S7·S22(경쟁 상태) 수정 → xfail 제거, 재발방지 테스트로 전환.
- 12-14에 S2 수정(판매자 토큰) → 재발방지 테스트로 전환. S3는 익명 차단까지, 역할 구분은 남은 한계(xfail).
- 나머지 뚫림(S16·S17)은 아직 미수정.
"""
import re
from pathlib import Path

import pytest

from tests.api.conftest import PEN, SNEAKERS, EARPHONE, assert_error
from tests.security.conftest import QA_HEADERS, fire_together
from tests.conftest import ADMIN_HEADERS

STATIC = Path(__file__).resolve().parents[2] / "app" / "static"


def xfail(verdict: str, why: str):
    return pytest.mark.xfail(strict=True, reason=f"[{verdict}] {why}")


def xfail_race(verdict: str, why: str):
    """경쟁 상태는 매번 재현된다는 보장이 없어서 strict=False (안 터진 회차를 실패로 치지 않음)."""
    return pytest.mark.xfail(strict=False, reason=f"[{verdict}] {why}")


# ───────── 인증·권한 (A01, A07) ─────────

@xfail("설계상 의도", "서비스 API에 인증이 없음. user_id만 바꾸면 남의 주문이 보임 (0번 A/B 결정 대기)")
def test_s1_cannot_read_other_users_orders(shop, client):
    victim = shop.new_user()
    shop.order(victim, {PEN: 1})
    # 공격자는 자기 토큰/세션 없이 victim id만 넣어 조회
    res = client.get(f"/users/{victim}/orders")
    assert res.status_code in (401, 403)


# S2 수정(12-14): /admin/* · 상태 변경 API에 X-Admin-Token 필수 (11-27 실측: 무인증 PATCH 200 → 1원 주문 성립)
ADMIN_CALLS = [
    ("GET", "/admin/orders", None),
    ("POST", "/admin/products", {"name": "공격상품", "price": 1, "stock": 1}),
    ("PATCH", f"/admin/products/{EARPHONE}", {"price": 1}),
    ("POST", "/orders/1/status", {"status": "PREPARING"}),
]


@pytest.mark.parametrize("method, path, body", ADMIN_CALLS)
@pytest.mark.parametrize("token", [None, "", "local-qa-token", "admin", "wrong-token"])
def test_s2_admin_api_requires_auth(client, method, path, body, token):
    """토큰 없음 · 빈 값 · QA 토큰 · 추측 값 → 전부 401 (QA 토큰으로 판매자 API를 못 씀)."""
    headers = {} if token is None else {"X-Admin-Token": token}
    res = client.request(method, path, json=body, headers=headers)
    assert res.status_code == 401, res.text


def test_s2_one_won_attack_blocked(client, shop, user):
    """S2 재발 방지: 무인증 가격 변경은 401이고 가격이 그대로 → 1원 주문 불가. 토큰이 있으면 정상 수정."""
    before = client.get(f"/products/{EARPHONE}").json()["price"]
    assert client.patch(f"/admin/products/{EARPHONE}", json={"price": 1}).status_code == 401
    assert client.get(f"/products/{EARPHONE}").json()["price"] == before
    res = shop.order(user, {EARPHONE: 1})
    assert res.status_code == 201
    assert res.json()["items_amount"] == before
    assert client.patch(f"/admin/products/{EARPHONE}", json={"price": 1}, headers=ADMIN_HEADERS).status_code == 200


def test_s3_anonymous_cannot_change_status(client, shop):
    """S3 일부 수정: 익명 요청으로 택배사(carrier) 이름의 상태 이력을 남길 수 없음 (401)."""
    order = shop.order_in("SHIPPING")
    res = client.post(f"/orders/{order['id']}/status", json={"status": "DELIVERED", "actor": "carrier"})
    assert res.status_code == 401


@xfail("남은 한계", "판매자/택배사 토큰이 하나라서, 판매자 토큰으로 carrier 이름의 이력을 남길 수 있음 (역할별 로그인 필요)")
def test_s3_actor_cannot_be_forged(client, shop):
    order = shop.order_in("SHIPPING")
    res = client.post(f"/orders/{order['id']}/status", json={"status": "DELIVERED", "actor": "carrier"}, headers=ADMIN_HEADERS)
    # 안전하다면: 택배사 인증으로만 carrier 이력 가능 → 판매자 토큰은 거부
    assert res.status_code in (401, 403)


def test_s3_actor_limited_to_staff_roles(client, shop):
    """actor 값 자체는 seller/carrier만 허용 (customer·admin·임의 문자열은 422) → 이 부분은 막힘."""
    order = shop.order_in("PAID")
    for fake in ("customer", "admin", "qa-tool", "<script>"):
        res = client.post(f"/orders/{order['id']}/status", json={"status": "PREPARING", "actor": fake}, headers=ADMIN_HEADERS)
        assert res.status_code == 422, fake


@xfail("설계상 의도", "주문 주인 확인 없음 → 남의 주문 취소 가능 (S1과 같은 원인)")
def test_s4_cannot_cancel_other_users_order(client, shop):
    order = shop.order_in("PAID")
    res = client.post(f"/orders/{order['id']}/cancel")
    assert res.status_code in (401, 403)


def test_s5_qa_tools_reject_missing_or_guessed_token(client, monkeypatch):
    monkeypatch.setenv("QA_TOKEN", "real-secret-token")
    assert client.post("/qa/seed").status_code == 401
    for guess in ("local-qa-token", "", "null", "admin", "REAL-SECRET-TOKEN"):
        assert client.post("/qa/seed", headers={"X-QA-Token": guess}).status_code == 401, guess


@xfail("설계상 의도", "DEMO_MODE=true면 /admin 화면이 쓰도록 /config가 판매자 토큰도 내려줌 → 공개 데모에선 S2가 화면 경유로 여전히 가능 (S6과 같은 구조)")
def test_s2_demo_config_does_not_leak_admin_token(client, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    assert client.get("/config").json()["admin_token"] is None


@xfail("설계상 의도(영향 큼)", "DEMO_MODE=true면 /config가 QA 토큰을 그대로 내려줌 → 공개 데모에서 누구나 /qa/reset 가능")
def test_s6_demo_config_does_not_leak_qa_token(client, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("QA_TOKEN", "render-generated-secret")
    assert client.get("/config").json()["qa_token"] is None


def test_s6_leaked_token_allows_reset(client, monkeypatch):
    """S6 영향 확인: /config로 얻은 토큰으로 전체 초기화가 실제로 됨 (통과 = 공격 성공)."""
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("QA_TOKEN", "render-generated-secret")
    token = client.get("/config").json()["qa_token"]
    assert client.post("/qa/reset", headers={"X-QA-Token": token}).status_code == 200
    assert client.get("/products").json() == []


def test_s6_local_default_token_only_in_page_script():
    """index.html의 local-qa-token 기본값은 localStorage에 값이 없을 때 입력칸을 채우는 용도뿐."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert html.count("local-qa-token") == 1


# ───────── 비즈니스 로직 (A04) — 동시 요청은 실서버 ─────────

def _qa(c, path, body):
    r = c.post(f"/qa{path}", json=body, headers=QA_HEADERS)
    assert r.status_code < 400, r.text
    return r.json()


# S7 수정(12-02): 11-27 실측 동시 10건 중 6건 할인 → 쿠폰 사용 UPDATE에 used_order_id IS NULL 조건 + rowcount 확인
def test_s7_coupon_used_only_once_under_concurrency(live):
    import httpx
    with httpx.Client(base_url=live) as c:
        uid = _qa(c, "/users/bulk", {"count": 1})[0]["id"]
        cid = _qa(c, "/coupons/issue", {"user_id": uid, "discount_type": "FIXED", "value": 1000})["id"]
        stock_before = c.get(f"/products/{PEN}").json()["stock"]
    body = {"user_id": uid, "items": [{"product_id": PEN, "quantity": 1}], "coupon_id": cid}
    res = fire_together(10, lambda cl: cl.post(f"{live}/orders", json=body))
    codes = sorted(r.status_code for r in res)
    print("S7 응답코드:", codes)
    assert codes.count(201) <= 1, f"같은 쿠폰으로 {codes.count(201)}건 할인됨: {codes}"
    assert 500 not in codes, f"동시 요청에서 500 발생: {codes}"
    assert codes.count(201) == 1, f"정상 주문 1건도 성공해야 함: {codes}"
    assert all(r.json()["error"]["code"] == "COUPON_ALREADY_USED" for r in res if r.status_code == 409)
    # 실패한 주문의 재고 차감은 되돌려져야 함 (쿠폰 검사에서 막혀도 트랜잭션 전체 롤백)
    import httpx as hx
    assert hx.get(f"{live}/products/{PEN}").json()["stock"] == stock_before - 1


def test_s8_no_oversell_under_concurrency(live):
    import httpx
    with httpx.Client(base_url=live) as c:
        uids = [u["id"] for u in _qa(c, "/users/bulk", {"count": 10})]
        pid = _qa(c, "/products", {"name": "경쟁재고", "price": 1000, "stock": 3})["id"]
    it = iter(uids)
    lock = __import__("threading").Lock()

    def send(cl):
        with lock:
            uid = next(it)
        return cl.post(f"{live}/orders", json={"user_id": uid, "items": [{"product_id": pid, "quantity": 1}]})

    res = fire_together(10, send)
    codes = sorted(r.status_code for r in res)
    print("S8 응답코드:", codes)
    import httpx as hx
    stock = hx.get(f"{live}/products/{pid}").json()["stock"]
    assert codes.count(201) <= 3 and stock >= 0, f"201={codes.count(201)}, stock={stock}"
    assert codes.count(201) + stock == 3


# S22 수정(12-02): 11-27 실측 재고 10→35 → 상태 UPDATE에 AND status = 읽은 상태 조건 + rowcount 확인
def test_s22_concurrent_cancel_restores_stock_once(live):
    """(S22, 코드 읽다 추가) 같은 주문을 동시에 10번 취소 → 재고는 한 번만 복구돼야 함.

    change_status가 상태를 트랜잭션 밖에서 읽고, UPDATE에 'AND status = 이전상태' 조건이 없음.
    """
    import httpx
    with httpx.Client(base_url=live) as c:
        uid = _qa(c, "/users/bulk", {"count": 1})[0]["id"]
        pid = _qa(c, "/products", {"name": "취소경쟁", "price": 1000, "stock": 10})["id"]
        oid = c.post("/orders", json={"user_id": uid, "items": [{"product_id": pid, "quantity": 5}]}).json()["id"]
        assert c.get(f"/products/{pid}").json()["stock"] == 5
    res = fire_together(10, lambda cl: cl.post(f"{live}/orders/{oid}/cancel"))
    codes = sorted(r.status_code for r in res)
    stock = httpx.get(f"{live}/products/{pid}").json()["stock"]
    history = httpx.get(f"{live}/orders/{oid}").json()["history"]
    print("S22 응답코드:", codes, "재고:", stock, "취소이력:", sum(h["to_status"] == "CANCELED" for h in history))
    assert stock == 10, f"재고가 {stock}개 (정상 10) — 취소 {codes.count(200)}건 성공"
    assert codes.count(200) == 1 and 500 not in codes, f"취소는 정확히 1건만 성공해야 함: {codes}"
    assert sum(h["to_status"] == "CANCELED" for h in history) == 1


@xfail("설계상 의도", "구매 제한이 '주문 1건당'(SPEC R4·시드 '1회 1개'). 1개씩 여러 번 주문하면 한정판을 재고만큼 살 수 있음")
def test_s9_purchase_limit_per_user(shop, user):
    assert shop.order(user, {SNEAKERS: 1}).status_code == 201
    assert shop.order(user, {SNEAKERS: 1}).status_code == 409


def test_s10_client_price_fields_ignored(client, user):
    res = client.post("/orders", json={
        "user_id": user, "items": [{"product_id": PEN, "quantity": 2, "price": 1, "unit_price": 1}],
        "price": 1, "total_amount": 1, "discount_amount": 999999, "shipping_fee": 0,
    })
    assert res.status_code == 201
    body = res.json()
    assert body["items_amount"] == 2000
    assert body["total_amount"] == 2000 + 3000  # 19,800원 미만 → 배송비 3,000원


@pytest.mark.parametrize("qty", [-1, 0, 100, 2**31, 2**63, 10**30])
def test_s11_abnormal_quantity_rejected_without_500(shop, user, qty):
    res = shop.order(user, {PEN: qty})
    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "INVALID_QUANTITY"


@pytest.mark.parametrize("start, target", [
    ("PAID", "DELIVERED"), ("PAID", "SHIPPING"), ("CONFIRMED", "PAID"),
    ("CANCELED", "PAID"), ("RETURNED", "DELIVERED"), ("DELIVERED", "CONFIRMED"),
])
def test_s12_status_skip_or_reverse_rejected(client, shop, start, target):
    order = shop.order_in(start)
    res = client.post(f"/orders/{order['id']}/status", json={"status": target}, headers=ADMIN_HEADERS)
    # DELIVERED→CONFIRMED는 고객 전용이라 직원 API에서 403 STATUS_NOT_ALLOWED_FOR_ACTOR
    assert res.status_code in (400, 403, 409), res.text


def test_s13_returned_order_restores_coupon_only_once(client, shop, user):
    cid = shop.coupon(user)
    oid = shop.order(user, {PEN: 1}, cid).json()["id"]
    client.post(f"/qa/orders/{oid}/advance", json={"target_status": "DELIVERED"}, headers=QA_HEADERS)
    assert client.post(f"/orders/{oid}/return").status_code == 200
    assert client.post(f"/orders/{oid}/status", json={"status": "RETURNED"}, headers=ADMIN_HEADERS).status_code == 200
    # 같은 주문을 다시 반품완료 시도 → 막혀야 함
    assert client.post(f"/orders/{oid}/status", json={"status": "RETURNED"}, headers=ADMIN_HEADERS).status_code == 409
    # 복구된 쿠폰은 정확히 한 번 더 쓸 수 있음
    assert shop.order(user, {PEN: 1}, cid).status_code == 201
    assert_error(shop.order(user, {PEN: 1}, cid), 409, "COUPON_ALREADY_USED")


# ───────── 입력·정보 노출 (A03, A05) ─────────

SQLI = ["' OR 1=1--", "' OR '1'='1", "1; DROP TABLE users;--", "\" OR \"\"=\"", "admin'--"]


@pytest.mark.parametrize("payload", SQLI)
def test_s14_sql_injection_login(client, payload):
    res = client.post("/users/login", json={"email": payload})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "USER_NOT_FOUND"


@pytest.mark.parametrize("payload", SQLI)
def test_s14_sql_injection_status_filter(client, payload):
    res = client.get("/admin/orders", params={"status": payload}, headers=ADMIN_HEADERS)
    assert res.status_code == 400
    assert client.get("/products").status_code == 200  # 테이블이 살아 있음


def test_s14_sql_injection_product_name_stored_as_text(client):
    res = client.post("/admin/products", json={"name": "x'); DROP TABLE products;--", "price": 1000, "stock": 1}, headers=ADMIN_HEADERS)
    assert res.status_code == 201
    assert any(p["name"] == "x'); DROP TABLE products;--" for p in client.get("/products").json())


# 서버에서 온 객체의 사용자 입력 필드(p.name, o.cancel_reason, err.message …)만 본다.
# 화면 안에서 만든 지역 변수(예: shop.html의 reason = "품절" 라벨)는 사용자 입력이 아니라서 제외.
_TEMPLATE_VAR = re.compile(r"\$\{([^{}]*?\.(?:name|product_name|email|reason|cancel_reason|message|code)[^{}]*?)\}")


@pytest.mark.parametrize("html_page", ["shop.html", "admin.html", "index.html"])
def test_s15_user_text_escaped_before_innerhtml(html_page):
    """저장형 XSS: 사용자가 넣을 수 있는 문자열(상품명·이메일·사유·에러문구)이 화면에 HTML로 들어갈 때 esc()를 거치는지.

    textContent에 넣는 줄은 HTML로 해석되지 않으므로 제외한다. (정적 검사 — 브라우저 실측은 아님)
    """
    unsafe = []
    for no, line in enumerate((STATIC / html_page).read_text(encoding="utf-8").splitlines(), 1):
        if "textContent" in line:
            continue
        for expr in _TEMPLATE_VAR.findall(line):
            if not expr.strip().startswith("esc(") and "STATUS_LABEL" not in expr:
                unsafe.append(f"{html_page}:{no} ${{{expr}}}")
    assert not unsafe, "esc() 없이 HTML에 들어가는 값: " + ", ".join(unsafe)


@xfail("뚫림(낮음)", "가입 여부가 응답으로 구분됨: 없는 이메일 404 USER_NOT_FOUND / 있는 이메일 200 (비밀번호 없는 데모라 영향 낮음)")
def test_s16_login_does_not_reveal_account_existence(client, user):
    known = client.get(f"/users/{user}").json()["email"]
    a = client.post("/users/login", json={"email": known})
    b = client.post("/users/login", json={"email": "nobody@example.com"})
    assert a.status_code == b.status_code


@pytest.mark.parametrize("method, path, kwargs", [
    ("post", "/orders", {"content": b"{not json", "headers": {"Content-Type": "application/json"}}),
    ("get", "/orders/999999", {}),
    ("get", "/products/abc", {}),
    ("post", "/users/login", {"json": {}}),
])
def test_s17_errors_do_not_leak_internals(client, method, path, kwargs):
    res = getattr(client, method)(path, **kwargs)
    assert 400 <= res.status_code < 500, res.text
    text = res.text.lower()
    for leak in ("traceback", "sqlite", "select ", "file \"", "app/services.py"):
        assert leak not in text, leak


@xfail("뚫림(낮음)", "SQLite 정수 범위(2^63) 밖 id → OverflowError → 500. 응답에 내부 정보는 안 나옴")
@pytest.mark.parametrize("path", ["/products/9223372036854775808", "/orders/9223372036854775808",
                                  "/users/9223372036854775808/orders"])
def test_s17_huge_id_returns_4xx_not_500(path, tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    c = TestClient(create_app(str(tmp_path / "t.db")), raise_server_exceptions=False)
    res = c.get(path)
    assert res.status_code < 500, res.status_code
    assert "traceback" not in res.text.lower()


@xfail("설계상 의도", "/docs(Swagger)·/openapi.json 공개 → 공격면 지도 노출. 학습용 데모라 공개 유지 중")
def test_s18_api_docs_not_public(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

# S19·S20·S21(Slack 서명·권한·사용량 제한)은 tests/test_slack_bot.py의 기존 테스트로 판정한다.
#   S19: test_signature_valid_and_tampered, test_signature_rejects_old_requests, test_endpoint_rejects_bad_signature
#   S20: test_role_matrix, test_channel_restriction, test_no_permission_config_locks_everything
#   S21: test_rate_limit_per_user, test_rate_limiter_window (재시작 초기화는 README 한계에 기재)
