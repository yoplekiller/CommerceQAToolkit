# 2026-11-15 CI 통과 후 배포 + 배포 확인 (deploy gate)

## 무엇을 / 왜

- 문제: Render Auto-Deploy 가 동작하지 않아(Events 비어있음) push 할 때마다 Manual Deploy 를 눌러야 했다. 또 Auto-Deploy 는 **테스트 결과와 무관하게** 배포하므로, CI 가 빨강이어도 데모가 깨진 코드로 바뀔 수 있다.
- 해결: GitHub Actions 에 `deploy` 잡 추가.

```
push(main) → api 테스트 ─┐
             e2e 테스트 ─┴→ deploy: Deploy Hook 호출 → /version 폴링(커밋 일치?) → 스모크(/products /shop /admin / /config)
```

| 변경 | 내용 |
|---|---|
| `app/main.py` | `GET /version` → `{"commit", "app_version"}`. Render 가 넣는 `RENDER_GIT_COMMIT` 사용, 로컬은 `local` |
| `scripts/wait_for_deploy.py` | 기대 커밋이 뜰 때까지 15초 간격 폴링(최대 900초) → 스모크. 실패 시 exit 1 |
| `.github/workflows/tests.yml` | `deploy` 잡: `needs: [api, e2e]`, main push 만. `RENDER_DEPLOY_HOOK` 시크릿 없으면 건너뛰고 Summary 에 안내 |
| `tests/api/test_version.py` | `/version` 테스트 2건 |

## 확인

- 로컬 서버(`GIT_COMMIT=abc1234`)에 스크립트 → 커밋 일치 + 스모크 5개 OK, exit 0
- 라이브(아직 `/version` 없음)에 가짜 커밋 → 시간 초과, exit 1 (실패를 실패로 잡는지)
- pytest (e2e 제외) 233 통과

## 사용자 설정 (1회)

1. Render 서비스 → Settings → **Deploy Hook** URL 복사
2. GitHub 레포 → Settings → Secrets and variables → Actions → `RENDER_DEPLOY_HOOK` 으로 저장
3. (권장) Render Settings → Auto-Deploy **Off** — 켜져 있으면 테스트 전에 배포될 수 있고 이중 배포가 된다

## 면접 예상 질문

- **Deploy Hook 이 200 을 줬으면 배포된 것 아닌가?** → Hook 은 "요청 접수"만 의미. 빌드 실패나 옛 인스턴스가 계속 떠 있는 경우를 못 잡는다. 그래서 서버에 직접 커밋을 물어보고(`/version`) 비교한다.
- **왜 헬스체크(`/products` 200)만으로 안 되나?** → 옛 버전도 200 을 준다. "살아있다"와 "새 버전이다"는 다른 질문.
- **`/version` 기본값이 왜 빈 문자열이 아니라 `local`?** → `startswith("")` 는 항상 참이라 비교가 우연히 통과할 수 있다.
- **시크릿이 없을 때 실패시키지 않고 건너뛰는 이유?** → 포크 PR · 다른 사람 클론에서도 CI 가 초록이어야 한다. 대신 Summary 에 "배포 안 됨"을 남겨 조용히 넘어가지 않게 했다.
- **한계** → 무료 Render 는 콜드스타트가 길어 최대 15분 대기. 배포 후 롤백 자동화는 없음(Render 대시보드에서 이전 배포로 수동 롤백).
