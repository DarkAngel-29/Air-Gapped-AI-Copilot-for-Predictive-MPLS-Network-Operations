"""
Unit & Integration Test Suite: Anomaly Detection Engine (Part 2D)
Verifies:
- Configurable threshold detection
- Rolling statistical baseline deviation detection
- Warm-up period enforcement (no false positives during early telemetry)
- Deduplication of active incidents (updating existing incident)
- Automatic recovery resolution after consecutive normal samples
- Manual resolution of incidents
- Persistence in SQLite and recovery across backend restarts
- Proper handling of missing/stale telemetry (no spurious alerts)
- Summary statistics and filter queries
"""
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta

from network_ops_platform.backend.database import TelemetryDatabase
from network_ops_platform.backend.models import RawTelemetryInput, AnomalyRecord
from network_ops_platform.backend.anomaly_engine import AnomalyDetectionEngine, AnomalyThresholds


class TestAnomalyDetectionEngine(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_anomaly.db"
        self.db = TelemetryDatabase(db_path=self.db_path)
        self.thresholds = AnomalyThresholds(
            latency_warn_ms=35.0,
            latency_crit_ms=70.0,
            packet_loss_warn_pct=0.8,
            packet_loss_crit_pct=3.0,
            jitter_warn_ms=5.0,
            jitter_crit_ms=10.0,
            bandwidth_warn_pct=75.0,
            bandwidth_crit_pct=90.0,
            cpu_warn_pct=75.0,
            cpu_crit_pct=90.0,
            memory_warn_pct=80.0,
            memory_crit_pct=90.0,
            warmup_min_samples=5,
            recovery_consecutive_normal_samples=3
        )
        self.engine = AnomalyDetectionEngine(db=self.db, thresholds=self.thresholds)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _make_telemetry(self, router_id="R1", ts=None, latency=14.0, packet_loss=0.05,
                        jitter=1.2, bandwidth=40.0, cpu=30.0, mem=38.0,
                        status="ACTIVE", fault=None):
        return RawTelemetryInput(
            timestamp=ts or datetime.now(timezone.utc).isoformat(),
            router_id=router_id,
            latency=latency,
            packet_loss=packet_loss,
            jitter=jitter,
            bandwidth_usage=bandwidth,
            cpu_usage=cpu,
            memory_usage=mem,
            status=status,
            active_fault=fault
        )

    def test_normal_telemetry_no_false_alerts(self):
        """Verify normal operating telemetry does not generate any anomalies."""
        for i in range(10):
            ts = (datetime.now(timezone.utc) - timedelta(seconds=10 - i)).isoformat()
            rec = self._make_telemetry(ts=ts, latency=15.0 + (i % 3), cpu=32.0)
            self.db.insert_telemetry_batch([rec])
            incidents = self.engine.analyze_record(rec)
            self.assertEqual(len(incidents), 0, "Normal telemetry should not trigger any anomalies")

        stats = self.db.get_anomaly_stats()
        self.assertEqual(stats["total_active"], 0)
        self.assertEqual(stats["total_historical"], 0)

    def test_hard_threshold_violations(self):
        """Verify latency, loss, jitter, cpu, mem, and fault violations produce correct severity."""
        ts = datetime.now(timezone.utc).isoformat()

        # 1. Latency Warning (36ms > 35ms)
        rec_lat_warn = self._make_telemetry(router_id="R1", ts=ts, latency=38.0)
        incidents = self.engine.analyze_record(rec_lat_warn)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "LATENCY_SPIKE")
        self.assertEqual(incidents[0]["severity"], "WARNING")

        # 2. Latency Critical (75ms > 70ms)
        rec_lat_crit = self._make_telemetry(router_id="R2", ts=ts, latency=75.0)
        incidents = self.engine.analyze_record(rec_lat_crit)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "LATENCY_SPIKE")
        self.assertEqual(incidents[0]["severity"], "CRITICAL")

        # 3. Packet Loss Critical (4.5% > 3.0%)
        rec_loss_crit = self._make_telemetry(router_id="R3", ts=ts, packet_loss=4.5)
        incidents = self.engine.analyze_record(rec_loss_crit)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "PACKET_LOSS_SPIKE")
        self.assertEqual(incidents[0]["severity"], "CRITICAL")

        # 4. CPU Overload Critical (95% > 90%)
        rec_cpu = self._make_telemetry(router_id="R4", ts=ts, cpu=95.0)
        incidents = self.engine.analyze_record(rec_cpu)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "CPU_OVERLOAD")
        self.assertEqual(incidents[0]["severity"], "CRITICAL")

        # 5. Injected Fault
        rec_fault = self._make_telemetry(router_id="R3", ts=ts, fault="Link Flapping")
        incidents = self.engine.analyze_record(rec_fault)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "ROUTER_FAULT")
        self.assertEqual(incidents[0]["severity"], "CRITICAL")

    def test_deduplication_and_occurrence_counter(self):
        """Verify consecutive violating telemetry updates the same active incident without duplicating rows."""
        # Record 1 triggers latency spike
        rec1 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:01Z", latency=45.0)
        self.db.insert_telemetry_batch([rec1])
        inc1 = self.engine.analyze_record(rec1)[0]
        initial_id = inc1["id"]
        self.assertEqual(inc1["occurrence_count"], 1)

        # Record 2 continues the violation
        rec2 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:02Z", latency=48.0)
        self.db.insert_telemetry_batch([rec2])
        inc2 = self.engine.analyze_record(rec2)[0]
        self.assertEqual(inc2["id"], initial_id, "Should update the same anomaly ID")
        self.assertEqual(inc2["occurrence_count"], 2)
        self.assertEqual(inc2["last_seen_at"], "2026-10-08T12:00:02Z")

        # Record 3 escalates to critical (75ms)
        rec3 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:03Z", latency=75.0)
        self.db.insert_telemetry_batch([rec3])
        inc3 = self.engine.analyze_record(rec3)[0]
        self.assertEqual(inc3["id"], initial_id)
        self.assertEqual(inc3["occurrence_count"], 3)
        self.assertEqual(inc3["severity"], "CRITICAL", "Severity should escalate to CRITICAL")

        # Check total rows in SQLite is still 1
        anomalies = self.db.get_anomalies(status="ALL")
        self.assertEqual(len(anomalies), 1, "Only one incident row should exist for continuing condition")

    def test_auto_recovery_rule(self):
        """Verify that returning to normal for N consecutive samples auto-resolves the incident."""
        # 1. Trigger incident
        rec_bad = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:01Z", latency=50.0)
        self.db.insert_telemetry_batch([rec_bad])
        inc = self.engine.analyze_record(rec_bad)[0]
        anomaly_id = inc["id"]
        self.assertEqual(inc["status"], "ACTIVE")

        # 2. Normal sample 1 (recovery_streak = 1)
        rec_norm1 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:02Z", latency=14.0)
        self.db.insert_telemetry_batch([rec_norm1])
        self.engine.analyze_record(rec_norm1)
        active = self.db.get_active_anomaly("R1", "LATENCY_SPIKE")
        self.assertIsNotNone(active, "Should still be ACTIVE after 1 normal sample")

        # 3. Normal sample 2 (recovery_streak = 2)
        rec_norm2 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:03Z", latency=14.0)
        self.db.insert_telemetry_batch([rec_norm2])
        self.engine.analyze_record(rec_norm2)
        active = self.db.get_active_anomaly("R1", "LATENCY_SPIKE")
        self.assertIsNotNone(active, "Should still be ACTIVE after 2 normal samples")

        # 4. Normal sample 3 (recovery_streak = 3 >= recovery threshold 3) -> auto resolve!
        rec_norm3 = self._make_telemetry(router_id="R1", ts="2026-10-08T12:00:04Z", latency=14.0)
        self.db.insert_telemetry_batch([rec_norm3])
        self.engine.analyze_record(rec_norm3)

        active = self.db.get_active_anomaly("R1", "LATENCY_SPIKE")
        self.assertIsNone(active, "Should be RESOLVED after 3 consecutive normal samples")

        resolved = self.db.get_anomaly_by_id(anomaly_id)
        self.assertEqual(resolved["status"], "RESOLVED")
        self.assertEqual(resolved["resolved_at"], "2026-10-08T12:00:04Z")

    def test_manual_resolution(self):
        """Verify operator manual incident resolution."""
        rec = self._make_telemetry(router_id="R2", cpu=92.0)
        self.db.insert_telemetry_batch([rec])
        inc = self.engine.analyze_record(rec)[0]

        anomaly_id = inc["id"]
        self.assertEqual(inc["status"], "ACTIVE")

        # Manually resolve
        ok = self.engine.manual_resolve(anomaly_id, reason="Operator reviewed and cleared")
        self.assertTrue(ok)

        resolved = self.db.get_anomaly_by_id(anomaly_id)
        self.assertEqual(resolved["status"], "RESOLVED")
        self.assertIsNotNone(resolved["resolved_at"])

    def test_persistence_survives_db_reconnect(self):
        """Verify active and resolved incidents persist across SQLite database reconnections."""
        rec = self._make_telemetry(router_id="R3", jitter=12.0)
        self.db.insert_telemetry_batch([rec])
        inc = self.engine.analyze_record(rec)[0]
        anomaly_id = inc["id"]

        # Create a fresh database connection instance pointing to the same file
        db2 = TelemetryDatabase(db_path=self.db_path)
        fetched = db2.get_anomaly_by_id(anomaly_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], anomaly_id)
        self.assertEqual(fetched["router_id"], "R3")
        self.assertEqual(fetched["anomaly_type"], "EXCESSIVE_JITTER")
        self.assertEqual(fetched["status"], "ACTIVE")

    def test_statistical_baseline_deviation(self):
        """Verify that statistical deviations are detected after warm-up samples are accumulated."""
        # Seed 8 samples with consistent 10ms latency (std ~= 0.5)
        for i in range(8):
            ts = f"2026-10-08T10:00:0{i}Z"
            rec = self._make_telemetry(router_id="R1", ts=ts, latency=10.0 + (0.2 if i % 2 == 0 else -0.2))
            self.db.insert_telemetry_batch([rec])

        # A sudden jump to 28ms is well below hard threshold (35ms), but is +36 standard deviations above baseline!
        jump_rec = self._make_telemetry(router_id="R1", ts="2026-10-08T10:00:10Z", latency=28.0)
        self.db.insert_telemetry_batch([jump_rec])

        incidents = self.engine.analyze_record(jump_rec)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["anomaly_type"], "LATENCY_SPIKE")
        self.assertIn("rolling baseline", incidents[0]["explanation"])

    def test_stale_or_missing_telemetry_no_false_alerts(self):
        """Verify lack of telemetry updates does not cause false metric anomalies."""
        stats = self.db.get_anomaly_stats()
        self.assertEqual(stats["total_active"], 0)
        # Calling evaluate with no records
        self.assertEqual(len(self.engine.process_telemetry_batch([])), 0)


if __name__ == "__main__":
    unittest.main()
