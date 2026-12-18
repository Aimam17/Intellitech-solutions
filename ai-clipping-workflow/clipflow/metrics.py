"""Prometheus metrics (proposal: Grafana / Prometheus). Read from the system of record at scrape time.

Served at /metrics on the internal network only; Caddy does not expose it publicly.
"""

from __future__ import annotations

import statistics
from datetime import timedelta

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import func, select

from clipflow.shared import budget
from clipflow.shared.database import session_scope
from clipflow.shared.models import (
    ClipCandidate,
    GpuTask,
    JobExecution,
    OperationalCost,
    Publication,
    QCReview,
    RenderedClip,
    ReviewTask,
    SystemFlag,
    utcnow,
)


class ClipflowCollector:
    def collect(self):
        with session_scope() as s:
            now = utcnow()
            g = GaugeMetricFamily("clipflow_jobs", "Jobs by status and type", labels=["status", "type"])
            for status, jtype, n in s.execute(select(JobExecution.status, JobExecution.type, func.count())
                                              .group_by(JobExecution.status, JobExecution.type)):
                g.add_metric([status, jtype], n)
            yield g
            oldest = s.scalar(select(func.min(JobExecution.next_run_at)).where(
                JobExecution.status.in_(["pending", "failed"]), JobExecution.next_run_at <= now))
            yield GaugeMetricFamily("clipflow_job_oldest_due_seconds", "Age of the oldest job that is due but not run",
                                    value=(now - oldest).total_seconds() if oldest else 0)
            yield _by(s, "clipflow_candidates", "Clip candidates by state", ClipCandidate.state, "state")
            yield _by(s, "clipflow_publications", "Publications by state", Publication.state, "state")
            yield _by(s, "clipflow_gpu_tasks", "GPU tasks by status", GpuTask.status, "status")
            t = GaugeMetricFamily("clipflow_review_tasks_open", "Open human tasks by kind", labels=["kind"])
            for kind, n in s.execute(select(ReviewTask.kind, func.count()).where(ReviewTask.status == "open")
                                     .group_by(ReviewTask.kind)):
                t.add_metric([kind], n)
            yield t
            yield GaugeMetricFamily("clipflow_clips_awaiting_review", "Rendered clips waiting for an editor",
                                    value=s.scalar(select(func.count()).select_from(RenderedClip)
                                                   .where(RenderedClip.status == "awaiting_review")) or 0)
            st = budget.status(s)
            yield GaugeMetricFamily("clipflow_budget_spent_usd", "Technology spend this month", value=float(st["spent_usd"]))
            yield GaugeMetricFamily("clipflow_budget_cap_usd", "Monthly technology budget", value=float(st["cap_usd"]))
            c = GaugeMetricFamily("clipflow_cost_month_usd", "Spend this month by category", labels=["category"])
            month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            for cat, amt in s.execute(select(OperationalCost.category, func.sum(OperationalCost.amount))
                                      .where(OperationalCost.at >= month).group_by(OperationalCost.category)):
                c.add_metric([cat], float(amt or 0))
            yield c
            ks = s.get(SystemFlag, "kill_switch")
            yield GaugeMetricFamily("clipflow_kill_switch", "1 when the global kill switch is on", value=1 if ks and ks.enabled else 0)
            yield GaugeMetricFamily("clipflow_budget_paused", "1 when nonessential work is paused", value=1 if budget.paused(s) else 0)
            week = now - timedelta(days=7)
            reviews = s.scalars(select(QCReview).where(QCReview.created_at >= week)).all()
            approved = sum(r.decision == "approve" for r in reviews)
            yield GaugeMetricFamily("clipflow_approval_rate_7d", "Share of reviewed clips approved (7 days); target >= 0.8",
                                    value=approved / len(reviews) if reviews else 0)
            secs = [r.review_seconds for r in reviews if r.review_seconds]
            yield GaugeMetricFamily("clipflow_median_review_seconds_7d", "Median editor time per clip (7 days); target <= 180",
                                    value=statistics.median(secs) if secs else 0)
            tech = float(s.scalar(select(func.coalesce(func.sum(OperationalCost.amount), 0)).where(
                OperationalCost.at >= week, OperationalCost.category != "review")) or 0)
            yield GaugeMetricFamily("clipflow_cost_per_approved_clip_7d", "Technical cost per approved clip (7 days); target <= 1",
                                    value=tech / approved if approved else 0)


def _by(s, name, doc, column, label):
    g = GaugeMetricFamily(name, doc, labels=[label])
    for value, n in s.execute(select(column, func.count()).group_by(column)):
        g.add_metric([value], n)
    return g


registry = CollectorRegistry()
registry.register(ClipflowCollector())


def render() -> bytes:
    return generate_latest(registry)
