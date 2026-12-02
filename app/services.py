"""커머스 주문 도메인 로직. API 라우터와 QA 도구가 모두 이 함수들을 거친다."""
import secrets
import sqlite3
from collections import deque
from datetime import datetime, timedelta, timezone

PAID = "PAID"                          # 결제완료
PREPARING = "PREPARING"                # 상품준비중
SHIPPING = "SHIPPING"                  # 배송중
DELIVERED = "DELIVERED"                # 배송완료
CONFIRMED = "CONFIRMED"                # 구매확정
CANCELED = "CANCELED"                  # 주문취소
RETURN_REQUESTED = "RETURN_REQUESTED"  # 반품요청
RETURNED = "RETURNED"                  # 반품완료

STATUSES = [PAID, PREPARING, SHIPPING, DELIVERED, CONFIRMED, CANCELED, RETURN_REQUESTED, RETURNED]

ALLOWED_TRANSITIONS = {
    PAID: {PREPARING, CANCELED},
    PREPARING: {SHIPPING, CANCELED},
    SHIPPING: {DELIVERED},
    DELIVERED: {CONFIRMED, RETURN_REQUESTED},
    RETURN_REQUESTED: {RETURNED},
    CONFIRMED: set(),
    CANCELED: set(),
    RETURNED: set(),
}

# 고객 API(/confirm, /return)로만 들어갈 수 있는 상태
CUSTOMER_ONLY_STATUSES = {CONFIRMED, RETURN_REQUESTED}

# 재고/쿠폰을 되돌리는 종료 상태
RESTORING_STATUSES = {CANCELED, RETURNED}

MAX_QUANTITY = 99
FREE_SHIPPING_THRESHOLD = 19800
SHIPPING_FEE = 3000


class DomainError(Exception):
    """도메인 규칙 위반.

    code 는 테스트에서 검증할 에러 코드, status_code 는 HTTP 응답 코드로 그대로 쓰인다.
    """
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def now() -> datetime:
    """현재 시각(UTC). 쿠폰 만료 비교와 상태 이력 시각에 쓴다."""
    return datetime.now(timezone.utc)


def _ts(dt: datetime | None = None) -> str:
    """DB 에 저장할 ISO 8601 문자열(초 단위)로 바꾼다. dt 를 안 주면 현재 시각."""
    return (dt or now()).isoformat(timespec="seconds")


# ---------- 상품 ----------

