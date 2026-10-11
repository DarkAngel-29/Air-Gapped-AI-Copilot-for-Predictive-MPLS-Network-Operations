"""
Network Operations Platform - SQLite Database Layer
Handles database schema initialization, indexing, deduplication, batch inserts, and analytical queries.
"""
import sqlite3
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta

import json
from .config import settings
from .models import RawTelemetryInput, AnomalyRecord, PredictionRecord

logger = logging.getLogger("ops_platform.database")


class TelemetryDatabase:
    """
    Manages local SQLite database operations for telemetry ingestion and querying.
    Enforces deduplication, indexes for fast time-series queries, and safe concurrent access.
    """

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else settings.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def get_connection(self):
        """
        Thread-safe context manager yielding a SQLite connection configured for WAL mode.
        """
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """
        Creates required tables, indexes, and constraints if they do not exist.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Core Telemetry Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    router_id TEXT NOT NULL,
                    latency REAL NOT NULL,
                    packet_loss REAL NOT NULL,
                    jitter REAL NOT NULL,
                    bandwidth_usage REAL NOT NULL,
                    cpu_usage REAL NOT NULL,
                    memory_usage REAL NOT NULL,
                    status TEXT NOT NULL,
                    active_fault TEXT,
                    imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    UNIQUE(router_id, timestamp)
                );
            """)

            # High-performance indexes for time-series and per-router lookups
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON telemetry(timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_router_id ON telemetry(router_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_router_time ON telemetry(router_id, timestamp DESC);")

            # Checkpoint & state table for collector synchronization
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS collector_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
            """)

            # Anomaly Records Table (Part 2D)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS anomalies (
                    id TEXT PRIMARY KEY,
                    router_id TEXT NOT NULL,
                    anomaly_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    observed_value REAL NOT NULL,
                    expected_range TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    resolved_at TEXT,
                    explanation TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    occurrence_count INTEGER NOT NULL DEFAULT 1
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_anomalies_status ON anomalies(status);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_anomalies_router ON anomalies(router_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_anomalies_detected_at ON anomalies(detected_at DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_anomalies_active ON anomalies(router_id, anomaly_type, status);")

            # Failure Predictions Table (Part 2E)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS failure_predictions (
                    id TEXT PRIMARY KEY,
                    router_id TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    risk_score REAL NOT NULL,
                    confidence_score REAL NOT NULL,
                    prediction_horizon TEXT NOT NULL,
                    main_indicators TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    assessment_method TEXT NOT NULL,
                    assessed_at TEXT NOT NULL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_router ON failure_predictions(router_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_assessed_at ON failure_predictions(assessed_at DESC);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_predictions_risk_level ON failure_predictions(risk_level);")

            conn.commit()
            logger.info("Database initialized successfully at %s", self.db_path)

    def insert_telemetry_batch(self, records: List[RawTelemetryInput]) -> int:
        """
        Inserts a batch of validated telemetry records.
        Uses INSERT OR IGNORE to strictly enforce UNIQUE(router_id, timestamp) deduplication.
        Returns the number of genuinely new records inserted.
        """
        if not records:
            return 0

        insert_sql = """
            INSERT OR IGNORE INTO telemetry (
                timestamp, router_id, latency, packet_loss, jitter,
                bandwidth_usage, cpu_usage, memory_usage, status, active_fault
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """

        data = [
            (
                r.timestamp,
                r.router_id,
                r.latency,
                r.packet_loss,
                r.jitter,
                r.bandwidth_usage,
                r.cpu_usage,
                r.memory_usage,
                r.status,
                r.active_fault
            )
            for r in records
        ]

        with self.get_connection() as conn:
            cursor = conn.cursor()
            count_before = cursor.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            cursor.executemany(insert_sql, data)
            conn.commit()
            count_after = cursor.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            inserted = count_after - count_before
            return inserted

    def get_latest_telemetry(self, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Retrieves the most recent N telemetry records across all routers.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM telemetry ORDER BY timestamp DESC, id DESC LIMIT ?",
                (max(1, min(limit, 1000)),)
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_recent_telemetry(
        self,
        minutes: Optional[int] = None,
        limit: int = 200,
        router_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Retrieves telemetry filtered by a rolling time window and/or router ID.
        """
        query = "SELECT * FROM telemetry WHERE 1=1"
        params: List[Any] = []

        if minutes and minutes > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
            query += " AND timestamp >= ?"
            params.append(cutoff)

        if router_id:
            query += " AND router_id = ?"
            params.append(router_id.strip())

        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(max(1, min(limit, 2000)))

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]

    def get_telemetry_by_router(self, router_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Retrieves historical telemetry for a specific router, newest first.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM telemetry WHERE router_id = ? ORDER BY timestamp DESC LIMIT ?",
                (router_id.strip(), max(1, min(limit, 1000)))
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_latest_router_states(self) -> List[Dict[str, Any]]:
        """
        Retrieves the latest telemetry snapshot for each distinct router, along with total sample counts.
        """
        sql = """
            WITH ranked AS (
                SELECT
                    id, timestamp, router_id, latency, packet_loss, jitter,
                    bandwidth_usage, cpu_usage, memory_usage, status, active_fault, imported_at,
                    ROW_NUMBER() OVER(PARTITION BY router_id ORDER BY timestamp DESC, id DESC) as rn
                FROM telemetry
            ),
            counts AS (
                SELECT router_id, COUNT(*) as sample_count
                FROM telemetry
                GROUP BY router_id
            )
            SELECT
                r.router_id,
                r.timestamp AS last_timestamp,
                r.latency,
                r.packet_loss,
                r.jitter,
                r.bandwidth_usage,
                r.cpu_usage,
                r.memory_usage,
                r.status,
                r.active_fault,
                c.sample_count AS total_samples
            FROM ranked r
            JOIN counts c ON r.router_id = c.router_id
            WHERE r.rn = 1
            ORDER BY r.router_id ASC;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            return [dict(row) for row in cursor.fetchall()]

    def get_telemetry_stats(self, minutes: Optional[int] = None) -> Dict[str, Any]:
        """
        Calculates aggregate network statistics: sample count, router list,
        metric min/max/avg, status distribution, and active fault counts.
        """
        where_clause = ""
        params: List[Any] = []

        if minutes and minutes > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
            where_clause = " WHERE timestamp >= ?"
            params.append(cutoff)

        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Basic aggregates
            summary_sql = f"""
                SELECT
                    COUNT(*) as total_records,
                    COUNT(DISTINCT router_id) as router_count,
                    MIN(timestamp) as earliest_timestamp,
                    MAX(timestamp) as latest_timestamp,
                    MIN(latency) as min_latency, MAX(latency) as max_latency, AVG(latency) as avg_latency,
                    MIN(packet_loss) as min_loss, MAX(packet_loss) as max_loss, AVG(packet_loss) as avg_loss,
                    MIN(jitter) as min_jitter, MAX(jitter) as max_jitter, AVG(jitter) as avg_jitter,
                    MIN(bandwidth_usage) as min_bw, MAX(bandwidth_usage) as max_bw, AVG(bandwidth_usage) as avg_bw,
                    MIN(cpu_usage) as min_cpu, MAX(cpu_usage) as max_cpu, AVG(cpu_usage) as avg_cpu,
                    MIN(memory_usage) as min_mem, MAX(memory_usage) as max_mem, AVG(memory_usage) as avg_mem
                FROM telemetry
                {where_clause}
            """
            row = cursor.execute(summary_sql, params).fetchone()

            # Distinct router IDs
            routers_sql = f"SELECT DISTINCT router_id FROM telemetry {where_clause} ORDER BY router_id"
            routers = [r[0] for r in cursor.execute(routers_sql, params).fetchall()]

            # Status distribution
            status_sql = f"""
                SELECT status, COUNT(*) as cnt
                FROM telemetry
                {where_clause}
                GROUP BY status
            """
            status_dist = {r["status"]: r["cnt"] for r in cursor.execute(status_sql, params).fetchall()}

            # Active fault distribution
            fault_sql = f"""
                SELECT active_fault, COUNT(*) as cnt
                FROM telemetry
                WHERE active_fault IS NOT NULL { 'AND timestamp >= ?' if minutes else '' }
                GROUP BY active_fault
            """
            fault_dist = {r["active_fault"]: r["cnt"] for r in cursor.execute(fault_sql, params).fetchall()}

        if not row or row["total_records"] == 0:
            return {
                "total_records": 0,
                "router_count": 0,
                "routers": [],
                "earliest_timestamp": None,
                "latest_timestamp": None,
                "time_window_minutes": minutes,
                "metrics": {
                    k: {"min": 0.0, "max": 0.0, "avg": 0.0}
                    for k in ["latency", "packet_loss", "jitter", "bandwidth_usage", "cpu_usage", "memory_usage"]
                },
                "status_distribution": {},
                "fault_distribution": {}
            }

        def _fmt(min_val, max_val, avg_val):
            return {
                "min": round(min_val or 0.0, 2),
                "max": round(max_val or 0.0, 2),
                "avg": round(avg_val or 0.0, 2),
            }

        return {
            "total_records": row["total_records"],
            "router_count": row["router_count"],
            "routers": routers,
            "earliest_timestamp": row["earliest_timestamp"],
            "latest_timestamp": row["latest_timestamp"],
            "time_window_minutes": minutes,
            "metrics": {
                "latency": _fmt(row["min_latency"], row["max_latency"], row["avg_latency"]),
                "packet_loss": _fmt(row["min_loss"], row["max_loss"], row["avg_loss"]),
                "jitter": _fmt(row["min_jitter"], row["max_jitter"], row["avg_jitter"]),
                "bandwidth_usage": _fmt(row["min_bw"], row["max_bw"], row["avg_bw"]),
                "cpu_usage": _fmt(row["min_cpu"], row["max_cpu"], row["avg_cpu"]),
                "memory_usage": _fmt(row["min_mem"], row["max_mem"], row["avg_mem"]),
            },
            "status_distribution": status_dist,
            "fault_distribution": fault_dist
        }

    def get_collector_metadata(self) -> Dict[str, Any]:
        """
        Returns high-level statistics for operations diagnostics.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            total_records = cursor.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            unique_routers = cursor.execute("SELECT COUNT(DISTINCT router_id) FROM telemetry").fetchone()[0]
            time_row = cursor.execute("SELECT MIN(timestamp), MAX(timestamp) FROM telemetry").fetchone()
            earliest_time = time_row[0] if time_row else None
            latest_time = time_row[1] if time_row else None

        db_size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0

        return {
            "database_location": str(self.db_path.resolve()),
            "database_size_bytes": db_size_bytes,
            "total_records": total_records,
            "unique_routers": unique_routers,
            "earliest_timestamp": earliest_time,
            "latest_timestamp": latest_time
        }

    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """
        Retrieves a persistent collector state value by key.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("SELECT value FROM collector_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        """
        Sets or updates a persistent collector state value.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO collector_state (key, value, updated_at)
                VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at;
            """, (key, str(value)))
            conn.commit()

    # =========================================================================
    # Part 2D: Anomaly Detection Engine Database Access
    # =========================================================================

    def create_anomaly(self, anomaly: AnomalyRecord) -> Dict[str, Any]:
        """
        Persists a newly identified anomaly incident into SQLite.
        """
        sql = """
            INSERT INTO anomalies (
                id, router_id, anomaly_type, severity, metric, observed_value,
                expected_range, detected_at, last_seen_at, resolved_at,
                explanation, status, occurrence_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (
                anomaly.id,
                anomaly.router_id,
                anomaly.anomaly_type,
                anomaly.severity,
                anomaly.metric,
                float(anomaly.observed_value),
                anomaly.expected_range,
                anomaly.detected_at,
                anomaly.last_seen_at,
                anomaly.resolved_at,
                anomaly.explanation,
                anomaly.status,
                int(anomaly.occurrence_count)
            ))
            conn.commit()
            return anomaly.model_dump()

    def get_active_anomaly(self, router_id: str, anomaly_type: str) -> Optional[Dict[str, Any]]:
        """
        Retrieves an ongoing ACTIVE anomaly for a specific router and anomaly type, if any.
        Used to prevent duplicate active incidents.
        """
        sql = """
            SELECT * FROM anomalies
            WHERE router_id = ? AND anomaly_type = ? AND status = 'ACTIVE'
            ORDER BY detected_at DESC LIMIT 1;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(sql, (router_id.strip(), anomaly_type.strip())).fetchone()
            return dict(row) if row else None

    def update_active_anomaly(
        self,
        anomaly_id: str,
        last_seen_at: str,
        observed_value: float,
        explanation: str,
        severity: Optional[str] = None
    ) -> bool:
        """
        Maintains an existing ongoing anomaly incident when continuous violations are observed.
        Increments occurrence count and refreshes observed metrics.
        """
        sql = """
            UPDATE anomalies
            SET last_seen_at = ?,
                observed_value = ?,
                explanation = ?,
                occurrence_count = occurrence_count + 1,
                severity = COALESCE(?, severity)
            WHERE id = ? AND status = 'ACTIVE';
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (
                last_seen_at,
                float(observed_value),
                explanation,
                severity,
                anomaly_id
            ))
            conn.commit()
            return cursor.rowcount > 0

    def resolve_anomaly(self, anomaly_id: str, resolved_at: Optional[str] = None) -> bool:
        """
        Transitions an active anomaly into RESOLVED status.
        """
        ts = resolved_at or datetime.now(timezone.utc).isoformat()
        sql = """
            UPDATE anomalies
            SET status = 'RESOLVED',
                resolved_at = ?
            WHERE id = ? AND status = 'ACTIVE';
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (ts, anomaly_id))
            conn.commit()
            return cursor.rowcount > 0

    def resolve_active_anomaly_by_type(self, router_id: str, anomaly_type: str, resolved_at: Optional[str] = None) -> bool:
        """
        Auto-resolves an ongoing active anomaly for a given router and anomaly type upon metric recovery.
        """
        ts = resolved_at or datetime.now(timezone.utc).isoformat()
        sql = """
            UPDATE anomalies
            SET status = 'RESOLVED',
                resolved_at = ?
            WHERE router_id = ? AND anomaly_type = ? AND status = 'ACTIVE';
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (ts, router_id.strip(), anomaly_type.strip()))
            conn.commit()
            return cursor.rowcount > 0

    def get_anomalies(
        self,
        status: Optional[str] = None,
        router_id: Optional[str] = None,
        severity: Optional[str] = None,
        metric: Optional[str] = None,
        limit: int = 50,
        offset: int = 0
    ) -> List[Dict[str, Any]]:
        """
        Retrieves anomaly records filtered by status, router, severity, and metric.
        Sorts active anomalies first, then newest detected incidents.
        """
        query = "SELECT * FROM anomalies WHERE 1=1"
        params: List[Any] = []

        if status and status.upper() != "ALL":
            query += " AND status = ?"
            params.append(status.upper().strip())

        if router_id:
            query += " AND router_id = ?"
            params.append(router_id.strip())

        if severity:
            query += " AND severity = ?"
            params.append(severity.upper().strip())

        if metric:
            query += " AND metric = ?"
            params.append(metric.strip())

        query += " ORDER BY CASE WHEN status = 'ACTIVE' THEN 0 ELSE 1 END, detected_at DESC LIMIT ? OFFSET ?;"
        params.extend([max(1, min(limit, 500)), max(0, offset)])

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]

    def count_anomalies(
        self,
        status: Optional[str] = None,
        router_id: Optional[str] = None,
        severity: Optional[str] = None,
        metric: Optional[str] = None
    ) -> int:
        """
        Returns total count of anomalies matching filter criteria.
        """
        query = "SELECT COUNT(*) FROM anomalies WHERE 1=1"
        params: List[Any] = []

        if status and status.upper() != "ALL":
            query += " AND status = ?"
            params.append(status.upper().strip())

        if router_id:
            query += " AND router_id = ?"
            params.append(router_id.strip())

        if severity:
            query += " AND severity = ?"
            params.append(severity.upper().strip())

        if metric:
            query += " AND metric = ?"
            params.append(metric.strip())

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return cursor.fetchone()[0]

    def get_anomaly_by_id(self, anomaly_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieves full details of a specific anomaly record by ID.
        """
        sql = "SELECT * FROM anomalies WHERE id = ? LIMIT 1;"
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(sql, (anomaly_id.strip(),)).fetchone()
            return dict(row) if row else None

    def get_anomaly_stats(self) -> Dict[str, Any]:
        """
        Computes aggregate anomaly statistics: active totals, active breakdown by severity,
        historical totals, and distribution by router and type.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Active counts by severity
            active_counts = cursor.execute("""
                SELECT
                    COUNT(*) as total_active,
                    SUM(CASE WHEN severity = 'CRITICAL' THEN 1 ELSE 0 END) as critical_active,
                    SUM(CASE WHEN severity = 'WARNING' THEN 1 ELSE 0 END) as warning_active,
                    SUM(CASE WHEN severity = 'INFO' THEN 1 ELSE 0 END) as info_active
                FROM anomalies
                WHERE status = 'ACTIVE';
            """).fetchone()

            total_historical = cursor.execute("SELECT COUNT(*) FROM anomalies;").fetchone()[0]

            # Distribution of active anomalies by router
            by_router_rows = cursor.execute("""
                SELECT router_id, COUNT(*) as cnt
                FROM anomalies
                WHERE status = 'ACTIVE'
                GROUP BY router_id;
            """).fetchall()
            by_router = {r["router_id"]: r["cnt"] for r in by_router_rows}

            # Distribution of active anomalies by type
            by_type_rows = cursor.execute("""
                SELECT anomaly_type, COUNT(*) as cnt
                FROM anomalies
                WHERE status = 'ACTIVE'
                GROUP BY anomaly_type;
            """).fetchall()
            by_type = {r["anomaly_type"]: r["cnt"] for r in by_type_rows}

            return {
                "total_active": active_counts["total_active"] or 0,
                "critical_active": active_counts["critical_active"] or 0,
                "warning_active": active_counts["warning_active"] or 0,
                "info_active": active_counts["info_active"] or 0,
                "total_historical": total_historical or 0,
                "by_router": by_router,
                "by_type": by_type
            }

    def get_router_metric_baseline(
        self,
        router_id: str,
        metric: str,
        window_samples: int = 30,
        exclude_timestamp: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Calculates rolling baseline statistics (mean, sample std, min, max, sample count)
        for a router's metric across recent historical telemetry samples, optionally excluding
        the sample currently being analyzed.
        """
        # Validate metric name against safe whitelist to prevent SQL injection
        valid_metrics = {"latency", "packet_loss", "jitter", "bandwidth_usage", "cpu_usage", "memory_usage"}
        if metric not in valid_metrics:
            raise ValueError(f"Invalid metric '{metric}' for baseline calculation.")

        where_clause = "WHERE router_id = ?"
        params: List[Any] = [router_id.strip()]
        if exclude_timestamp:
            where_clause += " AND timestamp != ?"
            params.append(exclude_timestamp.strip())

        params.append(max(5, window_samples))

        sql = f"""
            SELECT {metric} as val
            FROM telemetry
            {where_clause}
            ORDER BY timestamp DESC
            LIMIT ?;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(sql, params).fetchall()

            if not rows:
                return {"sample_count": 0, "mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0}

            values = [float(r["val"]) for r in rows if r["val"] is not None]
            n = len(values)
            if n == 0:
                return {"sample_count": 0, "mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0}

            mean_val = sum(values) / n
            variance = sum((x - mean_val) ** 2 for x in values) / (n - 1) if n > 1 else 0.0
            std_val = variance ** 0.5

            return {
                "sample_count": n,
                "mean": round(mean_val, 2),
                "std": round(std_val, 2),
                "min": round(min(values), 2),
                "max": round(max(values), 2)
            }

    # =========================================================================
    # Part 2E: Failure Prediction Engine Database Access
    # =========================================================================

    def save_prediction(self, record: PredictionRecord) -> Dict[str, Any]:
        """
        Persists a predictive failure risk assessment for a router into SQLite.
        """
        sql = """
            INSERT INTO failure_predictions (
                id, router_id, risk_level, risk_score, confidence_score,
                prediction_horizon, main_indicators, evidence,
                assessment_method, assessed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        indicators_json = json.dumps(record.main_indicators)
        evidence_json = json.dumps(record.evidence)

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (
                record.id,
                record.router_id,
                record.risk_level,
                float(record.risk_score),
                float(record.confidence_score),
                record.prediction_horizon,
                indicators_json,
                evidence_json,
                record.assessment_method,
                record.assessed_at
            ))
            conn.commit()
            return record.model_dump()

    def get_latest_predictions(self, risk_level: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Retrieves the most recent risk prediction assessment for each router in the network.
        Optionally filters by risk level (e.g. HIGH, MEDIUM, LOW).
        """
        sql = """
            WITH ranked AS (
                SELECT
                    id, router_id, risk_level, risk_score, confidence_score,
                    prediction_horizon, main_indicators, evidence,
                    assessment_method, assessed_at,
                    ROW_NUMBER() OVER(PARTITION BY router_id ORDER BY assessed_at DESC, id DESC) as rn
                FROM failure_predictions
            )
            SELECT
                id, router_id, risk_level, risk_score, confidence_score,
                prediction_horizon, main_indicators, evidence,
                assessment_method, assessed_at
            FROM ranked
            WHERE rn = 1
        """
        params: List[Any] = []
        if risk_level and risk_level.upper() != "ALL":
            sql += " AND UPPER(risk_level) = ?"
            params.append(risk_level.upper().strip())

        sql += " ORDER BY risk_score DESC, router_id ASC;"

        with self.get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(sql, params).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["main_indicators"] = json.loads(item["main_indicators"])
                except Exception:
                    item["main_indicators"] = []
                try:
                    item["evidence"] = json.loads(item["evidence"])
                except Exception:
                    item["evidence"] = {}
                results.append(item)
            return results

    def get_latest_prediction_for_router(self, router_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieves the latest failure prediction record for a specific router.
        """
        sql = """
            SELECT * FROM failure_predictions
            WHERE router_id = ?
            ORDER BY assessed_at DESC, id DESC
            LIMIT 1;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(sql, (router_id.strip(),)).fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["main_indicators"] = json.loads(item["main_indicators"])
            except Exception:
                item["main_indicators"] = []
            try:
                item["evidence"] = json.loads(item["evidence"])
            except Exception:
                item["evidence"] = {}
            return item

    def get_prediction_history(self, router_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Retrieves historical prediction assessments for a specific router, newest first.
        """
        sql = """
            SELECT * FROM failure_predictions
            WHERE router_id = ?
            ORDER BY assessed_at DESC
            LIMIT ?;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(sql, (router_id.strip(), max(1, min(limit, 500)))).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["main_indicators"] = json.loads(item["main_indicators"])
                except Exception:
                    item["main_indicators"] = []
                try:
                    item["evidence"] = json.loads(item["evidence"])
                except Exception:
                    item["evidence"] = {}
                results.append(item)
            return results

    def get_prediction_summary(self) -> Dict[str, Any]:
        """
        Aggregates network-wide predictive risk metrics.
        """
        latest_preds = self.get_latest_predictions()
        total = len(latest_preds)
        high_cnt = sum(1 for p in latest_preds if p["risk_level"] == "HIGH")
        med_cnt = sum(1 for p in latest_preds if p["risk_level"] == "MEDIUM")
        low_cnt = sum(1 for p in latest_preds if p["risk_level"] == "LOW")
        insuf_cnt = sum(1 for p in latest_preds if p["risk_level"] in ("INSUFFICIENT_DATA", "STALE_DATA"))

        highest_router = None
        highest_score = 0.0
        if latest_preds:
            highest_router = latest_preds[0]["router_id"]
            highest_score = float(latest_preds[0]["risk_score"])

        return {
            "total_assessed": total,
            "total_evaluated": total,
            "high_risk": high_cnt,
            "high_risk_count": high_cnt,
            "medium_risk": med_cnt,
            "medium_risk_count": med_cnt,
            "low_risk": low_cnt,
            "low_risk_count": low_cnt,
            "insufficient_data": insuf_cnt,
            "insufficient_data_count": insuf_cnt,
            "highest_risk_router": highest_router,
            "highest_risk_score": highest_score,
            "predictions": latest_preds
        }

    def get_router_trend_telemetry(self, router_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        """
        Retrieves recent telemetry records for trend and slope regression analysis,
        sorted chronologically ascending (earliest to latest).
        """
        sql = """
            SELECT * FROM telemetry
            WHERE router_id = ?
            ORDER BY timestamp DESC
            LIMIT ?;
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(sql, (router_id.strip(), max(5, limit))).fetchall()
            records = [dict(r) for r in rows]
            records.reverse()  # Chronological order
            return records

    def get_recent_anomaly_stats_for_router(self, router_id: str, minutes: int = 15) -> Dict[str, Any]:
        """
        Counts active and recent anomalies for a router within the last N minutes.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            active_cnt = cursor.execute("""
                SELECT COUNT(*) FROM anomalies
                WHERE router_id = ? AND status = 'ACTIVE';
            """, (router_id.strip(),)).fetchone()[0]

            recent_cnt = cursor.execute("""
                SELECT COUNT(*) FROM anomalies
                WHERE router_id = ? AND detected_at >= ?;
            """, (router_id.strip(), cutoff)).fetchone()[0]

            active_critical = cursor.execute("""
                SELECT COUNT(*) FROM anomalies
                WHERE router_id = ? AND status = 'ACTIVE' AND severity = 'CRITICAL';
            """, (router_id.strip(),)).fetchone()[0]

            return {
                "active_count": active_cnt,
                "recent_count": recent_cnt,
                "active_critical_count": active_critical
            }
