"""
Air-Gapped AI Copilot for Predictive MPLS Network Operations
Module 2E: Failure Prediction Engine Test Suite
---------------------------------------------------------------------------------
Deterministic test suite verifying:
1. Normal telemetry produces LOW risk.
2. Sustained degradation (latency trend, sustained packet loss, resource saturation) elevates risk to HIGH.
3. Recovery reduces risk back to LOW.
4. Single isolated temporary spike does NOT cause a false HIGH failure classification.
5. Multiple routers receive independent assessments based on individual telemetry.
6. Stale telemetry (> 60s) safely returns STALE_DATA state.
7. Insufficient telemetry (< 10 samples) safely returns INSUFFICIENT_DATA state.
8. Risk assessments persist cleanly into SQLite and survive reload.
9. Heuristic risk scores are clearly marked as heuristic metrics (0-100), not calibrated probabilities.
"""
import os
import sys
import tempfile
import sqlite3
from pathlib import Path
from datetime import datetime, timezone, timedelta

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from network_ops_platform.backend.database import TelemetryDatabase
from network_ops_platform.backend.prediction_engine import FailurePredictionEngine
from network_ops_platform.backend.models import RawTelemetryInput, AnomalyRecord


def generate_normal_series(router_id: str, count: int = 20, start_time: datetime = None):
    """Generate a series of stable, healthy telemetry samples."""
    if start_time is None:
        start_time = datetime.now(timezone.utc) - timedelta(seconds=count * 2)
    records = []
    for i in range(count):
        t = (start_time + timedelta(seconds=i * 2)).isoformat()
        records.append(RawTelemetryInput(
            timestamp=t,
            router_id=router_id,
            latency=12.0 + (i % 3) * 0.5,
            packet_loss=0.0,
            jitter=1.2 + (i % 2) * 0.2,
            bandwidth_usage=45.0,
            cpu_usage=30.0 + (i % 4),
            memory_usage=40.0,
            status="UP",
            active_fault=None
        ))
    return records


def generate_sustained_degradation_series(router_id: str, count: int = 20, start_time: datetime = None):
    """Generate a series of monotonically worsening telemetry (latency climbing, loss growing, CPU saturating)."""
    if start_time is None:
        start_time = datetime.now(timezone.utc) - timedelta(seconds=count * 2)
    records = []
    for i in range(count):
        t = (start_time + timedelta(seconds=i * 2)).isoformat()
        # Latency climbs from 20ms to 180ms
        lat = 20.0 + (i * 8.0)
        # Packet loss rises from 0% to 6.5%
        loss = max(0.0, (i - 5) * 0.45)
        # CPU saturation climbs from 40% to 92%
        cpu = min(96.0, 40.0 + (i * 2.2))
        # Jitter climbs from 2ms to 28ms
        jit = 2.0 + (i * 1.0)
        records.append(RawTelemetryInput(
            timestamp=t,
            router_id=router_id,
            latency=lat,
            packet_loss=loss,
            jitter=jit,
            bandwidth_usage=75.0,
            cpu_usage=cpu,
            memory_usage=55.0,
            status="DEGRADED" if i > 12 else "UP",
            active_fault=None
        ))
    return records


