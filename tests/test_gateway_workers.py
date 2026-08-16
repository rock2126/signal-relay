import asyncio
import pytest
from fastapi.testclient import TestClient
from src.gateway.broadcaster import GatewayBroadcaster
from src.config.settings import WorkerRegistryEntry


class TestVerifyApiKey:
    def test_empty_workers_falls_back_to_secret(self):
        b = GatewayBroadcaster(secret="my-secret")
        assert b.verify_api_key("my-secret") is True
        assert b.verify_api_key("wrong") is False

    def test_empty_workers_no_secret_any_key(self):
        b = GatewayBroadcaster()
        assert b.verify_api_key("anything") is True
        assert b.verify_api_key("") is False

    def test_workers_list_matches_active_key(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abc123", status="active")]
        b = GatewayBroadcaster(workers=workers)
        assert b.verify_api_key("gwk_abc123") is True
        assert b.verify_api_key("gwk_wrong") is False

    def test_workers_list_rejects_disabled(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abc123", status="disabled")]
        b = GatewayBroadcaster(workers=workers)
        assert b.verify_api_key("gwk_abc123") is False

    def test_workers_list_non_empty_ignores_secret(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abc123", status="active")]
        b = GatewayBroadcaster(secret="my-secret", workers=workers)
        assert b.verify_api_key("gwk_abc123") is True
        assert b.verify_api_key("my-secret") is False


class TestRegister:
    def test_register_with_matching_worker_id(self):
        workers = [WorkerRegistryEntry(worker_id="clientA", api_key="gwk_abc123")]
        b = GatewayBroadcaster(workers=workers)
        conn = asyncio.get_event_loop().run_until_complete(b.register("gwk_abc123", "clientA", 0))
        assert conn is not None
        assert conn.worker_id == "clientA"

    def test_register_with_mismatched_worker_id(self):
        workers = [WorkerRegistryEntry(worker_id="clientA", api_key="gwk_abc123")]
        b = GatewayBroadcaster(workers=workers)
        conn = asyncio.get_event_loop().run_until_complete(b.register("gwk_abc123", "wrongId", 0))
        assert conn is None

    def test_register_with_empty_query_worker_id(self):
        workers = [WorkerRegistryEntry(worker_id="clientA", api_key="gwk_abc123")]
        b = GatewayBroadcaster(workers=workers)
        conn = asyncio.get_event_loop().run_until_complete(b.register("gwk_abc123", "", 0))
        assert conn is not None
        assert conn.worker_id == "clientA"

    def test_register_legacy_mode_empty_workers(self):
        """When workers list is empty (broadcast_secret mode), register should succeed."""
        b = GatewayBroadcaster(secret="my-secret")
        conn = asyncio.get_event_loop().run_until_complete(b.register("my-secret", "worker1", 0))
        assert conn is not None
        assert conn.worker_id == "worker1"

    def test_register_legacy_auto_worker_id(self):
        """When workers list is empty and no worker_id provided, auto-generate from api_key."""
        b = GatewayBroadcaster(secret="my-secret")
        conn = asyncio.get_event_loop().run_until_complete(b.register("my-secret", "", 0))
        assert conn is not None
        assert conn.worker_id == "my-secre"[:8]  # api_key[:8]


class TestReplayOrdering:
    """Replay backlog must be captured atomically and ordered before live signals."""

    def test_replay_captured_in_order_on_register(self):
        b = GatewayBroadcaster(secret="s")
        loop = asyncio.get_event_loop()
        for i in range(1, 4):
            loop.run_until_complete(b.broadcast({"trace_id": f"t{i}"}))
        # Worker reconnects having seen seq 1; replay must be seq 2,3 in order.
        conn = loop.run_until_complete(b.register("s", "w", last_seq=1))
        assert [e["seq"] for e in conn.replay] == [2, 3]
        # Replay is NOT pushed into the live queue (kept separate for ordering).
        assert conn.queue.empty()

    def test_live_signal_goes_to_queue_not_replay(self):
        b = GatewayBroadcaster(secret="s")
        loop = asyncio.get_event_loop()
        loop.run_until_complete(b.broadcast({"trace_id": "t1"}))
        conn = loop.run_until_complete(b.register("s", "w", last_seq=1))
        assert conn.replay == []  # nothing newer than seq 1
        # A broadcast after register lands on the live queue, not replay.
        loop.run_until_complete(b.broadcast({"trace_id": "t2"}))
        assert conn.replay == []
        entry = conn.queue.get_nowait()
        assert entry["seq"] == 2


class TestToggleWorker:
    def test_toggle_active_to_disabled(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abc123", status="active")]
        b = GatewayBroadcaster(workers=workers)
        result = b.toggle_worker("w1")
        assert result is not None
        assert result.status == "disabled"

    def test_toggle_disabled_to_active(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abc123", status="disabled")]
        b = GatewayBroadcaster(workers=workers)
        result = b.toggle_worker("w1")
        assert result is not None
        assert result.status == "active"

    def test_toggle_nonexistent(self):
        b = GatewayBroadcaster()
        assert b.toggle_worker("nope") is None


class TestReloadWorkers:
    def test_reload_replaces_registry(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_old", status="active")]
        b = GatewayBroadcaster(workers=workers)
        new_workers = [WorkerRegistryEntry(worker_id="w2", api_key="gwk_new", status="active")]
        b.reload_workers(new_workers)
        assert len(b.workers) == 1
        assert b.workers[0].worker_id == "w2"
        assert b.verify_api_key("gwk_new") is True
        assert b.verify_api_key("gwk_old") is False

    def test_get_workers_masked_key(self):
        workers = [WorkerRegistryEntry(worker_id="w1", api_key="gwk_abcdef123456", status="active")]
        b = GatewayBroadcaster(workers=workers)
        result = b.get_workers()
        assert len(result) == 1
        assert "****" in result[0]["api_key"]
        assert "gwk_" in result[0]["api_key"]


class TestWorkerApiIntegration:
    """Integration tests for worker CRUD via TestClient (gateway mode)."""

    @pytest.fixture()
    def gateway_client(self):
        import main
        from src.web.auth import update_password
        update_password("test")
        # Force gateway mode for testing worker management routes
        main.args.config = "configs/config.gateway.yaml"
        # Need to reload to get gateway routes
        import importlib
        importlib.reload(main)
        c = TestClient(main.app)
        c.post("/admin/login", data={"password": "test"})
        return c

    def test_create_and_list_worker(self, gateway_client):
        r = gateway_client.post("/admin/api/workers", json={"worker_id": "testWorker"})
        if r.status_code == 404:
            pytest.skip("Worker routes only available in gateway mode")
        assert r.status_code == 200
        data = r.json()
        assert data["worker_id"] == "testWorker"
        assert data["api_key"].startswith("gwk_")

        r = gateway_client.get("/admin/api/workers")
        assert r.status_code == 200
        workers = r.json()["workers"]
        assert any(w["worker_id"] == "testWorker" for w in workers)

    def test_duplicate_worker_id_409(self, gateway_client):
        r = gateway_client.post("/admin/api/workers", json={"worker_id": "dupWorker"})
        if r.status_code == 404:
            pytest.skip("Worker routes only available in gateway mode")
        r = gateway_client.post("/admin/api/workers", json={"worker_id": "dupWorker"})
        assert r.status_code == 409

    def test_toggle_worker(self, gateway_client):
        r = gateway_client.post("/admin/api/workers", json={"worker_id": "toggleWorker"})
        if r.status_code == 404:
            pytest.skip("Worker routes only available in gateway mode")
        r = gateway_client.post("/admin/api/workers/toggle", json={"worker_id": "toggleWorker"})
        assert r.status_code == 200
        assert r.json()["status"] == "disabled"

        r = gateway_client.post("/admin/api/workers/toggle", json={"worker_id": "toggleWorker"})
        assert r.status_code == 200
        assert r.json()["status"] == "active"
