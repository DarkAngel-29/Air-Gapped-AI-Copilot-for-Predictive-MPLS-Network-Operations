"""
Network Operations Platform - REST API Layer
Exposes endpoints for querying telemetry, router health states, metrics statistics,
and collector operational diagnostics.
"""
import logging
from contextlib import asynccontextmanager
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, Query, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .database import TelemetryDatabase
from .collector import LogCollector
from .anomaly_engine import AnomalyDetectionEngine
from .prediction_engine import FailurePredictionEngine
from .models import (
    TelemetryRecordDB,
    RouterLatestState,
    TelemetryStats,
    CollectorStatusResponse,
    AnomalyRecord,
    AnomalyStatsResponse,
    AnomalyResolveRequest,
    AnomalyListResponse,
    PredictionRecord,
    PredictionSummaryResponse,
    PredictionHistoryResponse,
    RawTelemetryInput
)

logger = logging.getLogger("ops_platform.api")

# Shared instances
db = TelemetryDatabase()
anomaly_engine = AnomalyDetectionEngine(db=db)
prediction_engine = FailurePredictionEngine(db=db)
collector = LogCollector(db=db, anomaly_engine=anomaly_engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manages API service lifecycle: boots the background log collector on startup,
    runs initial anomaly synchronization, and gracefully halts on shutdown.
    """
    logger.info("Initializing Network Operations Platform Backend & Anomaly Engine...")
    # Perform initial sync
    collector.collect_once()

    # Synchronize anomalies from existing router states on boot
    try:
        latest_states = db.get_latest_router_states()
        for r_state in latest_states:
            raw = RawTelemetryInput(
                timestamp=r_state["last_timestamp"],
                router_id=r_state["router_id"],
                latency=r_state["latency"],
                packet_loss=r_state["packet_loss"],
                jitter=r_state["jitter"],
                bandwidth_usage=r_state["bandwidth_usage"],
                cpu_usage=r_state["cpu_usage"],
                memory_usage=r_state["memory_usage"],
                status=r_state["status"],
                active_fault=r_state["active_fault"]
            )
            anomaly_engine.analyze_record(raw)
    except Exception as err:
        logger.warning("Initial anomaly state sync warning: %s", err)

    # Initial predictive failure risk assessment on boot
    try:
        prediction_engine.assess_all_routers(force_save=True)
    except Exception as err:
        logger.warning("Initial failure prediction assessment warning: %s", err)

    # Start continuous background collection
    collector.start()
    yield
    logger.info("Shutting down Network Operations Platform Backend...")
    collector.stop()


app = FastAPI(
    title="MPLS Network Operations Platform API",
    description="Local backend service for ingesting, querying, and monitoring air-gapped MPLS telemetry.",
    version="1.0.0",
    lifespan=lifespan
)

# Enable CORS for local dashboards
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r".*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/status", summary="Operations Platform Health & Status")
def get_system_status() -> Dict[str, Any]:
    """
    Returns high-level status of the Operations Platform backend, database, and log ingestion.
    """
    collector_status = collector.get_status()
    anomaly_stats = db.get_anomaly_stats()
    pred_summary = db.get_prediction_summary()
    return {
        "status": "ONLINE",
        "air_gapped": True,
        "database": {
            "location": collector_status.database_location,
            "total_records": collector_status.total_imported_records,
            "unique_routers": collector_status.number_of_routers_detected,
            "last_imported_timestamp": collector_status.last_imported_timestamp
        },
        "collector": {
            "running": collector_status.collector_running,
            "source_log": collector_status.log_file_location,
            "log_exists": collector_status.log_file_exists,
            "last_poll": collector_status.last_poll_time
        },
        "anomalies": {
            "total_active": anomaly_stats["total_active"],
            "critical_active": anomaly_stats["critical_active"],
            "warning_active": anomaly_stats["warning_active"],
            "info_active": anomaly_stats["info_active"],
            "total_historical": anomaly_stats["total_historical"]
        },
        "predictions": {
            "total_assessed": pred_summary["total_assessed"],
            "high_risk_count": pred_summary["high_risk_count"],
            "medium_risk_count": pred_summary["medium_risk_count"],
            "low_risk_count": pred_summary["low_risk_count"],
            "insufficient_data_count": pred_summary["insufficient_data_count"],
            "highest_risk_router": pred_summary["highest_risk_router"],
            "highest_risk_score": pred_summary["highest_risk_score"]
        }
    }


@app.get("/api/collector/status", response_model=CollectorStatusResponse, summary="Log Collector Status & Diagnostics")
def get_collector_status():
    """
    Exposes diagnostics for the Log Collector service, including records imported,
    byte offsets, errors, and log stream state.
    """
    return collector.get_status()


@app.post("/api/collector/trigger", summary="Trigger Manual Log Collection")
def trigger_collection():
    """
    Forces an immediate collection cycle against the simulator JSONL log file.
    """
    result = collector.collect_once()
    return {
        "message": "Collection cycle executed",
        "result": result,
        "status": collector.get_status()
    }


@app.get("/api/telemetry/latest", response_model=List[TelemetryRecordDB], summary="Get Latest Telemetry")
def get_latest_telemetry(
    limit: int = Query(50, ge=1, le=1000, description="Maximum number of records to return")
):
    """
    Retrieves the most recent N telemetry records across all routers.
    """
    return db.get_latest_telemetry(limit=limit)


@app.get("/api/telemetry/recent", response_model=List[TelemetryRecordDB], summary="Get Recent Telemetry by Window or Router")
def get_recent_telemetry(
    minutes: Optional[int] = Query(None, ge=1, le=10080, description="Rolling time window in minutes"),
    limit: int = Query(200, ge=1, le=2000, description="Maximum number of records to return"),
    router_id: Optional[str] = Query(None, description="Optional router ID filter (e.g. R1)")
):
    """
    Retrieves telemetry filtered by a rolling time window and/or router ID.
    """
    return db.get_recent_telemetry(minutes=minutes, limit=limit, router_id=router_id)


@app.get("/api/telemetry/routers", response_model=List[RouterLatestState], summary="Get Latest State of Each Router")
def get_latest_router_states():
    """
    Retrieves the latest telemetry snapshot and total sample count for every active router in the network.
    """
    return db.get_latest_router_states()


@app.get("/api/telemetry/routers/{router_id}", response_model=List[TelemetryRecordDB], summary="Get Telemetry for a Specific Router")
def get_telemetry_for_router(
    router_id: str,
    limit: int = Query(50, ge=1, le=1000, description="Maximum records to return for this router")
):
    """
    Retrieves recent telemetry records for a single router, newest first.
    """
    records = db.get_telemetry_by_router(router_id=router_id, limit=limit)
    if not records:
        # Check if router exists in db at all
        routers = [r["router_id"] for r in db.get_latest_router_states()]
        if router_id not in routers:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Router '{router_id}' not found in telemetry database."
            )
    return records


@app.get("/api/telemetry/stats", response_model=TelemetryStats, summary="Get Basic Telemetry Statistics")
def get_telemetry_stats(
    minutes: Optional[int] = Query(None, ge=1, le=10080, description="Rolling time window in minutes for statistics")
):
    """
    Calculates network telemetry statistics: router count, metric min/max/avg,
    status distributions, and active faults.
    """
    return db.get_telemetry_stats(minutes=minutes)


# =============================================================================
# Part 2D: Anomaly Detection Engine REST API Endpoints
# =============================================================================

@app.get("/api/anomalies", response_model=AnomalyListResponse, summary="List Anomalies with Filters")
def list_anomalies(
    status: Optional[str] = Query(None, description="Filter by status: ACTIVE, RESOLVED, or ALL (default: ACTIVE)"),
    router_id: Optional[str] = Query(None, description="Filter by router ID (e.g. R3)"),
    severity: Optional[str] = Query(None, description="Filter by severity: INFO, WARNING, or CRITICAL"),
    metric: Optional[str] = Query(None, description="Filter by metric: latency, packet_loss, cpu_usage, etc."),
    limit: int = Query(50, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Offset for pagination")
):
    """
    Retrieves a paginated list of network anomalies, sorted with active incidents first.
    """
    filter_status = status if status else "ACTIVE"
    records = db.get_anomalies(
        status=filter_status,
        router_id=router_id,
        severity=severity,
        metric=metric,
        limit=limit,
        offset=offset
    )
    total_count = db.count_anomalies(
        status=filter_status,
        router_id=router_id,
        severity=severity,
        metric=metric
    )
    active_count = db.count_anomalies(status="ACTIVE")

    return {
        "total": total_count,
        "active_count": active_count,
        "anomalies": records
    }


@app.get("/api/anomalies/stats", response_model=AnomalyStatsResponse, summary="Anomaly Statistics & Counts by Severity")
def get_anomaly_statistics():
    """
    Retrieves summary counts of active and historical anomalies, broken down by severity,
    router ID, and classification type.
    """
    return db.get_anomaly_stats()


@app.get("/api/anomalies/history", response_model=AnomalyListResponse, summary="Retrieve Resolved Anomaly History")
def get_anomaly_history(
    router_id: Optional[str] = Query(None, description="Optional router ID filter"),
    severity: Optional[str] = Query(None, description="Optional severity filter"),
    limit: int = Query(50, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Offset for pagination")
):
    """
    Retrieves historical, resolved network anomalies for incident review and auditing.
    """
    records = db.get_anomalies(
        status="RESOLVED",
        router_id=router_id,
        severity=severity,
        limit=limit,
        offset=offset
    )
    total_count = db.count_anomalies(
        status="RESOLVED",
        router_id=router_id,
        severity=severity
    )
    active_count = db.count_anomalies(status="ACTIVE")

    return {
        "total": total_count,
        "active_count": active_count,
        "anomalies": records
    }


@app.get("/api/anomalies/routers/{router_id}", response_model=List[AnomalyRecord], summary="Get Anomalies for Specific Router")
def get_router_anomalies(
    router_id: str,
    status: Optional[str] = Query("ACTIVE", description="ACTIVE, RESOLVED, or ALL"),
    limit: int = Query(50, ge=1, le=500, description="Maximum anomalies to return")
):
    """
    Retrieves anomalies observed on a specific router node.
    """
    return db.get_anomalies(
        status=status,
        router_id=router_id,
        limit=limit
    )


@app.get("/api/anomalies/{anomaly_id}", response_model=AnomalyRecord, summary="Get Anomaly Detail")
def get_anomaly_detail(anomaly_id: str):
    """
    Retrieves comprehensive metadata and explanation for a specific anomaly incident.
    """
    record = db.get_anomaly_by_id(anomaly_id=anomaly_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Anomaly with ID '{anomaly_id}' not found."
        )
    return record


@app.post("/api/anomalies/{anomaly_id}/resolve", summary="Manually Resolve Anomaly Incident")
def resolve_anomaly_incident(anomaly_id: str, req: Optional[AnomalyResolveRequest] = None):
    """
    Allows a network operations engineer to acknowledge and manually resolve an active anomaly.
    """
    record = db.get_anomaly_by_id(anomaly_id=anomaly_id)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Anomaly with ID '{anomaly_id}' not found."
        )

    if record.get("status") == "RESOLVED":
        return {
            "message": f"Anomaly '{anomaly_id}' is already resolved.",
            "anomaly": record
        }

    reason = req.reason if req else "Manually resolved by operator"
    success = anomaly_engine.manual_resolve(anomaly_id=anomaly_id, reason=reason)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to resolve anomaly incident."
        )

    updated_record = db.get_anomaly_by_id(anomaly_id=anomaly_id)
    return {
        "message": f"Anomaly '{anomaly_id}' successfully marked as RESOLVED.",
        "anomaly": updated_record
    }


@app.post("/api/anomalies/evaluate", summary="Trigger Immediate Anomaly Evaluation")
def evaluate_latest_telemetry():
    """
    Forces an immediate evaluation cycle across latest router telemetry states.
    """
    latest_states = db.get_latest_router_states()
    evaluated = []
    for r_state in latest_states:
        raw = RawTelemetryInput(
            timestamp=r_state["last_timestamp"],
            router_id=r_state["router_id"],
            latency=r_state["latency"],
            packet_loss=r_state["packet_loss"],
            jitter=r_state["jitter"],
            bandwidth_usage=r_state["bandwidth_usage"],
            cpu_usage=r_state["cpu_usage"],
            memory_usage=r_state["memory_usage"],
            status=r_state["status"],
            active_fault=r_state["active_fault"]
        )
        incidents = anomaly_engine.analyze_record(raw)
        evaluated.extend(incidents)

    return {
        "message": f"Evaluated {len(latest_states)} router states.",
        "incidents_detected_or_updated": len(evaluated),
        "active_stats": db.get_anomaly_stats()
    }


# =============================================================================
# Part 2E: Failure Prediction Engine REST API Endpoints
# =============================================================================

@app.get("/api/predictions", response_model=List[PredictionRecord], summary="Get Latest Risk Predictions")
def get_latest_predictions(
    risk_level: Optional[str] = Query(None, description="Filter by risk level: LOW, MEDIUM, HIGH, INSUFFICIENT_DATA, or ALL")
):
    """
    Retrieves the latest failure risk assessment for each detected router in the network.
    """
    # Evaluate latest states dynamically to ensure fresh assessments
    prediction_engine.assess_all_routers(force_save=False)
    return db.get_latest_predictions(risk_level=risk_level)


@app.get("/api/predictions/stats", response_model=PredictionSummaryResponse, summary="Network-Wide Failure Risk Summary")
@app.get("/api/predictions/summary", response_model=PredictionSummaryResponse, summary="Network-Wide Failure Risk Summary")
def get_prediction_summary():
    """
    Retrieves an aggregate summary of network-wide failure predictions:
    counts by risk tier, highest risk node, and all latest assessments.
    """
    prediction_engine.assess_all_routers(force_save=False)
    summary = db.get_prediction_summary()
    return summary


@app.get("/api/predictions/routers/{router_id}", response_model=PredictionRecord, summary="Get Latest Prediction for Router")
def get_router_prediction(router_id: str):
    """
    Retrieves the most recent failure prediction assessment and evidence breakdown for a single router.
    """
    prediction = prediction_engine.assess_router(router_id=router_id, force_save=False)
    if not prediction:
        saved = db.get_latest_prediction_for_router(router_id=router_id)
        if not saved:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No prediction assessment found for router '{router_id}'."
            )
        return saved
    return prediction


@app.get("/api/predictions/routers/{router_id}/history", response_model=PredictionHistoryResponse, summary="Get Prediction History for Router")
def get_router_prediction_history(
    router_id: str,
    limit: int = Query(50, ge=1, le=500, description="Maximum history records to retrieve")
):
    """
    Retrieves chronological assessment history for trend and degradation tracking of a router.
    """
    history = db.get_prediction_history(router_id=router_id, limit=limit)
    return {
        "router_id": router_id,
        "total": len(history),
        "history": history
    }


@app.post("/api/predictions/evaluate", response_model=PredictionSummaryResponse, summary="Trigger Prediction Evaluation Cycle")
def evaluate_all_predictions():
    """
    Forces an immediate predictive failure assessment cycle across all active routers,
    persisting new evaluation snapshots to the database.
    """
    prediction_engine.assess_all_routers(force_save=True)
    return db.get_prediction_summary()
