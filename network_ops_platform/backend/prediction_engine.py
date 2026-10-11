"""
Network Operations Platform - Failure Prediction Engine
Part 2E: Modular service estimating future router failure and degradation risk
using multi-factor trend analysis, statistical stability metrics, and anomaly density.

Clearly distinguishes heuristic risk scores from calibrated probabilities.
Handles missing, insufficient, and stale telemetry explicitly without false confidence.
"""
import time
import math
import logging
import threading
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime, timezone
from pydantic import BaseModel, Field

from .database import TelemetryDatabase
from .models import PredictionRecord

logger = logging.getLogger("ops_platform.prediction_engine")


class PredictionEngineConfig(BaseModel):
    """
    Configurable parameters for failure risk assessment.
    """
    min_samples_required: int = Field(default=10, description="Minimum samples before calculating risk")
    stale_data_timeout_sec: float = Field(default=60.0, description="Seconds without telemetry to trigger STALE_DATA")
    trend_window_samples: int = Field(default=30, description="Historical sample window for trend regression")
    assessment_cooldown_sec: float = Field(default=5.0, description="Minimum seconds between persistent assessments per router")


class FailurePredictionEngine:
    """
    Modular predictive risk assessment engine.
    Analyzes historical router telemetry and anomaly patterns to estimate operational failure risk.
    """

    METHOD_LABEL = "Heuristic Multi-Factor Trend & Anomaly Density Analysis v1.0"

    def __init__(
        self,
        db: Optional[TelemetryDatabase] = None,
        config: Optional[PredictionEngineConfig] = None
    ):
        self.db = db or TelemetryDatabase()
        self.config = config or PredictionEngineConfig()
        self._lock = threading.Lock()
        # Track last assessment time per router to prevent database record spam
        self._last_assessment_times: Dict[str, float] = {}

    def _generate_prediction_id(self, router_id: str) -> str:
        ms = int(time.time() * 1000)
        return f"PRED-{router_id}-{ms}"

    @staticmethod
    def _compute_linear_slope(values: List[float]) -> float:
        """
        Calculates simple linear regression slope m for sequential values.
        m = (N * sum(x*y) - sum(x)*sum(y)) / (N * sum(x^2) - (sum(x))^2)
        """
        n = len(values)
        if n < 2:
            return 0.0

        x_vals = list(range(n))
        sum_x = sum(x_vals)
        sum_y = sum(values)
        sum_xx = sum(x * x for x in x_vals)
        sum_xy = sum(x * y for x, y in zip(x_vals, values))

        denominator = n * sum_xx - (sum_x * sum_x)
        if denominator == 0:
            return 0.0

        slope = (n * sum_xy - (sum_x * sum_y)) / denominator
        return round(slope, 3)

    def assess_router(self, router_id: str, force_save: bool = False) -> PredictionRecord:
        """
        Conducts a multi-factor predictive failure risk assessment for a specific router.
        """
        with self._lock:
            now_iso = datetime.now(timezone.utc).isoformat()
            now_epoch = time.time()

            # 1. Fetch recent telemetry records (chronological order)
            telemetry = self.db.get_router_trend_telemetry(
                router_id=router_id,
                limit=self.config.trend_window_samples
            )

            # -----------------------------------------------------------------
            # Edge Case 1: Insufficient Historical Telemetry
            # -----------------------------------------------------------------
            if len(telemetry) < self.config.min_samples_required:
                rec = PredictionRecord(
                    id=self._generate_prediction_id(router_id),
                    router_id=router_id,
                    risk_level="INSUFFICIENT_DATA",
                    risk_score=0.0,
                    confidence_score=0.1,
                    prediction_horizon="Indeterminate (Accumulating Data)",
                    main_indicators=[f"Telemetry history insufficient ({len(telemetry)}/{self.config.min_samples_required} samples required)"],
                    evidence={
                        "sample_count": len(telemetry),
                        "required_samples": self.config.min_samples_required,
                        "disclaimer": "Assessment halted due to insufficient historical telemetry."
                    },
                    assessment_method=self.METHOD_LABEL,
                    assessed_at=now_iso
                )
                self.db.save_prediction(rec)
                return rec

            # -----------------------------------------------------------------
            # Edge Case 2: Stale / Inactive Telemetry Stream
            # -----------------------------------------------------------------
            latest_rec = telemetry[-1]
            try:
                latest_ts = datetime.fromisoformat(latest_rec["timestamp"].replace("Z", "+00:00")).timestamp()
                staleness_sec = max(0.0, now_epoch - latest_ts)
            except Exception:
                staleness_sec = 0.0

            if staleness_sec > self.config.stale_data_timeout_sec:
                rec = PredictionRecord(
                    id=self._generate_prediction_id(router_id),
                    router_id=router_id,
                    risk_level="STALE_DATA",
                    risk_score=0.0,
                    confidence_score=0.2,
                    prediction_horizon="Paused (Stream Inactive)",
                    main_indicators=[f"Telemetry stream inactive ({int(staleness_sec)}s since last record > {int(self.config.stale_data_timeout_sec)}s limit)"],
                    evidence={
                        "staleness_seconds": round(staleness_sec, 1),
                        "timeout_threshold_seconds": self.config.stale_data_timeout_sec,
                        "disclaimer": "Risk assessment paused to prevent spurious inference on stale telemetry."
                    },
                    assessment_method=self.METHOD_LABEL,
                    assessed_at=now_iso
                )
                self.db.save_prediction(rec)
                return rec

            # -----------------------------------------------------------------
            # 2. Extract Features & Multi-Factor Trend Analysis
            # -----------------------------------------------------------------
            latencies = [float(r["latency"]) for r in telemetry]
            packet_losses = [float(r["packet_loss"]) for r in telemetry]
            jitters = [float(r["jitter"]) for r in telemetry]
            cpus = [float(r["cpu_usage"]) for r in telemetry]
            mems = [float(r["memory_usage"]) for r in telemetry]
            bandwidths = [float(r["bandwidth_usage"]) for r in telemetry]

            n = len(telemetry)
            mean_lat = sum(latencies) / n
            mean_loss = sum(packet_losses) / n
            mean_cpu = sum(cpus) / n
            mean_mem = sum(mems) / n
            mean_bw = sum(bandwidths) / n

            # Trends (slopes)
            slope_lat = self._compute_linear_slope(latencies)
            slope_cpu = self._compute_linear_slope(cpus)
            slope_mem = self._compute_linear_slope(mems)

            # Jitter variation (standard deviation)
            variance_jit = sum((j - (sum(jitters)/n))**2 for j in jitters) / (n - 1) if n > 1 else 0.0
            std_jit = math.sqrt(variance_jit)

            # Query anomaly density (last 15 minutes)
            anom_stats = self.db.get_recent_anomaly_stats_for_router(router_id=router_id, minutes=15)
            active_anom_cnt = anom_stats.get("active_count", 0)
            recent_anom_cnt = anom_stats.get("recent_count", 0)
            active_crit_anom_cnt = anom_stats.get("active_critical_count", 0)

            # Check router fault in latest telemetry
            has_active_fault = bool(latest_rec.get("active_fault"))
            is_status_degraded = latest_rec.get("status") in ("DOWN", "CRITICAL", "FAULTED", "DEGRADED")

            # -----------------------------------------------------------------
            # 3. Multi-Factor Heuristic Risk Scoring (0.0 to 100.0)
            # -----------------------------------------------------------------
            risk_score = 0.0
            indicators: List[str] = []

            # Factor A: Latency Degradation & Trend (up to 20 pts)
            lat_pts = 0.0
            if mean_lat >= 75.0:
                lat_pts += 12.0
                indicators.append(f"Severe latency saturation (mean: {mean_lat:.1f}ms)")
            elif mean_lat >= 45.0:
                lat_pts += 6.0
                indicators.append(f"Elevated latency (mean: {mean_lat:.1f}ms)")

            if slope_lat >= 1.5:
                lat_pts += 8.0
                indicators.append(f"Steep upward latency trend (+{slope_lat:.1f}ms/sample)")
            elif slope_lat >= 0.5:
                lat_pts += 4.0
                indicators.append(f"Upward latency drift (+{slope_lat:.1f}ms/sample)")
            risk_score += min(20.0, lat_pts)

            # Factor B: Packet Loss Pattern (up to 25 pts)
            # Note: An isolated dropped packet does not score high; sustained loss does.
            loss_pts = 0.0
            sustained_high_loss = sum(1 for l in packet_losses[-5:] if l >= 1.0) >= 3
            if mean_loss >= 3.0 or (sustained_high_loss and mean_loss >= 2.0):
                loss_pts = 25.0
                indicators.append(f"Sustained packet loss (avg: {mean_loss:.2f}%)")
            elif mean_loss >= 1.0:
                loss_pts = 15.0
                indicators.append(f"Recurring packet loss (avg: {mean_loss:.2f}%)")
            elif mean_loss >= 0.4:
                loss_pts = 6.0
            risk_score += min(25.0, loss_pts)

            # Factor C: Resource Saturation (CPU & Memory) (up to 20 pts)
            res_pts = 0.0
            if mean_cpu >= 90.0:
                res_pts += 15.0
                indicators.append(f"Critical CPU saturation (avg: {mean_cpu:.1f}%)")
            elif mean_cpu >= 80.0:
                res_pts += 9.0
                indicators.append(f"High CPU utilization (avg: {mean_cpu:.1f}%)")

            if slope_cpu >= 1.5 and mean_cpu >= 70.0:
                res_pts += 5.0
                indicators.append("Accelerating CPU workload trend")

            if mean_mem >= 85.0:
                res_pts += 5.0
                indicators.append(f"High memory consumption ({mean_mem:.1f}%)")
            risk_score += min(20.0, res_pts)

            # Factor D: Jitter Instability (up to 10 pts)
            jit_pts = 0.0
            if std_jit >= 6.0:
                jit_pts = 10.0
                indicators.append(f"High jitter volatility (std: {std_jit:.2f}ms)")
            elif std_jit >= 3.0:
                jit_pts = 5.0
            risk_score += min(10.0, jit_pts)

            # Factor E: Anomaly Density & Recurrence (up to 15 pts)
            # Constraint: A single isolated anomaly does NOT trigger high failure risk!
            anom_pts = 0.0
            if active_crit_anom_cnt >= 2 or recent_anom_cnt >= 4:
                anom_pts = 15.0
                indicators.append(f"High anomaly recurrence ({recent_anom_cnt} recent anomalies)")
            elif active_crit_anom_cnt == 1 and active_anom_cnt >= 2:
                anom_pts = 10.0
                indicators.append("Multiple concurrent active anomalies")
            elif active_crit_anom_cnt == 1:
                # Isolated critical anomaly alone adds modest risk, NOT automatic high risk
                anom_pts = 5.0
            elif active_anom_cnt == 1:
                anom_pts = 3.0
            risk_score += min(15.0, anom_pts)

            # Factor F: Active Fault or Degraded Status (up to 10 pts)
            if has_active_fault:
                risk_score += 10.0
                indicators.append(f"Active fault reported: {latest_rec.get('active_fault')}")
            elif is_status_degraded:
                risk_score += 6.0
                indicators.append(f"Degraded router operational status ({latest_rec.get('status')})")

            # Clamp risk score
            final_score = round(max(0.0, min(100.0, risk_score)), 1)

            # -----------------------------------------------------------------
            # 4. Determine Risk Level & Prediction Horizon
            # -----------------------------------------------------------------
            if final_score >= 65.0:
                risk_level = "HIGH"
                prediction_horizon = "Next 15-30 minutes"
            elif final_score >= 35.0:
                risk_level = "MEDIUM"
                prediction_horizon = "Next 30-60 minutes"
            else:
                risk_level = "LOW"
                prediction_horizon = "Stable (> 1 hour)"

            if not indicators:
                indicators = ["Metrics operating within normal baseline limits", "No degrading trends detected"]

            # Assessment confidence (based on sample count & freshness)
            confidence = round(min(0.95, (n / 30.0) * (1.0 - min(0.5, staleness_sec / 120.0))), 2)

            evidence = {
                "sample_count": n,
                "staleness_seconds": round(staleness_sec, 1),
                "latency": {
                    "current": round(latencies[-1], 2),
                    "mean": round(mean_lat, 2),
                    "slope_per_sample": slope_lat
                },
                "packet_loss": {
                    "current": round(packet_losses[-1], 2),
                    "mean": round(mean_loss, 2)
                },
                "cpu": {
                    "current": round(cpus[-1], 2),
                    "mean": round(mean_cpu, 2),
                    "slope_per_sample": slope_cpu
                },
                "memory": {
                    "current": round(mems[-1], 2),
                    "mean": round(mean_mem, 2)
                },
                "jitter": {
                    "current": round(jitters[-1], 2),
                    "std": round(std_jit, 2)
                },
                "bandwidth_mean": round(mean_bw, 2),
                "anomalies": {
                    "active_count": active_anom_cnt,
                    "active_critical_count": active_crit_anom_cnt,
                    "recent_count_15m": recent_anom_cnt
                },
                "active_fault": latest_rec.get("active_fault"),
                "status": latest_rec.get("status"),
                "assessment_method": self.METHOD_LABEL,
                "disclaimer": "Heuristic composite risk score (0-100), not a statistically calibrated probability."
            }

            rec = PredictionRecord(
                id=self._generate_prediction_id(router_id),
                router_id=router_id,
                risk_level=risk_level,
                risk_score=final_score,
                confidence_score=confidence,
                prediction_horizon=prediction_horizon,
                main_indicators=indicators,
                evidence=evidence,
                assessment_method=self.METHOD_LABEL,
                assessed_at=now_iso
            )

            # Rate limit database storage per router unless force_save is True
            last_time = self._last_assessment_times.get(router_id, 0.0)
            if force_save or (now_epoch - last_time) >= self.config.assessment_cooldown_sec:
                self.db.save_prediction(rec)
                self._last_assessment_times[router_id] = now_epoch

            return rec

    def assess_all_routers(self, force_save: bool = True) -> List[PredictionRecord]:
        """
        Runs failure risk assessments for all detected routers in the network.
        """
        latest_states = self.db.get_latest_router_states()
        assessments: List[PredictionRecord] = []
        for r_state in latest_states:
            router_id = r_state["router_id"]
            assessment = self.assess_router(router_id=router_id, force_save=force_save)
            assessments.append(assessment)
        return assessments


# Default singleton instance
prediction_engine = FailurePredictionEngine()
