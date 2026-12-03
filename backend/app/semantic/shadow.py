import asyncio
import json
from datetime import date
from pathlib import Path
from ..config import SEMANTIC_MODE, WREN_PROJECT_DIR, MAX_ROWS
from ..db import run_internal_query
from ..logging_config import logger
from .catalog import (
    Catalog,
    CatalogError,
    ColumnDimensionAggregate,
    CurrentCategoryValues,
    LatestEntityDistribution,
    MonthlyCount,
    NumericAggregate,
    PeriodEndSnapshot,
    RankedSum,
    ReportSeries,
    SelectableAggregate,
    load_catalogs,
    LabeledPeriodSeries,
    SnapshotLookup,    
)
from .compiler import compile_metric, CompiledQuery
from .planner import plan_metric, MetricPlan


_SHADOW_LOG = Path("/var/log/RachisQL/shadow.jsonl")


async def load_shadow_catalogs() -> dict[str, Catalog]:
    if SEMANTIC_MODE == "off":
        return {}
    if SEMANTIC_MODE not in {"shadow", "primary"}:
        logger.warning("Unknown SEMANTIC_MODE=%r", SEMANTIC_MODE)
        return {}

    directory = Path(WREN_PROJECT_DIR) / "knowledge" / "metrics"
    try:
        catalogs = load_catalogs(directory)
    except (CatalogError, OSError):
        logger.exception("Could not load metric catalogs from %s", directory)
        return {}

    active = {}
    for module, catalog in catalogs.items():
        valid = []
        for dataset_id, dataset in catalog.datasets.items():
            metrics = [item for item in catalog.metrics if item.dataset == dataset_id]
            if not metrics:
                continue
            try:
                rows = await run_internal_query(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = $1 AND table_name = $2",
                    dataset.schema_name,
                    dataset.table,
                )
            except Exception:
                logger.exception("Could not check dataset %s in module %s", dataset_id, module)
                continue
            available = {row["column_name"] for row in rows}
            for metric in metrics:
                required = {dataset.time_column} if dataset.time_column is not None else set()
                if isinstance(metric, CurrentCategoryValues):
                    required.update((metric.category.column, metric.value.column))
                elif isinstance(metric, MonthlyCount):
                    required.update(metric.filters)
                    required.update(item.column for item in metric.group_by)
                elif isinstance(metric, NumericAggregate):
                    required.add(metric.measure.column)
                    required.add(catalog.dimensions[metric.dimension].column)
                elif isinstance(metric, SelectableAggregate):
                    required.add(catalog.dimensions[metric.dimension].column)
                    required.update(item.column for item in metric.measures.values())
                elif isinstance(metric, ColumnDimensionAggregate):
                    dimension = catalog.column_dimensions[metric.dimension]
                    required.add(metric.filter_column)
                    required.update(item.column for item in dimension.columns.values())
                elif isinstance(metric, RankedSum):
                    required.update((metric.group.column, metric.measure.column))
                elif isinstance(metric, SnapshotLookup):
                    required.update((metric.entity.column, metric.value.column))
                    required.update(item.column for item in metric.dimensions)                    
                elif isinstance(metric, PeriodEndSnapshot):
                    required.update(item.column for item in metric.series.values())
                elif isinstance(metric, LabeledPeriodSeries):
                    required.add(metric.axis_column)
                    required.update(item.column for item in metric.dimensions)
                    required.update(item.column for item in metric.series.values())                    
                elif isinstance(metric, ReportSeries):
                    if metric.exact_filter is not None:
                        required.add(metric.exact_filter.column)
                    for item in metric.series.values():
                        required.add(item.column)
                        required.update(item.filters)
                elif isinstance(metric, LatestEntityDistribution):
                    required.update((metric.entity_column, metric.category.column))                        
                else:
                    required.update(item.column for item in metric.columns)
                missing = required - available
                if missing:
                    logger.warning("Skipping %s/%s: missing columns %s", module, metric.id, sorted(missing))
                else:
                    valid.append(metric)
        if valid:
            active[module] = catalog.model_copy(update={"metrics": valid})

    logger.info("Metric catalogs active: %s", {name: len(c.metrics) for name, c in active.items()})
    return active


async def execute_metric(
    catalog: Catalog,
    question: str,
    today: date,
) -> tuple[MetricPlan, CompiledQuery, list[dict]] | None:
    plan = await plan_metric(question, catalog, today=today)
    if plan is None:
        return None

    query = compile_metric(
        catalog,
        plan.metric_id,
        plan.period,
        shape=plan.shape,
        dimension_values=plan.dimension_values,
        measure_key=plan.measure_key,
        filter_value=plan.filter_value,
        top_n=plan.top_n,
        series_keys=plan.series_keys,
        selection=plan.selection,
    )
    if plan.top_n is None and plan.shape != "latest_report":
        query = CompiledQuery(
            sql=f"{query.sql}\nLIMIT {int(MAX_ROWS)}",
            params=query.params,
        )
    rows = await run_internal_query(query.sql, *query.params)
    return plan, query, rows


def _append_record(record: dict) -> None:
    line = json.dumps(record, ensure_ascii=False, default=str)
    with _SHADOW_LOG.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


async def run_shadow(
    catalog: Catalog,
    question: str,
    today: date,
    query_id: str,
) -> None:
    record = {"query_id": query_id, "module": catalog.module, "question": question}
    try:
        result = await execute_metric(catalog, question, today)
        if result is None:
            record["status"] = "unsupported"
        else:
            plan, query, rows = result
            record.update(
                status="ok",
                metric=plan.metric_id,
                measure_key=plan.measure_key,
                shape=plan.shape,
                top_n=plan.top_n,
                series_keys=plan.series_keys,                
                sql=query.sql,
                params=query.params,
                row_count=len(rows),
                rows=rows,
            )
    except Exception as exc:
        record.update(status="error", error_type=type(exc).__name__, error=str(exc))
        logger.exception("Ошибка теневого расчёта, query_id=%s", query_id)

    try:
        await asyncio.to_thread(_append_record, record)
    except OSError:
        logger.exception("Не удалось записать shadow.jsonl, query_id=%s", query_id)