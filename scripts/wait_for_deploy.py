"""배포 확인: 서버의 /version 이 기대한 커밋이 될 때까지 기다린 뒤, 주요 화면/API 스모크 체크.

사용: python scripts/wait_for_deploy.py https://commerce-qa-toolkit.onrender.com <커밋SHA> [--timeout 900]

Deploy Hook 은 '배포 요청 접수'까지만 알려준다. 빌드 실패 · 옛 버전이 계속 떠 있는 경우를 잡으려면
실제 서버에 물어봐야 한다 → 커밋이 바뀔 때까지 폴링하고, 바뀌면 화면/핵심 API 가 200 인지 본다.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

SMOKE_PATHS = ["/products", "/shop", "/admin", "/", "/config"]


def get(url: str, timeout: float = 30) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return 0, b""  # 무료 플랜은 깨어나는 동안 연결 자체가 안 될 수 있다


def wait_for_commit(base: str, expected: str, timeout: int, interval: int = 15) -> str | None:
    """/version 의 commit 이 expected 로 시작할 때까지 기다린다. 성공하면 commit, 시간 초과면 None."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, body = get(f"{base}/version")
        if status == 200:
            last = json.loads(body).get("commit", "")
            if last and (last.startswith(expected) or expected.startswith(last)):
                return last
        print(f"  대기 중… status={status} 현재 commit={last}", flush=True)
        time.sleep(interval)
    print(f"시간 초과: {timeout}초 안에 {expected[:7]} 가 뜨지 않음 (마지막 commit={last})")
    return None


def smoke(base: str) -> list[str]:
    """주요 경로가 200 인지 확인하고, 실패한 경로 목록을 돌려준다."""
    failed = []
    for path in SMOKE_PATHS:
        status, _ = get(f"{base}{path}")
        print(f"  {'OK ' if status == 200 else 'FAIL'} {status} {path}")
        if status != 200:
            failed.append(path)
    return failed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("base_url")
    parser.add_argument("commit")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    print(f"배포 대기: {base} 에 {args.commit[:7]} 가 뜰 때까지 (최대 {args.timeout}초)")
    if not wait_for_commit(base, args.commit, args.timeout):
        return 1
    print("커밋 확인 완료. 스모크 체크:")
    failed = smoke(base)
    if failed:
        print(f"스모크 실패: {failed}")
        return 1
    print("배포 확인 완료")
    return 0


if __name__ == "__main__":
    sys.exit(main())
