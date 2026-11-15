"""/version: 배포 후 CI 가 '올린 커밋이 실제로 떴는지' 확인하는 엔드포인트."""


def test_version_reports_render_commit(client, monkeypatch):
    """Render 가 넣어주는 RENDER_GIT_COMMIT 을 그대로 돌려준다."""
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc1234def")
    body = client.get("/version").json()
    assert body["commit"] == "abc1234def"
    assert body["app_version"]


def test_version_falls_back_to_local(client, monkeypatch):
    """배포 환경이 아니면 'local' — 커밋 비교가 우연히 통과하지 않게 빈 값 대신 고정 문자열."""
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    assert client.get("/version").json()["commit"] == "local"
