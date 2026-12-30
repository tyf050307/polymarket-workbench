from fastapi.testclient import TestClient

from app.main import create_app
from app.services.market import MarketService
from app.services.translation import TranslationService


def test_translate_markets_returns_official_and_model_stats(settings, monkeypatch):
    # 全部网络边界替换为固定结果；请求仍通过真实路由、鉴权和数据库。
    monkeypatch.setattr(MarketService, "backfill_official_zh", lambda self, **kw: {"updated": 2})
    monkeypatch.setattr(TranslationService, "translate_pending", lambda self, **kw: {"translated": 1})
    with TestClient(create_app(settings=settings), raise_server_exceptions=False) as client:
        response = client.post("/api/markets/translate", headers={"X-Access-Token": "test-token"})
    assert response.status_code == 200, response.json()
    assert response.json()["data"] == {"translated": 1, "official_zh": {"updated": 2}}
