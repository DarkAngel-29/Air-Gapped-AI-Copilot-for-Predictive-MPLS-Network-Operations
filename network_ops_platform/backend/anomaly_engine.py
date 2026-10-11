"""
Network Operations Platform - Anomaly Detection Engine
Part 2D: Identifies abnormal MPLS router behavior using configurable hard thresholds
and rolling statistical baselines, maintains active incidents, and auto-resolves recovered faults.
"""
import time
import math
import logging
import threading
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime, timezone
from pydantic import BaseModel, Field

from .database import TelemetryDatabase
from .models import RawTelemetryInput, AnomalyRecord

logger = logging.getLogger("ops_platform.anomaly_engine")


class AnomalyThresholds(BaseModel):
    """
    Configurable detection thresholds and statistical parameters.
    """
    # Hard thresholds for obvious violations
    latency_warn_ms: float = Field(default=35.0, description="Warning latency threshold in ms")
    latency_crit_ms: float = Field(default=70.0, description="Critical latency threshold in ms")

    packet_loss_warn_pct: float = Field(default=0.8, description="Warning packet loss percentage")
    packet_loss_crit_pct: float = Field(default=3.0, description="Critical packet loss percentage")

    jitter_warn_ms: float = Field(default=5.0, description="Warning jitter threshold in ms")
    jitter_crit_ms: float = Field(default=10.0, description="Critical jitter threshold in ms")

    bandwidth_warn_pct: float = Field(default=75.0, description="Warning bandwidth utilization percentage")
    bandwidth_crit_pct: float = Field(default=90.0, description="Critical bandwidth utilization percentage")

    cpu_warn_pct: float = Field(default=75.0, description="Warning CPU utilization percentage")
    cpu_crit_pct: float = Field(default=90.0, description="Critical CPU utilization percentage")

    memory_warn_pct: float = Field(default=80.0, description="Warning memory utilization percentage")
    memory_crit_pct: float = Field(default=90.0, description="Critical memory utilization percentage")

    # Statistical baseline parameters
    baseline_window_samples: int = Field(default=30, description="Window size for rolling baseline")
    warmup_min_samples: int = Field(default=10, description="Min samples required before statistical deviation check")
    statistical_k_warn: float = Field(default=3.0, description="Z-score threshold for warning")
    statistical_k_crit: float = Field(default=4.5, description="Z-score threshold for critical")

    # Minimum absolute deltas above mean to trigger statistical deviation (prevents noise on flat signals)
    min_delta_latency_ms: float = Field(default=10.0)
    min_delta_packet_loss_pct: float = Field(default=0.5)
    min_delta_jitter_ms: float = Field(default=2.5)
    min_delta_bandwidth_pct: float = Field(default=15.0)
    min_delta_cpu_pct: float = Field(default=15.0)
    min_delta_memory_pct: float = Field(default=10.0)

    # Recovery rule
    recovery_consecutive_normal_samples: int = Field(
        default=3,
        description="Number of consecutive normal telemetry records required to auto-resolve an incident"
    )


