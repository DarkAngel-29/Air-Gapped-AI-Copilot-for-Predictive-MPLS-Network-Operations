"""
Network Operations Platform - Data Models & Schemas
Defines telemetry schemas, validation models, query filters, and response types.
"""
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, field_validator


class RawTelemetryInput(BaseModel):
    """
    Validates raw telemetry records emitted by the MPLS Simulator.
    Ensures data integrity prior to SQLite insertion.
    """
    timestamp: str = Field(..., description="ISO 8601 UTC timestamp string from simulator")
    router_id: str = Field(..., min_length=1, max_length=64, description="Unique router identifier (e.g. R1)")
    latency: float = Field(..., ge=0.0, description="Network latency in milliseconds")
    packet_loss: float = Field(..., ge=0.0, le=100.0, description="Packet loss percentage [0-100]")
    jitter: float = Field(..., ge=0.0, description="Jitter variance in milliseconds")
    bandwidth_usage: float = Field(..., ge=0.0, le=100.0, description="Bandwidth utilization percentage [0-100]")
    cpu_usage: float = Field(..., ge=0.0, le=100.0, description="CPU utilization percentage [0-100]")
    memory_usage: float = Field(..., ge=0.0, le=100.0, description="Memory utilization percentage [0-100]")
    status: str = Field(default="ACTIVE", description="Router operational status")
    active_fault: Optional[str] = Field(default=None, description="Active injected fault description, if any")

    @field_validator("router_id", mode="before")
    @classmethod
    def clean_router_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("router_id must be a non-empty string")
        return v.strip()

    @field_validator("timestamp", mode="before")
    @classmethod
    def clean_timestamp(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("timestamp must be a non-empty string")
        return v.strip()


class TelemetryRecordDB(BaseModel):
    """
    Structured model for telemetry retrieved from the SQLite database.
    """
    id: int
    timestamp: str
    router_id: str
    latency: float
    packet_loss: float
    jitter: float
    bandwidth_usage: float
    cpu_usage: float
    memory_usage: float
    status: str
    active_fault: Optional[str] = None
    imported_at: str


class RouterLatestState(BaseModel):
    """
    Represents the most recently recorded health and performance state of a router.
    """
    router_id: str
    last_timestamp: str
    latency: float
    packet_loss: float
    jitter: float
    bandwidth_usage: float
    cpu_usage: float
    memory_usage: float
    status: str
    active_fault: Optional[str] = None
    total_samples: int = 0


class MetricSummary(BaseModel):
    min: float = 0.0
    max: float = 0.0
    avg: float = 0.0


class TelemetryStats(BaseModel):
    """
    Aggregated statistical summary of telemetry data across the network.
    """
    total_records: int
    router_count: int
    routers: List[str]
    earliest_timestamp: Optional[str] = None
    latest_timestamp: Optional[str] = None
    time_window_minutes: Optional[int] = None
    metrics: Dict[str, MetricSummary]
    status_distribution: Dict[str, int]
    fault_distribution: Dict[str, int]


class CollectorStatusResponse(BaseModel):
    """
    Operational diagnostics for the Log Collector service.
    """
    collector_running: bool
    database_location: str
    log_file_location: str
    log_file_exists: bool
    log_file_size_bytes: int
    total_imported_records: int
    last_imported_timestamp: Optional[str] = None
    number_of_routers_detected: int
    total_lines_read: int
    total_records_inserted: int
    total_errors_encountered: int
    last_poll_time: Optional[str] = None
    last_error: Optional[str] = None


class AnomalyRecord(BaseModel):
    """
    Persisted record of an operational network anomaly.
    """
    id: str = Field(..., description="Unique anomaly ID (e.g. ANOM-R3-LAT-1791545678)")
    router_id: str = Field(..., description="Router ID where anomaly was observed")
    anomaly_type: str = Field(..., description="Classification (e.g. LATENCY_SPIKE, CPU_OVERLOAD)")
    severity: str = Field(..., description="Severity level: INFO, WARNING, or CRITICAL")
    metric: str = Field(..., description="Affected telemetry metric (e.g. latency, packet_loss)")
    observed_value: float = Field(..., description="Telemetry value that triggered anomaly")
    expected_range: str = Field(..., description="Baseline expected value range")
    detected_at: str = Field(..., description="Timestamp when incident was first detected")
    last_seen_at: str = Field(..., description="Timestamp when incident was most recently confirmed")
    resolved_at: Optional[str] = Field(default=None, description="Timestamp when incident was resolved")
    explanation: str = Field(..., description="Human-readable root cause explanation")
    status: str = Field(default="ACTIVE", description="Status: ACTIVE or RESOLVED")
    occurrence_count: int = Field(default=1, description="Number of consecutive violating samples")


class AnomalyStatsResponse(BaseModel):
    """
    Aggregated anomaly statistics for the operations dashboard.
    """
    total_active: int = 0
    critical_active: int = 0
    warning_active: int = 0
    info_active: int = 0
    total_historical: int = 0
    by_router: Dict[str, int] = {}
    by_type: Dict[str, int] = {}


class AnomalyResolveRequest(BaseModel):
    """
    Payload for manual incident resolution.
    """
    reason: Optional[str] = Field(default="Manually resolved by operator", description="Resolution note")


class AnomalyListResponse(BaseModel):
    """
    Paginated list of anomaly records.
    """
    total: int
    active_count: int
    anomalies: List[AnomalyRecord]


# =============================================================================
# Part 2E: Failure Prediction Models
# =============================================================================

class PredictionRecord(BaseModel):
    """
    Persisted assessment of future network failure/degradation risk.
    """
    id: str = Field(..., description="Unique prediction assessment ID (e.g. PRED-R3-1791617...)")
    router_id: str = Field(..., description="Target router node ID")
    risk_level: str = Field(..., description="Risk classification: LOW, MEDIUM, HIGH, INSUFFICIENT_DATA, or STALE_DATA")
    risk_score: float = Field(..., ge=0.0, le=100.0, description="Heuristic composite risk index [0-100] (not a calibrated probability)")
    confidence_score: float = Field(..., ge=0.0, le=1.0, description="Assessment confidence based on sample density and data freshness [0-1]")
    prediction_horizon: str = Field(..., description="Estimated risk time window (e.g. 'Next 15-30 minutes' or 'Stable (> 1 hour)')")
    main_indicators: List[str] = Field(default=[], description="Primary contributing factors driving the risk score")
    evidence: Dict[str, Any] = Field(default={}, description="Structured quantitative metrics supporting the assessment")
    assessment_method: str = Field(default="Heuristic Multi-Factor Trend & Anomaly Analysis v1.0", description="Methodology used")
    assessed_at: str = Field(..., description="ISO 8601 UTC timestamp of assessment")


class PredictionSummaryResponse(BaseModel):
    """
    Network-wide predictive risk summary.
    """
    total_assessed: int = 0
    high_risk_count: int = 0
    medium_risk_count: int = 0
    low_risk_count: int = 0
    insufficient_data_count: int = 0
    highest_risk_router: Optional[str] = None
    highest_risk_score: float = 0.0
    predictions: List[PredictionRecord] = []


class PredictionHistoryResponse(BaseModel):
    """
    Historical prediction assessments for trend analysis of a router.
    """
    router_id: str
    total: int
    history: List[PredictionRecord]
