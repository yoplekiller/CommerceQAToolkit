"""보안 점검용 픽스처.

경쟁 상태(동시 요청) 시나리오는 TestClient로는 진짜 동시 실행이 안 되므로
uvicorn을 별도 프로세스로 띄워 실제 HTTP 요청을 동시에 보낸다.
"""
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests.api.conftest import shop, user  # noqa: F401  (서비스 API 헬퍼 재사용)

ROOT = Path(__file__).resolve().parents[2]
QA_HEADERS = {"X-QA-Token": "local-qa-token"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(tmp_path):
    """임시 DB로 uvicorn을 띄우고 base_url을 돌려준다. 테스트가 끝나면 종료."""
    port = _free_port()
    env = {**os.environ, "DB_PATH": str(tmp_path / "live.db"), "AUTO_SEED": "true"}
    env.pop("QA_TOKEN", None)
    env.pop("DEMO_MODE", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--log-level", "warning"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/products", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("uvicorn 기동 실패: " + proc.stderr.read().decode(errors="replace"))
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def fire_together(n: int, send):
    """send(client) 를 n개 스레드에서 '동시에' 실행하고 응답 목록을 돌려준다.

    Barrier로 모든 스레드가 준비된 뒤 한꺼번에 출발시킨다.
    """
    barrier = threading.Barrier(n)

    def run(_):
        with httpx.Client(timeout=30) as c:
            barrier.wait()
            return send(c)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(run, range(n)))