def list_products(conn: sqlite3.Connection) -> list[dict]:
    """전체 상품 목록 (품절·판매중지 상품 포함)."""
    return [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY id")]


def get_product(conn: sqlite3.Connection, product_id: int) -> dict:
    """상품 1개 조회. 없으면 PRODUCT_NOT_FOUND(404)."""
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not row:
        raise DomainError("PRODUCT_NOT_FOUND", f"상품을 찾을 수 없습니다: {product_id}", 404)
    return dict(row)


MAX_STOCK = 99_999
MAX_PRICE = 10_000_000
MAX_NAME_LENGTH = 50


def _validate_product_fields(name: str | None, price: int | None, stock: int | None, max_per_order: int | None) -> None:
    """판매자 상품 등록/수정 입력 검사 (R16). None 인 항목은 검사하지 않는다(수정 시 안 바꾸는 항목)."""
    if name is not None and not 1 <= len(name.strip()) <= MAX_NAME_LENGTH:
        raise DomainError("INVALID_PRODUCT", f"상품명은 1~{MAX_NAME_LENGTH}자여야 합니다.")
    if price is not None and not 1 <= price <= MAX_PRICE:
        raise DomainError("INVALID_PRODUCT", f"가격은 1~{MAX_PRICE:,}원이어야 합니다: {price}")
    if stock is not None and not 0 <= stock <= MAX_STOCK:
        raise DomainError("INVALID_PRODUCT", f"재고는 0~{MAX_STOCK:,}개여야 합니다: {stock}")
    if max_per_order is not None and not 1 <= max_per_order <= MAX_QUANTITY:
        raise DomainError("INVALID_PRODUCT", f"1회 구매 제한은 1~{MAX_QUANTITY}개여야 합니다: {max_per_order}")


def register_product(
    conn: sqlite3.Connection,
    name: str,
    price: int,
    stock: int,
    max_per_order: int | None = None,
    is_active: bool = True,
) -> dict:
    """판매자 상품 등록 (R16)."""
    _validate_product_fields(name, price, stock, max_per_order)
    with conn:
        cur = conn.execute(
            "INSERT INTO products (name, price, stock, max_per_order, is_active) VALUES (?, ?, ?, ?, ?)",
            (name.strip(), price, stock, max_per_order, int(is_active)),
        )
    return get_product(conn, cur.lastrowid)


def update_product(conn: sqlite3.Connection, product_id: int, changes: dict) -> dict:
    """판매자 상품 수정 (R16). changes 에 들어온 항목만 바꾼다. max_per_order=None 은 구매 제한 해제.

    가격을 바꿔도 이미 들어온 주문 금액은 그대로다 (주문 상품에 주문 당시 가격을 따로 저장하므로).
    """
    get_product(conn, product_id)
    allowed = {"name", "price", "stock", "max_per_order", "is_active"}
    unknown = set(changes) - allowed
    if unknown:
        raise DomainError("INVALID_PRODUCT", f"수정할 수 없는 항목입니다: {', '.join(sorted(unknown))}")
    _validate_product_fields(changes.get("name"), changes.get("price"), changes.get("stock"), changes.get("max_per_order"))
    if not changes:
        return get_product(conn, product_id)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    if "is_active" in changes:
        changes["is_active"] = int(changes["is_active"])
    columns = ", ".join(f"{column} = ?" for column in changes)
    with conn:
        conn.execute(f"UPDATE products SET {columns} WHERE id = ?", (*changes.values(), product_id))
    return get_product(conn, product_id)


def _check_orderable(product: dict, quantity: int) -> None:
    """상품을 quantity 개 주문/담기 할 수 있는지 검사한다 (R1~R5).

    검사 순서: 수량 범위 -> 판매중지 -> 품절 -> 재고 부족 -> 1회 구매 제한.
    """
    if not 1 <= quantity <= MAX_QUANTITY:
        raise DomainError("INVALID_QUANTITY", f"수량은 1~{MAX_QUANTITY}개만 가능합니다: {quantity}")
    if not product["is_active"]:
        raise DomainError("PRODUCT_INACTIVE", f"판매 중지된 상품입니다: {product['name']}")
    if product["stock"] == 0:
        raise DomainError("SOLD_OUT", f"품절된 상품입니다: {product['name']}", 409)
    if quantity > product["stock"]:
        raise DomainError(
            "INSUFFICIENT_STOCK",
            f"재고가 부족합니다: {product['name']} (요청 {quantity}, 재고 {product['stock']})",
            409,
        )
    if product["max_per_order"] is not None and quantity > product["max_per_order"]:
        raise DomainError(
            "PURCHASE_LIMIT_EXCEEDED",
            f"1회 최대 {product['max_per_order']}개까지 구매할 수 있습니다: {product['name']}",
        )


# ---------- 회원 / 쿠폰 ----------

def get_user(conn: sqlite3.Connection, user_id: int) -> dict:
    """회원 1명 조회. 없으면 USER_NOT_FOUND(404)."""
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise DomainError("USER_NOT_FOUND", f"회원을 찾을 수 없습니다: {user_id}", 404)
    return dict(row)


def create_user(conn: sqlite3.Connection, email: str, name: str, is_test: bool = False) -> dict:
    """회원 가입. 이메일이 중복이면 EMAIL_DUPLICATED(409).

    is_test=True 는 QA 도구가 만든 테스트 계정이라는 표시.
    """
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise DomainError("EMAIL_DUPLICATED", f"이미 가입된 이메일입니다: {email}", 409)
    with conn:
        cur = conn.execute(
            "INSERT INTO users (email, name, is_test, created_at) VALUES (?, ?, ?, ?)",
            (email, name, int(is_test), _ts()),
        )
    return get_user(conn, cur.lastrowid)


def login(conn: sqlite3.Connection, email: str) -> dict:
    """데모용 간이 로그인: 이메일만으로 회원을 찾는다 (비밀번호 없음). 없으면 USER_NOT_FOUND(404)."""
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        raise DomainError("USER_NOT_FOUND", f"가입되지 않은 이메일입니다: {email}", 404)
    return dict(row)


def list_coupons(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """회원이 가진 쿠폰 전체 (사용·만료 쿠폰 포함). used_order_id 가 있으면 이미 쓴 쿠폰."""
    get_user(conn, user_id)
    return [dict(r) for r in conn.execute("SELECT * FROM coupons WHERE user_id = ? ORDER BY id", (user_id,))]


def issue_coupon(
    conn: sqlite3.Connection,
    user_id: int,
    discount_type: str,
    value: int,
    min_order_amount: int = 0,
    max_discount: int | None = None,
    expires_in_days: int = 30,
) -> dict:
    """쿠폰 발급.

    FIXED 는 value 원 할인, PERCENT 는 value%(1~100) 할인.
    expires_in_days 가 음수면 이미 만료된 쿠폰이 만들어진다 (만료 쿠폰 테스트용).
    """
    get_user(conn, user_id)
    if discount_type not in ("FIXED", "PERCENT"):
        raise DomainError("INVALID_COUPON", f"지원하지 않는 쿠폰 타입입니다: {discount_type}")
    if value <= 0 or (discount_type == "PERCENT" and value > 100):
        raise DomainError("INVALID_COUPON", f"쿠폰 할인값이 올바르지 않습니다: {value}")
    code = f"QA-{secrets.token_hex(4).upper()}"
    expires_at = _ts(now() + timedelta(days=expires_in_days))
    with conn:
        cur = conn.execute(
            """INSERT INTO coupons (user_id, code, discount_type, value, min_order_amount, max_discount, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, code, discount_type, value, min_order_amount, max_discount, expires_at),
        )
    return dict(conn.execute("SELECT * FROM coupons WHERE id = ?", (cur.lastrowid,)).fetchone())


def calc_discount(coupon: dict, items_amount: int) -> int:
    """쿠폰 할인 금액 계산 (R9). 정률 쿠폰은 원 단위 버림 후 최대 할인 금액으로 자른다."""
    if coupon["discount_type"] == "FIXED":
        discount = coupon["value"]
    else:
        discount = items_amount * coupon["value"] // 100
        if coupon["max_discount"] is not None:
            discount = min(discount, coupon["max_discount"])
    # 할인은 상품 합계까지만 (배송비는 할인 대상 아님)
    return min(discount, items_amount)


def calc_shipping_fee(items_amount: int) -> int:
    """배송비 계산 (R7). 상품 합계가 19,800원 이상이면 0원, 미만이면 3,000원."""
    # 무료배송 기준은 쿠폰 할인 전 상품 합계
    return 0 if items_amount >= FREE_SHIPPING_THRESHOLD else SHIPPING_FEE


def _validate_coupon(conn: sqlite3.Connection, coupon_id: int, user_id: int, items_amount: int) -> dict:
    """이 주문에 쿠폰을 쓸 수 있는지 검사하고 쿠폰 정보를 돌려준다 (R8).

    검사 순서: 존재 -> 본인 쿠폰 -> 사용 여부 -> 만료 -> 쿠폰 최소주문금액.
    """
    row = conn.execute("SELECT * FROM coupons WHERE id = ?", (coupon_id,)).fetchone()
    if not row:
        raise DomainError("COUPON_NOT_FOUND", f"쿠폰을 찾을 수 없습니다: {coupon_id}", 404)
    coupon = dict(row)
    if coupon["user_id"] != user_id:
        raise DomainError("COUPON_NOT_OWNED", "본인 쿠폰만 사용할 수 있습니다.", 403)
    if coupon["used_order_id"] is not None:
        raise DomainError("COUPON_ALREADY_USED", "이미 사용한 쿠폰입니다.", 409)
    if datetime.fromisoformat(coupon["expires_at"]) <= now():
        raise DomainError("COUPON_EXPIRED", "만료된 쿠폰입니다.")
    if items_amount < coupon["min_order_amount"]:
        raise DomainError(
            "COUPON_MIN_ORDER_NOT_MET",
            f"쿠폰 최소주문금액({coupon['min_order_amount']}원)을 채우지 못했습니다.",
        )
    return coupon


# ---------- 장바구니 ----------

def get_cart(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """장바구니 목록. 가격은 담은 시점이 아니라 지금 상품 가격 기준."""
    get_user(conn, user_id)
    return [
        dict(r) for r in conn.execute(
            """SELECT c.product_id, p.name AS product_name, p.price AS unit_price, c.quantity
               FROM cart_items c JOIN products p ON p.id = c.product_id
               WHERE c.user_id = ? ORDER BY c.added_at, c.product_id""",
            (user_id,),
        )
    ]


def add_to_cart(conn: sqlite3.Connection, user_id: int, product_id: int, quantity: int) -> list[dict]:
    """장바구니 담기 (R15). 이미 담긴 상품이면 수량을 합친다."""
    get_user(conn, user_id)
    product = get_product(conn, product_id)
    # 추가하는 수량 자체도 검사한다. 합친 수량만 보면 0/음수를 담아도 통과해서 수량이 그대로거나 줄어든다
    if not 1 <= quantity <= MAX_QUANTITY:
        raise DomainError("INVALID_QUANTITY", f"수량은 1~{MAX_QUANTITY}개만 가능합니다: {quantity}")
    row = conn.execute(
        "SELECT quantity FROM cart_items WHERE user_id = ? AND product_id = ?", (user_id, product_id)
    ).fetchone()
    total = quantity + (row["quantity"] if row else 0)
    # 같은 상품을 다시 담으면 수량이 합쳐지고, 합친 수량 기준으로 재고/구매제한을 검사한다
    _check_orderable(product, total)
    with conn:
        conn.execute(
            """INSERT INTO cart_items (user_id, product_id, quantity, added_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (user_id, product_id) DO UPDATE SET quantity = excluded.quantity""",
            (user_id, product_id, total, _ts()),
        )
    return get_cart(conn, user_id)


def remove_from_cart(conn: sqlite3.Connection, user_id: int, product_id: int) -> list[dict]:
    """장바구니에서 상품을 뺀다. 담겨 있지 않은 상품이어도 에러 없이 현재 장바구니를 돌려준다."""
    get_user(conn, user_id)
    with conn:
        conn.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (user_id, product_id))
    return get_cart(conn, user_id)


# ---------- 주문 ----------

def get_order(conn: sqlite3.Connection, order_id: int) -> dict:
    """주문 상세: 주문 정보 + 주문 상품(items) + 상태 변경 이력(history)."""
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        raise DomainError("ORDER_NOT_FOUND", f"주문을 찾을 수 없습니다: {order_id}", 404)
    order = dict(row)
    order["items"] = [
        dict(r) for r in conn.execute(
            "SELECT product_id, product_name, unit_price, quantity FROM order_items WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
    ]
    order["history"] = [
        dict(r) for r in conn.execute(
            "SELECT from_status, to_status, actor, changed_at FROM order_status_history WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
    ]
    return order


def quote_order(
    conn: sqlite3.Connection,
    user_id: int,
    items: list[dict],
    coupon_id: int | None = None,
) -> dict:
    """주문서 금액 계산. 주문 생성과 같은 검사(R1~R5, R8)를 하지만 저장은 하지 않는다.

    쇼핑몰 화면이 배송비·할인·결제금액을 직접 계산하지 않고 이 결과를 그대로 보여준다.
    """
    if not items:
        raise DomainError("EMPTY_ORDER", "주문할 상품이 없습니다.")
    get_user(conn, user_id)

    # 같은 상품이 여러 줄로 오면 합친 수량 기준으로 검사
    quantities: dict[int, int] = {}
    for item in items:
        if not 1 <= item["quantity"] <= MAX_QUANTITY:
            raise DomainError("INVALID_QUANTITY", f"수량은 1~{MAX_QUANTITY}개만 가능합니다: {item['quantity']}")
        quantities[item["product_id"]] = quantities.get(item["product_id"], 0) + item["quantity"]

    lines = []
    items_amount = 0
    for product_id, quantity in quantities.items():
        product = get_product(conn, product_id)
        _check_orderable(product, quantity)
        lines.append({"product_id": product["id"], "product_name": product["name"],
                      "unit_price": product["price"], "quantity": quantity})
        items_amount += product["price"] * quantity

    discount = 0
    if coupon_id is not None:
        coupon = _validate_coupon(conn, coupon_id, user_id, items_amount)
        discount = calc_discount(coupon, items_amount)

    shipping_fee = calc_shipping_fee(items_amount)
    return {
        "items": lines,
        "items_amount": items_amount,
        "shipping_fee": shipping_fee,
        "discount_amount": discount,
        "total_amount": items_amount + shipping_fee - discount,
        "free_shipping_remaining": max(FREE_SHIPPING_THRESHOLD - items_amount, 0),
    }


def create_order(
    conn: sqlite3.Connection,
    user_id: int,
    items: list[dict],
    coupon_id: int | None = None,
    actor: str = "customer",
) -> dict:
    """주문 생성 = 결제 완료(모의 결제). 재고 차감과 쿠폰 사용이 같은 트랜잭션에서 처리된다."""
    quote = quote_order(conn, user_id, items, coupon_id)
    lines = [(i["product_id"], i["product_name"], i["unit_price"], i["quantity"]) for i in quote["items"]]
    items_amount, shipping_fee = quote["items_amount"], quote["shipping_fee"]
    discount, total = quote["discount_amount"], quote["total_amount"]
    ts = _ts()
    with conn:
        for product_id, _, _, quantity in lines:
            # 조회 시점과 차감 시점 사이에 재고가 줄었을 수 있어서 조건부 UPDATE 로 초과 판매를 막는다
            cur = conn.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                (quantity, product_id, quantity),
            )
            if cur.rowcount == 0:
                raise DomainError("INSUFFICIENT_STOCK", f"재고가 부족합니다: 상품 {product_id}", 409)
        cur = conn.execute(
            """INSERT INTO orders (user_id, status, items_amount, shipping_fee, discount_amount,
                                   total_amount, coupon_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, PAID, items_amount, shipping_fee, discount, total, coupon_id, ts, ts),
        )
        order_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO order_items (order_id, product_id, product_name, unit_price, quantity) VALUES (?, ?, ?, ?, ?)",
            [(order_id, *line) for line in lines],
        )
        conn.execute(
            "INSERT INTO order_status_history (order_id, from_status, to_status, actor, changed_at) "
            "VALUES (?, NULL, ?, ?, ?)",
            (order_id, PAID, actor, ts),
        )
        if coupon_id is not None:
            # 검사(_validate_coupon)와 사용 처리 사이에 같은 쿠폰으로 다른 주문이 끼어들 수 있어서
            # "아직 안 쓴 쿠폰일 때만" 조건부로 표시한다. 0건이면 트랜잭션 전체(재고 차감 포함)를 되돌린다 (S7)
            cur = conn.execute(
                "UPDATE coupons SET used_order_id = ? WHERE id = ? AND used_order_id IS NULL",
                (order_id, coupon_id),
            )
            if cur.rowcount == 0:
                raise DomainError("COUPON_ALREADY_USED", "이미 사용한 쿠폰입니다.", 409)
    return get_order(conn, order_id)


def list_user_orders(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    """고객의 주문내역 (최신순)."""
    get_user(conn, user_id)
    ids = conn.execute("SELECT id FROM orders WHERE user_id = ? ORDER BY id DESC", (user_id,))
    return [get_order(conn, row["id"]) for row in ids]


def list_orders(conn: sqlite3.Connection, status: str | None = None, limit: int = 100) -> list[dict]:
    """전체 주문 목록 (최신순). status 를 주면 그 상태만. 판매자 어드민·QA 도구 주문 표에서 쓴다."""
    if status is not None and status not in STATUSES:
        raise DomainError("INVALID_STATUS", f"존재하지 않는 상태입니다: {status}")
    query, params = "SELECT id FROM orders", []
    if status is not None:
        query += " WHERE status = ?"
        params.append(status)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [get_order(conn, row["id"]) for row in conn.execute(query, params)]


def count_orders_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    """상태별 주문 수. 판매자 어드민 상태 탭의 숫자."""
    counts = {status: 0 for status in STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM orders GROUP BY status"):
        counts[row["status"]] = row["n"]
    return counts


def checkout_cart(conn: sqlite3.Connection, user_id: int, coupon_id: int | None = None) -> dict:
    """장바구니 전체를 한 주문으로 결제하고 장바구니를 비운다.

    주문 생성이 실패하면(품절 등) 장바구니는 그대로 남는다.
    """
    cart = get_cart(conn, user_id)
    if not cart:
        raise DomainError("EMPTY_CART", "장바구니가 비어 있습니다.")
    order = create_order(conn, user_id, [{"product_id": c["product_id"], "quantity": c["quantity"]} for c in cart],
                         coupon_id)
    with conn:
        conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user_id,))
    return order


def change_status(
    conn: sqlite3.Connection,
    order_id: int,
    to_status: str,
    actor: str,
    reason: str | None = None,
) -> dict:
    """주문 상태를 한 단계 바꾼다 (R12).

    ALLOWED_TRANSITIONS 에 없는 이동이면 INVALID_STATUS_TRANSITION(409).
    CANCELED / RETURNED 로 바뀌면 재고와 쿠폰을 되돌린다 (R11).
    """
    if to_status not in STATUSES:
        raise DomainError("INVALID_STATUS", f"존재하지 않는 상태입니다: {to_status}")
    order = get_order(conn, order_id)
    from_status = order["status"]
    if to_status not in ALLOWED_TRANSITIONS[from_status]:
        raise DomainError(
            "INVALID_STATUS_TRANSITION",
            f"{from_status} -> {to_status} 로 변경할 수 없습니다.",
            409,
        )
    ts = _ts()
    with conn:
        # 상태를 읽은 뒤 바꾸기 전에 다른 요청이 먼저 바꿨을 수 있어서 "읽은 상태 그대로일 때만" 바꾼다.
        # 조건이 없으면 동시 취소 N건이 전부 성공해 재고·쿠폰이 N번 복구된다 (S22)
        cur = conn.execute(
            "UPDATE orders SET status = ?, updated_at = ?, cancel_reason = COALESCE(?, cancel_reason) "
            "WHERE id = ? AND status = ?",
            (to_status, ts, reason, order_id, from_status),
        )
        if cur.rowcount == 0:
            raise DomainError(
                "INVALID_STATUS_TRANSITION",
                f"다른 요청이 먼저 주문 상태를 바꿨습니다({from_status} -> ?). 다시 조회해 주세요.",
                409,
            )
        conn.execute(
            "INSERT INTO order_status_history (order_id, from_status, to_status, actor, changed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, from_status, to_status, actor, ts),
        )
        if to_status in RESTORING_STATUSES:
            # 취소/반품완료 시 재고와 쿠폰을 되돌린다
            conn.executemany(
                "UPDATE products SET stock = stock + ? WHERE id = ?",
                [(i["quantity"], i["product_id"]) for i in order["items"]],
            )
            conn.execute("UPDATE coupons SET used_order_id = NULL WHERE used_order_id = ?", (order_id,))
    return get_order(conn, order_id)


def change_status_by_staff(
    conn: sqlite3.Connection,
    order_id: int,
    to_status: str,
    actor: str,
    reason: str | None = None,
) -> dict:
    """판매자/택배사 상태 변경. 구매확정·반품요청은 고객만 할 수 있어서 403 STATUS_NOT_ALLOWED_FOR_ACTOR."""
    if to_status in CUSTOMER_ONLY_STATUSES:
        raise DomainError(
            "STATUS_NOT_ALLOWED_FOR_ACTOR",
            f"{to_status} 는 고객만 바꿀 수 있습니다 (요청 주체: {actor}).",
            403,
        )
    return change_status(conn, order_id, to_status, actor, reason)


def cancel_by_customer(conn: sqlite3.Connection, order_id: int, reason: str | None = None) -> dict:
    """고객 취소 (R13). 배송 시작 전(PAID / PREPARING)에만 가능."""
    order = get_order(conn, order_id)
    if order["status"] not in (PAID, PREPARING):
        raise DomainError(
            "CANCEL_NOT_ALLOWED",
            f"배송이 시작된 주문은 취소할 수 없습니다. 반품을 요청하세요(현재 {order['status']}).",
            409,
        )
    return change_status(conn, order_id, CANCELED, "customer", reason or "고객 취소")


def request_return(conn: sqlite3.Connection, order_id: int, reason: str | None = None) -> dict:
    """고객 반품 요청 (R14). DELIVERED 에서만 가능. 반품완료(RETURNED)는 판매자가 처리한다."""
    order = get_order(conn, order_id)
    if order["status"] != DELIVERED:
        raise DomainError(
            "RETURN_NOT_ALLOWED",
            f"배송완료 상태에서만 반품을 요청할 수 있습니다(현재 {order['status']}).",
            409,
        )
    return change_status(conn, order_id, RETURN_REQUESTED, "customer", reason or "고객 반품 요청")


def confirm_purchase(conn: sqlite3.Connection, order_id: int) -> dict:
    """고객 구매확정. DELIVERED 에서만 가능하고, 확정 후에는 반품할 수 없다."""
    return change_status(conn, order_id, CONFIRMED, "customer")


def find_path(current: str, target: str) -> list[str] | None:
    """허용된 전이만으로 current -> target 까지 가는 가장 짧은 경로 (current 제외). 갈 수 없으면 None."""
    queue = deque([(current, [])])
    seen = {current}
    while queue:
        status, path = queue.popleft()
        if status == target:
            return path
        for nxt in sorted(ALLOWED_TRANSITIONS[status]):
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, path + [nxt]))
    return None


def advance_to(conn: sqlite3.Connection, order_id: int, target: str, actor: str = "qa-tool") -> dict:
    """목표 상태까지 허용된 전이를 한 단계씩 밟는다. DB 값을 직접 덮어쓰지 않으므로 이력과 재고/쿠폰 처리가 실제 흐름과 같다."""
    if target not in STATUSES:
        raise DomainError("INVALID_STATUS", f"존재하지 않는 상태입니다: {target}")
    order = get_order(conn, order_id)
    path = find_path(order["status"], target)
    if path is None:
        raise DomainError(
            "INVALID_STATUS_TRANSITION",
            f"{order['status']} 에서 {target} 로 갈 수 없습니다.",
            409,
        )
    for status in path:
        order = change_status(conn, order_id, status, actor)
    return order
