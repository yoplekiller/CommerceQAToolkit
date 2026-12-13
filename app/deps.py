import os

from fastapi import Header, HTTPException, Request
from app.db import connect


def get_conn(request: Request):
    """요청마다 DB 연결을 하나 열고, 응답이 끝나면 닫는다 (FastAPI 의존성)."""
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_admin_token() -> str:
    """판매자/택배사 API 토큰. 운영에선 ADMIN_TOKEN 환경변수로 반드시 바꾼다 (기본값은 로컬·테스트용)."""
    return os.getenv("ADMIN_TOKEN", "local-admin-token")


def require_admin_access(x_admin_token: str | None = Header(default=None)):
    """판매자 어드민·상태 변경 API 접근 검사 (보안 S2). 토큰이 없거나 틀리면 401.

    고객 API(주문·취소·반품·구매확정)는 대상이 아니다. 역할별 로그인(판매자/택배사 구분, S3)은 범위 밖.
    """
    if x_admin_token != get_admin_token():
        raise HTTPException(status_code=401, detail="판매자 토큰(X-Admin-Token)이 올바르지 않습니다.")
