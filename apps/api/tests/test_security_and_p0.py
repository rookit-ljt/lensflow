import base64
import uuid
from types import SimpleNamespace

import httpx
import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient

from app.config import Settings, get_settings, validate_production_safety
from app.credits_service import freeze_credits, refund_credits, settle_credits
from app.database import SessionLocal
from app.db_models import Generation, User
from app.main import app


def test_cors_blocks_arbitrary_third_party_origins() -> None:
    with TestClient(app) as client:
        evil = client.options(
            "/health",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        allowed = client.options(
            "/health",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert "access-control-allow-origin" not in evil.headers
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert allowed.headers.get("access-control-allow-credentials") == "true"


def test_validate_production_safety_enforces_secure_defaults() -> None:
    with pytest.raises(RuntimeError, match="AUTH_REQUIRED"):
        validate_production_safety(
            Settings(_env_file=None, environment="production", auth_required=False)
        )

    with pytest.raises(RuntimeError, match="RUNTIME_SETTINGS_ENABLED"):
        validate_production_safety(
            Settings(
                _env_file=None,
                environment="production",
                auth_required=True,
                runtime_settings_enabled=True,
            )
        )

    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        validate_production_safety(
            Settings(
                _env_file=None,
                environment="production",
                auth_required=True,
                runtime_settings_enabled=False,
                cors_origins=["*"],
            )
        )

    validate_production_safety(
        Settings(
            _env_file=None,
            environment="production",
            auth_required=True,
            runtime_settings_enabled=False,
            cors_origins=["https://studio.example.com"],
        )
    )


def test_download_blocks_private_loopback_and_metadata_urls() -> None:
    with authenticated_client() as client:
        project = client.post("/api/projects", json={"name": "SSRF 测试"}).json()
        shot = client.post(
            f"/api/projects/{project['id']}/shots",
            json={"sequence_number": 1, "title": "SSRF 镜头"},
        ).json()
        generation = client.post(
            f"/api/shots/{shot['id']}/generations",
            json={"provider": "mock", "kind": "image", "prompt": "测试"},
        ).json()

        for dangerous_url in (
            "http://127.0.0.1:8000/health",
            "http://localhost:8000/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal.png",
        ):
            with SessionLocal() as session:
                record = session.get(Generation, uuid.UUID(generation["id"]))
                assert record is not None
                record.output_url = dangerous_url
                session.commit()

            resp = client.get(f"/api/generations/{generation['id']}/download")
            assert resp.status_code == 502, dangerous_url


def test_download_blocks_redirect_to_private_host(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.routers.generations.socket.getaddrinfo",
        lambda host, port, type=None: [
            (2, 1, 6, "", ("93.184.216.34", 80))
            if host == "cdn.example.com"
            else (2, 1, 6, "", ("127.0.0.1", 80))
        ],
    )

    async def fake_send(self, request, stream=False):
        return httpx.Response(
            status_code=302,
            headers={"location": "http://127.0.0.1/secret"},
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    with authenticated_client() as client:
        project = client.post("/api/projects", json={"name": "SSRF 重定向"}).json()
        shot = client.post(
            f"/api/projects/{project['id']}/shots",
            json={"sequence_number": 1, "title": "镜头"},
        ).json()
        generation = client.post(
            f"/api/shots/{shot['id']}/generations",
            json={"provider": "mock", "kind": "image", "prompt": "测试"},
        ).json()
        with SessionLocal() as session:
            record = session.get(Generation, uuid.UUID(generation["id"]))
            assert record is not None
            record.output_url = "https://cdn.example.com/image.png"
            session.commit()

        resp = client.get(f"/api/generations/{generation['id']}/download")
        assert resp.status_code == 502


def test_upload_response_uses_private_cache_control(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "upload_directory", str(tmp_path))
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )
    with authenticated_client() as client:
        uploaded = client.post(
            "/api/uploads?filename=private-check.png",
            content=png,
            headers={"Content-Type": "image/png"},
        )
        assert uploaded.status_code == 201
        read = client.get(uploaded.json()["url"])

    assert read.status_code == 200
    assert read.headers.get("cache-control", "").startswith("private")


def test_credit_idempotency_and_mutual_exclusion() -> None:
    with authenticated_client() as client:
        me = client.get("/api/auth/me").json()
        user_id = uuid.UUID(me["id"])

        with SessionLocal() as session:
            user = session.get(User, user_id)
            assert user is not None
            assert freeze_credits(session, user, 10, "image_generation", "op-1", "首次冻结")
            assert freeze_credits(session, user, 10, "image_generation", "op-1", "重复冻结")
            session.commit()

        wallet = client.get("/api/credits/wallet").json()
        assert wallet["balance"] == 90
        assert wallet["frozen"] == 10

        with SessionLocal() as session:
            assert settle_credits(session, user_id, 10, "image_generation", "op-1", "结算")
            assert refund_credits(session, user_id, 10, "image_generation", "op-1", "结算后误退") is False
            session.commit()

        wallet = client.get("/api/credits/wallet").json()
        assert wallet["balance"] == 90
        assert wallet["frozen"] == 0
        assert wallet["total_spent"] == 10

        with SessionLocal() as session:
            user = session.get(User, user_id)
            assert user is not None
            assert freeze_credits(session, user, 15, "image_generation", "op-2", "二次冻结")
            assert refund_credits(session, user_id, 15, "image_generation", "op-2", "首次退还")
            assert refund_credits(session, user_id, 15, "image_generation", "op-2", "重复退还")
            assert settle_credits(session, user_id, 15, "image_generation", "op-2", "退还后误扣") is False
            session.commit()

        wallet = client.get("/api/credits/wallet").json()
        assert wallet["balance"] == 90
        assert wallet["frozen"] == 0
        assert wallet["total_spent"] == 10


def test_generation_rejects_invalid_count_parameter() -> None:
    with authenticated_client() as client:
        project = client.post("/api/projects", json={"name": "参数校验"}).json()
        shot = client.post(
            f"/api/projects/{project['id']}/shots",
            json={"sequence_number": 1, "title": "镜头"},
        ).json()

        for bad_count in (-1, 0, 99, "bad"):
            res = client.post(
                f"/api/shots/{shot['id']}/generations",
                json={"provider": "mock", "kind": "image", "prompt": "测试", "parameters": {"count": bad_count}},
            )
            assert res.status_code == 422


def test_agent_run_credits_do_not_leak_on_interrupt_or_cancel(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "agent_provider", "qwen")
    monkeypatch.setattr("app.routers.agent.settings.agent_provider", "qwen")

    with authenticated_client() as client:
        project = client.post("/api/projects", json={"name": "Agent 积分测试"}).json()
        shot = client.post(
            f"/api/projects/{project['id']}/shots",
            json={"sequence_number": 1, "title": "镜头"},
        ).json()
        thread = client.post(
            f"/api/projects/{project['id']}/agent/threads",
            json={"title": "积分核对"},
        ).json()

        # 1. Interrupt (WAITING_USER) must settle the frozen credit rather than leaving it frozen.
        created = client.post(
            f"/api/agent/threads/{thread['id']}/runs",
            json={
                "message": "为当前镜头生成角色及场景设计",
                "context": {"project_id": project["id"], "shot_id": shot["id"]},
            },
        )
        assert created.status_code == 201
        wallet = client.get("/api/credits/wallet").json()
        assert wallet["balance"] == 99
        assert wallet["frozen"] == 0
        assert wallet["total_spent"] == 1

        # Cancel the waiting run so we can start a fresh run, and verify it doesn't refund an already-settled credit.
        assert client.post(f"/api/agent/runs/{created.json()['id']}/cancel").status_code == 202
        wallet = client.get("/api/credits/wallet").json()
        assert wallet["balance"] == 99
        assert wallet["frozen"] == 0

        # 2. Cancelling a THINKING run before completion must refund the frozen credit.
        monkeypatch.setattr("app.routers.agent._get_execute_agent_run", lambda: (lambda _run_id: None))
        thinking_run = client.post(
            f"/api/agent/threads/{thread['id']}/runs",
            json={
                "message": "帮我想一下镜头构图",
                "context": {"project_id": project["id"], "shot_id": shot["id"]},
            },
        )
        assert thinking_run.status_code == 201
        wallet_while_thinking = client.get("/api/credits/wallet").json()
        assert wallet_while_thinking["balance"] == 98
        assert wallet_while_thinking["frozen"] == 1

        assert client.post(f"/api/agent/runs/{thinking_run.json()['id']}/cancel").status_code == 202
        wallet_after_cancel = client.get("/api/credits/wallet").json()
        assert wallet_after_cancel["balance"] == 99
        assert wallet_after_cancel["frozen"] == 0


def test_multiple_nodes_in_same_shot_can_queue_concurrently(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "celery_task_always_eager", False)
    monkeypatch.setattr("app.routers.generations.settings.celery_task_always_eager", False)
    monkeypatch.setattr(
        "app.routers.generations.generate_shot.delay",
        lambda gen_id: SimpleNamespace(id=f"celery-{gen_id}"),
    )

    with authenticated_client() as client:
        project = client.post("/api/projects", json={"name": "多节点并发"}).json()
        shot = client.post(
            f"/api/projects/{project['id']}/shots",
            json={"sequence_number": 1, "title": "双生图节点"},
        ).json()
        node_a = str(uuid.uuid4())
        node_b = str(uuid.uuid4())

        first = client.post(
            f"/api/shots/{shot['id']}/generations",
            json={"provider": "mock", "kind": "image", "node_id": node_a, "prompt": "角色"},
        )
        second = client.post(
            f"/api/shots/{shot['id']}/generations",
            json={"provider": "mock", "kind": "image", "node_id": node_b, "prompt": "场景"},
        )
        duplicate_same_node = client.post(
            f"/api/shots/{shot['id']}/generations",
            json={"provider": "mock", "kind": "image", "node_id": node_a, "prompt": "重复提交"},
        )

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["status"] == "queued"
    assert second.json()["status"] == "queued"
    assert duplicate_same_node.status_code == 409


def test_rate_limiting_protects_auth_and_redeem_endpoints() -> None:
    with TestClient(app) as client:
        for i in range(5):
            resp = client.post(
                "/api/auth/register",
                json={
                    "email": f"rl-{i}-{uuid.uuid4().hex}@example.com",
                    "password": "correct-horse-battery-staple",
                    "display_name": f"限流用户{i}",
                },
            )
            assert resp.status_code == 201

        blocked_register = client.post(
            "/api/auth/register",
            json={
                "email": f"rl-blocked-{uuid.uuid4().hex}@example.com",
                "password": "correct-horse-battery-staple",
                "display_name": "超限用户",
            },
        )
        assert blocked_register.status_code == 429
        assert "retry-after" in {k.lower() for k in blocked_register.headers}

        for _ in range(10):
            login_resp = client.post(
                "/api/auth/login",
                json={"email": "nobody@example.com", "password": "wrong-password"},
            )
            assert login_resp.status_code == 401

        blocked_login = client.post(
            "/api/auth/login",
            json={"email": "nobody@example.com", "password": "wrong-password"},
        )
        assert blocked_login.status_code == 429

        for _ in range(10):
            redeem_resp = client.post("/api/credits/redeem", json={"code": "LENS-XXXX-YYYY"})
            assert redeem_resp.status_code == 404

        blocked_redeem = client.post("/api/credits/redeem", json={"code": "LENS-XXXX-YYYY"})
        assert blocked_redeem.status_code == 429