class AnomalyDetectionEngine:
    """
    Modular anomaly detection service.
    Analyzes telemetry records, detects threshold and statistical violations,
    persists records to SQLite, prevents duplicate active incidents, and applies recovery rules.
    """

    METRIC_UNITS = {
        "latency": "ms",
        "packet_loss": "%",
        "jitter": "ms",
        "bandwidth_usage": "%",
        "cpu_usage": "%",
        "memory_usage": "%"
    }

    METRIC_TO_ANOMALY_TYPE = {
        "latency": "LATENCY_SPIKE",
        "packet_loss": "PACKET_LOSS_SPIKE",
        "jitter": "EXCESSIVE_JITTER",
        "bandwidth_usage": "BANDWIDTH_CONGESTION",
        "cpu_usage": "CPU_OVERLOAD",
        "memory_usage": "MEMORY_OVERLOAD"
    }

    def __init__(
        self,
        db: Optional[TelemetryDatabase] = None,
        thresholds: Optional[AnomalyThresholds] = None
    ):
        self.db = db or TelemetryDatabase()
        self.thresholds = thresholds or AnomalyThresholds()
        self._lock = threading.Lock()

        # In-memory tracking of consecutive normal observations for auto-recovery:
        # Key: (router_id, anomaly_type) -> int (consecutive normal count)
        self._recovery_streaks: Dict[Tuple[str, str], int] = {}

    def _generate_anomaly_id(self, router_id: str, metric: str) -> str:
        """
        Creates a unique anomaly identifier.
        """
        ms = int(time.time() * 1000)
        return f"ANOM-{router_id}-{metric[:3].upper()}-{ms}"

    def analyze_record(self, record: RawTelemetryInput) -> List[Dict[str, Any]]:
        """
        Evaluates a single telemetry record against all detection rules.
        Returns a list of detected anomaly incidents (new or updated).
        """
        with self._lock:
            detected_incidents: List[Dict[str, Any]] = []
            router_id = record.router_id

            # -----------------------------------------------------------------
            # 1. Router-Reported Faults & Abnormal Status Detection
            # -----------------------------------------------------------------
            self._evaluate_router_faults(record, detected_incidents)

            # -----------------------------------------------------------------
            # 2. Metric Threshold & Statistical Baseline Evaluation
            # -----------------------------------------------------------------
            metrics_to_check = [
                ("latency", record.latency, self.thresholds.latency_warn_ms, self.thresholds.latency_crit_ms, self.thresholds.min_delta_latency_ms),
                ("packet_loss", record.packet_loss, self.thresholds.packet_loss_warn_pct, self.thresholds.packet_loss_crit_pct, self.thresholds.min_delta_packet_loss_pct),
                ("jitter", record.jitter, self.thresholds.jitter_warn_ms, self.thresholds.jitter_crit_ms, self.thresholds.min_delta_jitter_ms),
                ("bandwidth_usage", record.bandwidth_usage, self.thresholds.bandwidth_warn_pct, self.thresholds.bandwidth_crit_pct, self.thresholds.min_delta_bandwidth_pct),
                ("cpu_usage", record.cpu_usage, self.thresholds.cpu_warn_pct, self.thresholds.cpu_crit_pct, self.thresholds.min_delta_cpu_pct),
                ("memory_usage", record.memory_usage, self.thresholds.memory_warn_pct, self.thresholds.memory_crit_pct, self.thresholds.min_delta_memory_pct),
            ]

            for metric_name, val, warn_th, crit_th, min_delta in metrics_to_check:
                incident = self._evaluate_metric(
                    record=record,
                    metric_name=metric_name,
                    val=val,
                    warn_th=warn_th,
                    crit_th=crit_th,
                    min_delta=min_delta
                )
                if incident:
                    detected_incidents.append(incident)

            return detected_incidents

    def _evaluate_router_faults(self, record: RawTelemetryInput, detected_list: List[Dict[str, Any]]):
        """
        Detects simulator injected faults and degraded router states.
        """
        router_id = record.router_id
        fault_anomaly_type = "ROUTER_FAULT"
        status_anomaly_type = "STATUS_DEGRADED"

        # Check Active Fault
        if record.active_fault:
            explanation = (
                f"Router {router_id} reported an active fault: '{record.active_fault}'. "
                f"Operational status: {record.status}."
            )
            incident = self._handle_violation(
                router_id=router_id,
                anomaly_type=fault_anomaly_type,
                severity="CRITICAL",
                metric="active_fault",
                observed_value=1.0,
                expected_range="No active faults (Normal: None)",
                timestamp=record.timestamp,
                explanation=explanation
            )
            detected_list.append(incident)
        else:
            # Metric is normal -> check recovery
            self._handle_recovery(router_id, fault_anomaly_type, record.timestamp)

        # Check Router Status
        if record.status in ("DOWN", "CRITICAL", "FAILED"):
            explanation = f"Router {router_id} entered critical failure state '{record.status}'."
            incident = self._handle_violation(
                router_id=router_id,
                anomaly_type=status_anomaly_type,
                severity="CRITICAL",
                metric="status",
                observed_value=0.0,
                expected_range="ACTIVE",
                timestamp=record.timestamp,
                explanation=explanation
            )
            detected_list.append(incident)
        elif record.status in ("WARNING", "DEGRADED"):
            explanation = f"Router {router_id} operational state is degraded ('{record.status}')."
            incident = self._handle_violation(
                router_id=router_id,
                anomaly_type=status_anomaly_type,
                severity="WARNING",
                metric="status",
                observed_value=0.5,
                expected_range="ACTIVE",
                timestamp=record.timestamp,
                explanation=explanation
            )
            detected_list.append(incident)
        else:
            self._handle_recovery(router_id, status_anomaly_type, record.timestamp)

    def _evaluate_metric(
        self,
        record: RawTelemetryInput,
        metric_name: str,
        val: float,
        warn_th: float,
        crit_th: float,
        min_delta: float
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluates a numeric telemetry metric against hard limits and statistical baselines.
        """
        router_id = record.router_id
        anomaly_type = self.METRIC_TO_ANOMALY_TYPE[metric_name]
        unit = self.METRIC_UNITS[metric_name]

        # Fetch historical baseline for this metric (excluding current incoming sample)
        baseline = self.db.get_router_metric_baseline(
            router_id=router_id,
            metric=metric_name,
            window_samples=self.thresholds.baseline_window_samples,
            exclude_timestamp=record.timestamp
        )

        sample_count = baseline.get("sample_count", 0)
        mean_val = baseline.get("mean", val)
        std_val = baseline.get("std", 0.0)

        is_violation = False
        severity = "INFO"
        reason = ""

        # 1. Hard Threshold Check
        if val >= crit_th:
            is_violation = True
            severity = "CRITICAL"
            reason = f"Value {val:.2f}{unit} exceeded critical threshold of {crit_th:.2f}{unit}"
        elif val >= warn_th:
            is_violation = True
            severity = "WARNING"
            reason = f"Value {val:.2f}{unit} exceeded warning threshold of {warn_th:.2f}{unit}"

        # 2. Rolling Statistical Baseline Check (only after warm-up)
        if sample_count >= self.thresholds.warmup_min_samples and std_val > 0.05:
            delta = val - mean_val
            z_score = delta / std_val

            if z_score >= self.thresholds.statistical_k_crit and delta >= min_delta:
                is_violation = True
                severity = "CRITICAL"
                stat_reason = f"Value {val:.2f}{unit} is +{z_score:.1f}σ above rolling baseline (mean: {mean_val:.2f}{unit}, std: {std_val:.2f}{unit})"
                reason = f"{reason} | {stat_reason}" if reason else stat_reason
            elif z_score >= self.thresholds.statistical_k_warn and delta >= min_delta:
                if not is_violation:
                    is_violation = True
                    severity = "WARNING"
                    reason = f"Value {val:.2f}{unit} is +{z_score:.1f}σ above rolling baseline (mean: {mean_val:.2f}{unit}, std: {std_val:.2f}{unit})"

        if is_violation:
            # Format expected range
            if sample_count >= self.thresholds.warmup_min_samples:
                expected_range = f"{max(0.0, mean_val - 2 * std_val):.1f} - {mean_val + 2 * std_val:.1f} {unit} (Baseline: {mean_val:.1f} ± {std_val:.1f} {unit})"
            else:
                expected_range = f"< {warn_th:.1f} {unit} (Standard Threshold)"

            explanation = (
                f"{anomaly_type.replace('_', ' ')} detected on {router_id}: {reason}. "
                f"Observed: {val:.2f}{unit}."
            )

            return self._handle_violation(
                router_id=router_id,
                anomaly_type=anomaly_type,
                severity=severity,
                metric=metric_name,
                observed_value=val,
                expected_range=expected_range,
                timestamp=record.timestamp,
                explanation=explanation
            )
        else:
            # Normal metric -> register recovery sample
            self._handle_recovery(router_id, anomaly_type, record.timestamp)
            return None

    def _handle_violation(
        self,
        router_id: str,
        anomaly_type: str,
        severity: str,
        metric: str,
        observed_value: float,
        expected_range: str,
        timestamp: str,
        explanation: str
    ) -> Dict[str, Any]:
        """
        Manages incident persistence: updates existing active anomaly or inserts a new one.
        Guarantees no duplicate active incidents are generated for the same ongoing condition.
        """
        # Reset recovery streak for this anomaly type
        self._recovery_streaks[(router_id, anomaly_type)] = 0

        # Check if an ACTIVE incident already exists
        active = self.db.get_active_anomaly(router_id, anomaly_type)

        if active:
            # Escalate severity if incoming violation is higher (e.g. WARNING -> CRITICAL)
            current_sev = active.get("severity", "WARNING")
            final_sev = current_sev
            if severity == "CRITICAL" and current_sev != "CRITICAL":
                final_sev = "CRITICAL"

            self.db.update_active_anomaly(
                anomaly_id=active["id"],
                last_seen_at=timestamp,
                observed_value=observed_value,
                explanation=explanation,
                severity=final_sev
            )
            # Re-fetch updated record
            updated = self.db.get_anomaly_by_id(active["id"])
            return updated or active

        # Create brand new active anomaly incident
        new_anomaly = AnomalyRecord(
            id=self._generate_anomaly_id(router_id, metric),
            router_id=router_id,
            anomaly_type=anomaly_type,
            severity=severity,
            metric=metric,
            observed_value=round(observed_value, 2),
            expected_range=expected_range,
            detected_at=timestamp,
            last_seen_at=timestamp,
            resolved_at=None,
            explanation=explanation,
            status="ACTIVE",
            occurrence_count=1
        )
        return self.db.create_anomaly(new_anomaly)

    def _handle_recovery(self, router_id: str, anomaly_type: str, timestamp: str):
        """
        Applies recovery rule: increments consecutive normal counter.
        Auto-resolves the active incident once recovery threshold is reached.
        """
        active = self.db.get_active_anomaly(router_id, anomaly_type)
        if not active:
            self._recovery_streaks[(router_id, anomaly_type)] = 0
            return

        streak_key = (router_id, anomaly_type)
        current_streak = self._recovery_streaks.get(streak_key, 0) + 1
        self._recovery_streaks[streak_key] = current_streak

        if current_streak >= self.thresholds.recovery_consecutive_normal_samples:
            logger.info(
                "Metric normalized for %s [%s] over %d consecutive samples. Auto-resolving anomaly %s.",
                router_id, anomaly_type, current_streak, active["id"]
            )
            self.db.resolve_anomaly(active["id"], resolved_at=timestamp)
            self._recovery_streaks[streak_key] = 0

    def process_telemetry_batch(self, records: List[RawTelemetryInput]) -> List[Dict[str, Any]]:
        """
        Processes a batch of newly ingested telemetry records.
        Returns all generated or maintained anomaly incidents.
        """
        all_incidents = []
        for record in records:
            incidents = self.analyze_record(record)
            all_incidents.extend(incidents)
        return all_incidents

    def manual_resolve(self, anomaly_id: str, reason: Optional[str] = None) -> bool:
        """
        Allows an operator to manually clear an active anomaly incident.
        """
        with self._lock:
            anomaly = self.db.get_anomaly_by_id(anomaly_id)
            if not anomaly or anomaly.get("status") != "ACTIVE":
                return False

            success = self.db.resolve_anomaly(anomaly_id)
            if success:
                streak_key = (anomaly["router_id"], anomaly["anomaly_type"])
                self._recovery_streaks[streak_key] = 0
            return success
