"""시간 표시 변환. 저장·API 는 UTC 그대로 두고, 사람이 보는 출력(Slack · CLI)만 한국 시간으로 바꾼다.

웹 화면은 app/static/common.js 의 kst() 가 같은 일을 한다.
"""
from datetime import datetime, timedelta, timezone

# 한국은 서머타임이 없어 +9시간 고정. zoneinfo 는 Windows 에서 tzdata 설치가 필요해 쓰지 않는다.
KST = timezone(timedelta(hours=9))


def to_kst(iso: str) -> str:
    """'2026-12-28T15:00:11+00:00' → '2026-12-29 00:00:11'"""
    return datetime.fromisoformat(iso).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
