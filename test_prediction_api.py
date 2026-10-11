"""
Part 2E: Prediction API Integration Tests
Tests all FastAPI REST endpoints for the Failure Prediction Engine using FastAPI TestClient.
"""
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from network_ops_platform.backend.api import app, db, prediction_engine
from network_ops_platform.backend.models import RawTelemetryInput


def test_prediction_api_endpoints():
    print("[API TEST] Testing Failure Prediction REST Endpoints...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        test_db_path = Path(tmp_dir) / "test_api.db"
        db.db_path = test_db_path
        db.init_db()
        prediction_engine.db = db

        client = TestClient(app)

        # 1. Insert telemetry for R1 (normal) and R2 (degrading)
        now = datetime.now(timezone.utc)
        r1_records = [
            RawTelemetryInput(
                timestamp=(now - timedelta(seconds=i * 2)).isoformat(),
                router_id="R1",
                latency=15.0,
                packet_loss=0.0,
                jitter=1.0,
                bandwidth_usage=30.0,
                cpu_usage=25.0,
                memory_usage=40.0,
                status="UP"
            )
            for i in range(20)
        ]
        r1_records.reverse()
        db.insert_telemetry_batch(r1_records)

        # 2. Trigger evaluate endpoint
        res = client.post("/api/predictions/evaluate")
        assert res.status_code == 200, f"POST /api/predictions/evaluate failed: {res.text}"
        data = res.json()
        assert "predictions" in data
        assert data["total_assessed"] >= 1
        print(f"  -> POST /api/predictions/evaluate: OK ({data['total_assessed']} assessed)")

        # 3. GET /api/predictions
        res = client.get("/api/predictions")
        assert res.status_code == 200
        preds_data = res.json()
        assert isinstance(preds_data, list)
        assert len(preds_data) >= 1
        print(f"  -> GET /api/predictions: OK ({len(preds_data)} records)")

        # 4. GET /api/predictions/stats
        res = client.get("/api/predictions/stats")
        assert res.status_code == 200
        stats = res.json()
        assert "total_assessed" in stats or "total_evaluated" in stats
        print(f"  -> GET /api/predictions/stats: OK (low={stats['low_risk_count']}, high={stats['high_risk_count']})")

        # 5. GET /api/predictions/routers/{router_id}
        res = client.get("/api/predictions/routers/R1")
        assert res.status_code == 200
        r1_pred = res.json()
        assert r1_pred["router_id"] == "R1"
        assert r1_pred["risk_level"] == "LOW"
        assert "evidence" in r1_pred
        print(f"  -> GET /api/predictions/routers/R1: OK (level={r1_pred['risk_level']}, score={r1_pred['risk_score']})")

        # 6. GET /api/predictions/routers/{router_id}/history
        res = client.get("/api/predictions/routers/R1/history")
        assert res.status_code == 200
        r1_hist = res.json()
        assert r1_hist["router_id"] == "R1"
        assert len(r1_hist["history"]) >= 1
        print(f"  -> GET /api/predictions/routers/R1/history: OK ({len(r1_hist['history'])} historical entries)")

        # 7. GET /api/status includes predictions summary
        res = client.get("/api/status")
        assert res.status_code == 200
        status_data = res.json()
        assert "predictions" in status_data
        print(f"  -> GET /api/status predictions summary: OK ({status_data['predictions']['total_assessed']} nodes)")

        print("\nALL PREDICTION API ENDPOINTS VERIFIED SUCCESSFULLY!")


if __name__ == "__main__":
    test_prediction_api_endpoints()