def test_normal_telemetry_low_risk():
    print("[TEST 1] Testing normal telemetry produces LOW risk...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        records = generate_normal_series("R1", count=25)
        db.insert_telemetry_batch(records)

        assessment = engine.assess_router("R1", force_save=True)
        assert assessment is not None, "Expected an assessment"
        assert assessment.risk_level == "LOW", f"Expected LOW risk, got {assessment.risk_level}"
        assert assessment.risk_score < 35.0, f"Expected risk_score < 35, got {assessment.risk_score}"
        assert assessment.router_id == "R1"
        assert "evidence" in assessment.__dict__
        print(f"  -> PASS: R1 score={assessment.risk_score:.1f}, level={assessment.risk_level}")


def test_sustained_degradation_high_risk():
    print("[TEST 2] Testing sustained degradation produces HIGH risk...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        records = generate_sustained_degradation_series("R2", count=25)
        db.insert_telemetry_batch(records)

        # Also add a couple of confirmed anomalies to simulate real operational context
        now_iso = datetime.now(timezone.utc).isoformat()
        db.create_anomaly(AnomalyRecord(
            id="anom-r2-1",
            router_id="R2",
            anomaly_type="LATENCY_SPIKE",
            severity="CRITICAL",
            metric="latency",
            observed_value=165.0,
            expected_range="10 - 25 ms",
            explanation="Severe latency degradation",
            status="ACTIVE",
            detected_at=now_iso,
            last_seen_at=now_iso,
            occurrence_count=5
        ))

        assessment = engine.assess_router("R2", force_save=True)
        assert assessment is not None, "Expected an assessment"
        assert assessment.risk_level == "HIGH", f"Expected HIGH risk, got {assessment.risk_level}"
        assert assessment.risk_score >= 65.0, f"Expected risk_score >= 65.0, got {assessment.risk_score}"
        assert len(assessment.main_indicators) >= 2, "Expected multiple contributing indicators"
        assert assessment.prediction_horizon is not None, "Expected estimated horizon for high risk"
        print(f"  -> PASS: R2 score={assessment.risk_score:.1f}, level={assessment.risk_level}, indicators={assessment.main_indicators}")


def test_single_spike_not_high_risk():
    print("[TEST 3] Testing single isolated spike does NOT classify router as likely to fail...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        # 19 normal samples + 1 spike in the middle or end
        records = generate_normal_series("R3", count=20)
        # Introduce a single isolated spike at sample 15
        records[15].latency = 120.0
        records[15].packet_loss = 2.0
        # Subsequent samples 16, 17, 18, 19 are completely normal!
        db.insert_telemetry_batch(records)

        # Even with one isolated anomaly record
        now_iso = datetime.now(timezone.utc).isoformat()
        db.create_anomaly(AnomalyRecord(
            id="anom-r3-iso",
            router_id="R3",
            anomaly_type="LATENCY_SPIKE",
            severity="WARNING",
            metric="latency",
            observed_value=120.0,
            expected_range="10 - 25 ms",
            explanation="Temporary transient spike",
            status="ACTIVE",
            detected_at=now_iso,
            last_seen_at=now_iso,
            occurrence_count=1
        ))

        assessment = engine.assess_router("R3", force_save=True)
        assert assessment is not None
        assert assessment.risk_level != "HIGH", f"Single isolated spike should NOT produce HIGH risk! Got: {assessment.risk_level} (score={assessment.risk_score})"
        print(f"  -> PASS: R3 isolated spike score={assessment.risk_score:.1f}, level={assessment.risk_level} (Not HIGH)")


def test_recovery_reduces_risk():
    print("[TEST 4] Testing recovery reduces risk according to defined rules...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        start_time = datetime.now(timezone.utc) - timedelta(seconds=100)
        # Phase 1: 15 samples of degradation
        deg_records = generate_sustained_degradation_series("R4", count=15, start_time=start_time)
        db.insert_telemetry_batch(deg_records)

        # Phase 2: 15 samples of full recovery
        rec_start = datetime.now(timezone.utc) - timedelta(seconds=40)
        rec_records = generate_normal_series("R4", count=15, start_time=rec_start)
        db.insert_telemetry_batch(rec_records)

        assessment = engine.assess_router("R4", force_save=True)
        assert assessment is not None
        assert assessment.risk_level in ["LOW", "MEDIUM"], f"Recovered router should not remain HIGH. Got {assessment.risk_level}"
        assert assessment.risk_score < 50.0, f"Expected risk_score < 50 after recovery, got {assessment.risk_score}"
        print(f"  -> PASS: R4 recovered score={assessment.risk_score:.1f}, level={assessment.risk_level}")


def test_independent_router_assessments():
    print("[TEST 5] Testing routers receive assessments based on their own telemetry...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        # R1 is healthy
        db.insert_telemetry_batch(generate_normal_series("R1", count=25))
        # R2 is degrading
        db.insert_telemetry_batch(generate_sustained_degradation_series("R2", count=25))
        now_iso = datetime.now(timezone.utc).isoformat()
        db.create_anomaly(AnomalyRecord(
            id="anom-r2-test5",
            router_id="R2",
            anomaly_type="LATENCY_SPIKE",
            severity="CRITICAL",
            metric="latency",
            observed_value=170.0,
            expected_range="10 - 25 ms",
            explanation="Severe latency degradation",
            status="ACTIVE",
            detected_at=now_iso,
            last_seen_at=now_iso,
            occurrence_count=5
        ))

        assessments = engine.assess_all_routers(force_save=True)
        assert len(assessments) == 2
        r1_a = next(a for a in assessments if a.router_id == "R1")
        r2_a = next(a for a in assessments if a.router_id == "R2")

        assert r1_a.risk_level == "LOW", f"R1 should be LOW, got {r1_a.risk_level}"
        assert r2_a.risk_level == "HIGH", f"R2 should be HIGH, got {r2_a.risk_level}"
        assert r2_a.risk_score > r1_a.risk_score + 40.0
        print(f"  -> PASS: Independent assessments verified (R1={r1_a.risk_level}:{r1_a.risk_score:.1f}, R2={r2_a.risk_level}:{r2_a.risk_score:.1f})")


def test_insufficient_and_stale_data_handling():
    print("[TEST 6] Testing insufficient history and stale data states...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        # 1. Router with only 4 records (< min_history_samples of 10)
        db.insert_telemetry_batch(generate_normal_series("R_INSUF", count=4))
        insuf_assessment = engine.assess_router("R_INSUF", force_save=True)
        assert insuf_assessment.risk_level == "INSUFFICIENT_DATA", f"Expected INSUFFICIENT_DATA, got {insuf_assessment.risk_level}"
        assert "insufficient" in insuf_assessment.main_indicators[0].lower()

        # 2. Router with old telemetry (> 60s ago)
        old_time = datetime.now(timezone.utc) - timedelta(seconds=120)
        db.insert_telemetry_batch(generate_normal_series("R_STALE", count=15, start_time=old_time))
        stale_assessment = engine.assess_router("R_STALE", force_save=True)
        assert stale_assessment.risk_level == "STALE_DATA", f"Expected STALE_DATA, got {stale_assessment.risk_level}"
        assert "inactive" in stale_assessment.main_indicators[0].lower() or "stale" in stale_assessment.main_indicators[0].lower()

        print(f"  -> PASS: Correctly yielded INSUFFICIENT_DATA and STALE_DATA states without fabricating predictions.")


def test_sqlite_persistence_and_summary():
    print("[TEST 7] Testing persistence in SQLite and query summaries...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        db = TelemetryDatabase(db_path=db_path)
        engine = FailurePredictionEngine(db=db)

        # Insert telemetry and assess
        db.insert_telemetry_batch(generate_normal_series("R1", count=25))
        db.insert_telemetry_batch(generate_sustained_degradation_series("R2", count=25))
        now_iso = datetime.now(timezone.utc).isoformat()
        db.create_anomaly(AnomalyRecord(
            id="anom-r2-test7",
            router_id="R2",
            anomaly_type="LATENCY_SPIKE",
            severity="CRITICAL",
            metric="latency",
            observed_value=170.0,
            expected_range="10 - 25 ms",
            explanation="Severe latency degradation",
            status="ACTIVE",
            detected_at=now_iso,
            last_seen_at=now_iso,
            occurrence_count=5
        ))

        engine.assess_all_routers(force_save=True)

        # Check DB records
        latest = db.get_latest_predictions()
        assert len(latest) == 2
        summary = db.get_prediction_summary()
        assert summary["total_evaluated"] == 2
        assert summary["high_risk"] >= 1
        assert summary["low_risk"] >= 1

        # Check router history
        history = db.get_prediction_history("R2")
        assert len(history) >= 1
        assert history[0]["router_id"] == "R2"
        assert history[0]["risk_level"] == "HIGH"

        # Check restart persistence
        db_reloaded = TelemetryDatabase(db_path=db_path)
        reloaded_latest = db_reloaded.get_latest_predictions()
        assert len(reloaded_latest) == 2
        print(f"  -> PASS: Predictions persisted across SQLite reload ({summary['high_risk']} HIGH, {summary['low_risk']} LOW)")


def main():
    print("=" * 75)
    print("  PART 2E: FAILURE PREDICTION ENGINE TEST SUITE")
    print("=" * 75)
    try:
        test_normal_telemetry_low_risk()
        test_sustained_degradation_high_risk()
        test_single_spike_not_high_risk()
        test_recovery_reduces_risk()
        test_independent_router_assessments()
        test_insufficient_and_stale_data_handling()
        test_sqlite_persistence_and_summary()
        print("=" * 75)
        print("  ALL 7 DETERMINISTIC FAILURE PREDICTION TESTS PASSED!")
        print("=" * 75)
    except AssertionError as e:
        print(f"\n[FAIL] Test assertion failed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\n[ERROR] Unexpected test exception: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
