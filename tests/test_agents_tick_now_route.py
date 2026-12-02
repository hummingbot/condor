"""POST /agents/{slug}/strategies/{sslug}/tick-now (implementation 01).

Same ownership rule as pause/resume: only the caller's own running engines are
rung, and the engine's own limits decide what happens.
"""

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from condor.agents import engine as engine_module
from condor.web.auth import get_current_user
from condor.web.models import WebUser
from condor.web.routes import agents as routes

OWNER = WebUser(id=111, username="a", first_name="A", role="user")
OTHER = WebUser(id=222, username="b", first_name="B", role="user")


class FakeEngine:
    def __init__(self, agent_id: str, user_id: int, answer: str = "accepted"):
        self.agent_id = agent_id
        self.user_id = user_id
        self.is_running = True
        self.answer = answer
        self.rung: list[str] = []

    def request_early_tick(self, reason: str) -> str:
        self.rung.append(reason)
        return self.answer


class FakeConfigManager:
    def is_admin(self, user_id):
        return False


@pytest.fixture
def engine(monkeypatch) -> FakeEngine:
    eng = FakeEngine("brigado.scalp_3", OWNER.id)
    monkeypatch.setattr(
        "config_manager.get_config_manager", lambda: FakeConfigManager()
    )
    monkeypatch.setattr(
        engine_module, "get_engine", lambda aid: eng if aid == eng.agent_id else None
    )
    monkeypatch.setattr(routes, "_get_engines_for", lambda slug, sslug: [eng])
    return eng


def _post(user: WebUser, agent_id: str | None = None):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    url = "/agents/brigado/strategies/scalp/tick-now"
    if agent_id:
        url += f"?agent_id={agent_id}"
    return TestClient(app).post(url)


def test_the_owner_rings_their_running_loop(engine):
    res = _post(OWNER)

    assert res.status_code == 200
    assert res.json() == {"results": {"brigado.scalp_3": "accepted"}}
    assert engine.rung == [routes.TICK_NOW_REASON]


def test_the_engines_answer_is_passed_back(engine):
    engine.answer = "paused"

    assert _post(OWNER).json() == {"results": {"brigado.scalp_3": "paused"}}


def test_another_users_loop_is_never_rung(engine):
    assert _post(OTHER, engine.agent_id).status_code == 403
    assert _post(OTHER).status_code == 404
    assert engine.rung == []


def test_nothing_running_is_a_404(engine):
    engine.is_running = False

    assert _post(OWNER).status_code == 404
    assert engine.rung == []
