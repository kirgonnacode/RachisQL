from dataclasses import dataclass
from datetime import date
from ..dates import Period, fits_report_grain
from typing import Literal
from pglast import scan
from .catalog import (
    Catalog,
    Dataset,
    DictionaryDimension,
    LatestSnapshot,
    MonthlyCount,
    NumericAggregate,
    Column,
    SelectableAggregate,
    ColumnDimension,
    ColumnDimensionAggregate,
    RankedSum,
    ReportSeries,
    LatestEntityDistribution,
    LatestSnapshotShares,
    PeriodEndSnapshot,
    CurrentCategoryValues,
    LabeledPeriodSeries,
    SnapshotLookup,
)
from ..config import MAX_ROWS


class UnsupportedQuery(ValueError):
    pass


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: tuple[date | str, ...]


    def display_sql(self) -> str:
        parts: list[str] = []
        offset = 0

        for token in scan(self.sql):
            if token.name != "PARAM":
                continue

            number = int(self.sql[token.start + 1:token.end + 1])
            if not 1 <= number <= len(self.params):
                raise ValueError(f"Unknown SQL parameter: ${number}")

            value = self.params[number - 1]
            text = value.isoformat() if isinstance(value, date) else value
            escaped = text.replace("'", "''")
            if "\\" in escaped:
                literal = "E'" + escaped.replace("\\", "\\\\") + "'"
            else:
                literal = "'" + escaped + "'"

            parts.append(self.sql[offset:token.start])
            parts.append(literal)
            offset = token.end + 1

        parts.append(self.sql[offset:])
        return "".join(parts)


def _ident(name: str) -> str:
    if not name or "\x00" in name or len(name.encode("utf-8")) > 63:
        raise UnsupportedQuery(f"Invalid PostgreSQL identifier: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _table(dataset: Dataset) -> str:
    return f"{_ident(dataset.schema_name)}.{_ident(dataset.table)}"


def _in_period(column: str) -> str:
    return f"{column} >= $1::date AND {column} < ($2::date + 1)"


def _monthly_count(dataset: Dataset, metric: MonthlyCount, period: Period) -> CompiledQuery:
    time_column = _ident(dataset.time_column)
    month = f"date_trunc('month', {time_column})"
    fields = [f"{month} AS {_ident(metric.period_label)}"]
    for item in metric.group_by:
        fields.append(f"{_ident(item.column)} AS {_ident(item.label)}")

    positions = ", ".join(str(i) for i in range(1, len(fields) + 1))
    fields.append(f"count(*) AS {_ident(metric.value_label)}")

    params = [period.start, period.end]
    conditions = [_in_period(time_column)]
    for column, value in metric.filters.items():
        params.append(value)
        conditions.append(f"{_ident(column)}::text = ${len(params)}::text")

    sql = (
        f"SELECT {', '.join(fields)}\n"
        f"FROM {_table(dataset)}\n"
        f"WHERE {' AND '.join(conditions)}\n"
        f"GROUP BY {positions}\n"
        f"ORDER BY {positions}"
    )
    return CompiledQuery(sql, tuple(params))


def _latest_entity_distribution(
    dataset: Dataset,
    metric: LatestEntityDistribution,
    period: Period,
) -> CompiledQuery:
    event_time = _ident(dataset.time_column)
    entity = _ident(metric.entity_column)
    category = _ident(metric.category.column)

    if period.rolling_months:
        condition = f"{event_time} > $1::date"
        params = (period.start,)
    else:
        condition = _in_period(event_time)
        params = (period.start, period.end)

    sql = f"""
        WITH latest AS (
            SELECT DISTINCT ON ({entity})
                {event_time} AS event_at,
                {category} AS category_value
            FROM {_table(dataset)}
            WHERE {condition} AND {entity} IS NOT NULL
            ORDER BY {entity}, {event_time} DESC
        )
        SELECT
            event_at::date AS {_ident(metric.period_label)},
            category_value AS {_ident(metric.category.label)},
            count(*) AS {_ident(metric.value_label)}
        FROM latest
        GROUP BY 1, 2
        ORDER BY 1, 2
    """
    return CompiledQuery(sql.strip(), params)


def _latest_snapshot(dataset: Dataset, metric: LatestSnapshot, period: Period) -> CompiledQuery:
    table = _table(dataset)
    time_column = _ident(dataset.time_column)
    fields = [f"{time_column} AS {_ident(metric.period_label)}"]
    for item in metric.columns:
        fields.append(f"{_ident(item.column)} AS {_ident(item.label)}")

    sql = (
        f"SELECT {', '.join(fields)}\n"
        f"FROM {table}\n"
        f"WHERE {time_column} IN (\n"
        f"    SELECT max({time_column})\n"
        f"    FROM {table}\n"
        f"    WHERE {_in_period(time_column)}\n"
        f"    GROUP BY date_trunc('month', {time_column})\n"
        f")\n"
        f"ORDER BY 1"
    )
    return CompiledQuery(sql, (period.start, period.end))


def _numeric_aggregate(
    dataset: Dataset,
    metric: NumericAggregate | SelectableAggregate,
    measure: Column,
    dimension: DictionaryDimension,
    period: Period,
    shape: Literal["value", "dynamics", "daily_series"],
    dimension_values: tuple[str, ...],
) -> CompiledQuery:
    values = tuple(dict.fromkeys(dimension_values))
    if not values or any(not value.strip() for value in values):
        raise UnsupportedQuery("Expected at least one resolved dimension value")

    if shape == "value":
        if len(values) != 1:
            raise UnsupportedQuery("Expected one dimension value for a scalar result")
        if (period.start.year, period.start.month) != (period.end.year, period.end.month):
            raise UnsupportedQuery("Expected one month for a scalar result")

    time_column = _ident(dataset.time_column)
    dimension_column = _ident(dimension.column)
    measure_column = _ident(measure.column)
    operation = {"sum": "SUM", "avg": "AVG"}[metric.operation]
    aggregate = f"{operation}({measure_column})"

    axis_label = metric.period_label
    if shape == "daily_series":
        if not isinstance(metric, SelectableAggregate) or metric.daily_label is None:
            raise UnsupportedQuery("Expected a configured daily axis")
        axis_label = metric.daily_label
        aggregate = measure_column if len(values) == 1 else f"MAX({measure_column})"    

    fields: list[str] = []
    if shape == "dynamics":
        month = f"date_trunc('month', {time_column})::date"
        fields.append(f"{month} AS {_ident(metric.period_label)}")

    elif shape == "daily_series":
        fields.append(f"{time_column}::date AS {_ident(axis_label)}")        

    placeholders = [f"${i}::text" for i in range(3, 3 + len(values))]
    if len(values) == 1:
        fields.append(f"{aggregate} AS {_ident(measure.label)}")
    else:
        labels = [dimension.display_labels.get(value, value) for value in values]
        if len({axis_label, *labels}) != len(labels) + 1:
            raise UnsupportedQuery("Duplicate output label in comparison")

        for label, placeholder in zip(labels, placeholders):
            fields.append(
                f"{aggregate} FILTER (WHERE {dimension_column} = {placeholder}) "
                f"AS {_ident(label)}"
            )

    sql = (
        f"SELECT {', '.join(fields)}\n"
        f"FROM {_table(dataset)}\n"
        f"WHERE {_in_period(time_column)}\n"
        f"  AND {dimension_column} IN ({', '.join(placeholders)})"
    )
    if shape == "dynamics" or (shape == "daily_series" and len(values) > 1):
        sql += "\nGROUP BY 1"
    if shape in ("dynamics", "daily_series"):
        sql += "\nORDER BY 1"

    return CompiledQuery(sql, (period.start, period.end, *values))


def _column_dimension_aggregate(
    dataset: Dataset,
    metric: ColumnDimensionAggregate,
    dimension: ColumnDimension,
    period: Period,
    shape: Literal["value", "dynamics"],
    dimension_values: tuple[str, ...],
    filter_value: str,
) -> CompiledQuery:
    values = tuple(dict.fromkeys(dimension_values))
    if not values or any(value not in dimension.columns for value in values):
        raise UnsupportedQuery("Expected known dimension values")

    if shape == "value":
        if len(values) != 1:
            raise UnsupportedQuery("Expected one dimension value for a scalar result")
        if (period.start.year, period.start.month) != (period.end.year, period.end.month):
            raise UnsupportedQuery("Expected one month for a scalar result")

    time_column = _ident(dataset.time_column)
    operation = {"sum": "SUM", "avg": "AVG"}[metric.operation]

    fields = []
    if shape == "dynamics":
        fields.append(
            f"date_trunc('month', {time_column})::date AS {_ident(metric.period_label)}"
        )

    for value in values:
        item = dimension.columns[value]
        label = metric.value_label if len(values) == 1 else item.label
        fields.append(f"{operation}({_ident(item.column)}) AS {_ident(label)}")

    sql = (
        f"SELECT {', '.join(fields)}\n"
        f"FROM {_table(dataset)}\n"
        f"WHERE {_in_period(time_column)}\n"
        f"  AND {_ident(metric.filter_column)} = $3::text"
    )
    if shape == "dynamics":
        sql += "\nGROUP BY 1\nORDER BY 1"

    return CompiledQuery(sql, (period.start, period.end, filter_value))


def _period_end_snapshot(
    dataset: Dataset,
    metric: PeriodEndSnapshot,
    period: Period | None,
    grain: Literal["year", "quarter"],
    series_keys: tuple[str, ...],
) -> CompiledQuery:
    if not series_keys or len(series_keys) != len(set(series_keys)):
        raise UnsupportedQuery("Expected distinct snapshot series")
    if any(key not in metric.series for key in series_keys):
        raise UnsupportedQuery("Unknown snapshot series")
    if period is not None and (
        period.as_of or period.latest_loaded or period.start > period.end
    ):
        raise UnsupportedQuery("Expected a calendar interval for snapshot series")

    time_column = _ident(dataset.time_column)
    bucket = f"date_trunc('{grain}', {time_column})"
    fields = [f'EXTRACT(YEAR FROM {time_column})::integer AS "Год"']
    if grain == "quarter":
        fields.append(f'EXTRACT(QUARTER FROM {time_column})::integer AS "Квартал"')
    fields.append(f"{time_column} AS {_ident(metric.period_label)}")

    for key in series_keys:
        item = metric.series[key]
        fields.append(f"{_ident(item.column)} AS {_ident(item.label)}")

    condition = f"{time_column} IS NOT NULL"
    params = ()
    if period is not None:
        condition = _in_period(time_column)
        params = (period.start, period.end)

    sql = (
        f"SELECT DISTINCT ON ({bucket}) {', '.join(fields)}\n"
        f"FROM {_table(dataset)}\n"
        f"WHERE {condition}\n"
        f"ORDER BY {bucket}, {time_column} DESC"
    )
    return CompiledQuery(sql, params)


_LABELED_GRAINS = {
    "weekly_labeled_series": "week",
    "monthly_labeled_series": "month",
    "yearly_labeled_series": "year",
}


def _labeled_point_date(column: str, grain: str) -> str:
    value = f"btrim({column})"

    if grain == "year":
        return f"make_date({value}::integer, 1, 1)"

    if grain == "week":
        day = f"split_part({value}, '.', 1)::integer"
        month = f"split_part({value}, '.', 2)::integer"
        year = f"split_part({value}, '.', 3)::integer"
        return f"make_date({year}, {month}, {day})"

    if grain == "month":
        months = (
            "ARRAY['янв','фев','мар','апр','май','июн',"
            "'июл','авг','сен','окт','ноя','дек']"
        )
        parts = f"regexp_split_to_array({value}, '[[:space:]]+')"
        month = f"array_position({months}, lower(({parts})[1]))"
        year = f"(({parts})[2])::integer"
        return f"make_date({year}, COALESCE({month}, 0), 1)"

    raise UnsupportedQuery(f"Unknown labeled period grain: {grain!r}")


def _labeled_period_series(
    dataset: Dataset,
    metric: LabeledPeriodSeries,
    period: Period | None,
    grain: str,
    series_keys: tuple[str, ...],
) -> CompiledQuery:
    axis_value = metric.axes.get(grain)
    if axis_value is None:
        raise UnsupportedQuery(f"Dataset has no {grain!r} report axis")
    if not dataset.time_column:
        raise UnsupportedQuery("Expected a text period column")
    if not series_keys or len(series_keys) != len(set(series_keys)):
        raise UnsupportedQuery("Expected distinct labeled series")
    if any(key not in metric.series for key in series_keys):
        raise UnsupportedQuery("Unknown labeled series")
    if not fits_report_grain(period, grain):
        raise UnsupportedQuery(f"Requested interval does not fit the {grain!r} report axis")

    time_column = _ident(dataset.time_column)
    axis_column = _ident(metric.axis_column)
    point_date = _labeled_point_date(time_column, grain)

    source_fields = [
        f"{time_column} AS point_label",
        f"CASE WHEN {axis_column} = $1::text THEN {point_date} END AS point_date",
    ]
    output_fields = [f"point_label AS {_ident(metric.period_label)}"]
    group_keys = ["point_date", "point_label"]
    order_keys = ["point_date"]

    for i, dimension in enumerate(metric.dimensions):
        key = f"d{i}"
        source_fields.append(f"{_ident(dimension.column)} AS {key}")
        output_fields.append(f"{key} AS {_ident(dimension.label)}")
        group_keys.append(key)
        order_keys.append(key)

    for i, series_key in enumerate(series_keys):
        item = metric.series[series_key]
        key = f"v{i}"
        source_fields.append(f"{_ident(item.column)} AS {key}")
        if metric.point_operation == "direct":
            expr = key
        elif metric.point_operation == "sum":
            expr = f"SUM({key})"
        else:
            expr = (
                f"(SELECT u.value FROM unnest("
                f"array_agg({key}) FILTER (WHERE {key} IS NOT NULL)"
                f") AS u(value))"
            )
        output_fields.append(f"{expr} AS {_ident(item.label)}")

    params: tuple[date | str, ...] = (axis_value,)
    sql = (
        f"WITH points AS (\n"
        f"    SELECT {', '.join(source_fields)}\n"
        f"    FROM {_table(dataset)}\n"
        f"    WHERE {axis_column} = $1::text AND {time_column} IS NOT NULL\n"
        f")\n"
        f"SELECT {', '.join(output_fields)}\n"
        f"FROM points"
    )
    if period is not None:
        sql += "\nWHERE points.point_date BETWEEN $2::date AND $3::date"
        params = (axis_value, period.start, period.end)

    if metric.point_operation != "direct":
        sql += "\nGROUP BY " + ", ".join(f"points.{key}" for key in group_keys)
    sql += "\nORDER BY " + ", ".join(f"points.{key}" for key in order_keys)
    return CompiledQuery(sql, params)


@dataclass(frozen=True)
class SnapshotSelection:
    fields: tuple[str, ...]
    filters: tuple[tuple[str, str], ...] = ()
    ranking: Literal["leaders", "laggards"] | None = None


def _snapshot_lookup(
    dataset: Dataset,
    metric: SnapshotLookup,
    period: Period | None,
    selection: SnapshotSelection,
    top_n: int | None,
) -> CompiledQuery:
    if (
        period is None
        or period.as_of
        or period.latest_loaded
        or period.rolling_months
        or period.start != date(period.start.year, 1, 1)
        or period.end != date(period.start.year, 12, 31)
    ):
        raise UnsupportedQuery("Expected one calendar year")

    axis = dataset.time_column
    categories = [metric.entity, *metric.dimensions]
    labels = {item.column: item.label for item in [*categories, metric.value]}
    labels[axis] = metric.period_label

    fields = selection.fields
    if (
        not fields
        or len(fields) != len(set(fields))
        or any(key not in labels for key in fields)
        or metric.value.column not in fields
    ):
        raise UnsupportedQuery("Invalid snapshot projection")

    table = _table(dataset)
    stamp = _ident(axis)
    latest = f"SELECT MAX({stamp}) FROM {table} WHERE {_in_period(stamp)}"
    conditions = [f"{stamp} = ({latest})"]
    params: list[date | str] = [period.start, period.end]

    filterable = {item.column for item in categories}
    fixed: set[str] = set()
    for key, text in selection.filters:
        if (
            key not in filterable
            or key in fixed
            or not isinstance(text, str)
            or not text.strip()
        ):
            raise UnsupportedQuery("Invalid snapshot filter")
        fixed.add(key)
        params.append(text)
        conditions.append(f"{_ident(key)} = ${len(params)}::text")

    value = _ident(metric.value.column)
    entity = _ident(metric.entity.column)
    order = [_ident(item.column) for item in categories]
    limit = ""

    if selection.ranking is not None or top_n is not None:
        if (
            selection.ranking not in ("leaders", "laggards")
            or metric.lower_is_better is None
            or type(top_n) is not int
            or not 1 <= top_n <= MAX_ROWS
            or metric.entity.column in fixed
            or metric.entity.column not in fields
            or any(item.column not in fixed for item in metric.dimensions)
        ):
            raise UnsupportedQuery("Expected a ranked list of comparable entities")

        ascending = (selection.ranking == "leaders") == metric.lower_is_better
        direction = "ASC" if ascending else "DESC"
        conditions.extend([f"{value} IS NOT NULL", f"{entity} IS NOT NULL"])
        order = [f"{value} {direction}", f"{entity} ASC"]
        limit = f"\nLIMIT {top_n}"
    elif metric.lower_is_better is not None and all(
        item.column in fixed for item in metric.dimensions
    ):
        direction = "ASC" if metric.lower_is_better else "DESC"
        order = [f"{value} {direction} NULLS LAST", entity]

    projection = ", ".join(
        f"{_ident(key)} AS {_ident(labels[key])}" for key in fields
    )
    sql = (
        f"SELECT {projection}\n"
        f"FROM {table}\n"
        f"WHERE {' AND '.join(conditions)}\n"
        f"ORDER BY {', '.join(order)}{limit}"
    )
    return CompiledQuery(sql, tuple(params))


def compile_metric(
    catalog: Catalog,
    metric_id: str,
    period: Period | None,
    *,
    shape: Literal[
        "value", "dynamics", "daily_series", "ranking", "report_series", "latest_report",
        "year_end_snapshot", "quarter_end_snapshot", "weekly_labeled_series", "monthly_labeled_series", "yearly_labeled_series", "snapshot_lookup",
    ] | None = None,
    dimension_values: tuple[str, ...] = (),
    measure_key: str | None = None,
    filter_value: str | None = None,
    top_n: int | None = None,
    series_keys: tuple[str, ...] = (),
    selection: SnapshotSelection | None = None,
) -> CompiledQuery:
    metric = next((item for item in catalog.metrics if item.id == metric_id), None)
    if metric is None:
        raise UnsupportedQuery(f"Unknown metric: {metric_id!r}")

    dataset = catalog.datasets[metric.dataset]

    if isinstance(metric, SnapshotLookup):
        if (
            shape != "snapshot_lookup"
            or selection is None
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or series_keys
        ):
            raise UnsupportedQuery("Expected a snapshot lookup selection")

        return _snapshot_lookup(dataset, metric, period, selection, top_n)

    if selection is not None or shape == "snapshot_lookup":
        raise UnsupportedQuery("This metric does not support snapshot lookup")    

    if shape == "daily_series" and not (
        isinstance(metric, SelectableAggregate) and metric.daily_label is not None
    ):
        raise UnsupportedQuery("This metric has no daily series")    

    if isinstance(metric, LabeledPeriodSeries):
        grain = _LABELED_GRAINS.get(shape)
        if (
            grain is None
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or top_n is not None
        ):
            raise UnsupportedQuery("Expected a labeled report series")
        return _labeled_period_series(dataset, metric, period, grain, series_keys)

    if shape in _LABELED_GRAINS:
        raise UnsupportedQuery("This metric has no labeled report axes")    

    if isinstance(metric, CurrentCategoryValues):
        if (
            period is None
            or not period.latest_loaded
            or shape != "value"
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or top_n is not None
            or series_keys
        ):
            raise UnsupportedQuery("Expected current category values")

        category = metric.category
        value = metric.value
        table = _table(dataset)
        sql = (
            f"SELECT {_ident(category.column)} AS {_ident(category.label)}, "
            f"{_ident(value.column)} AS {_ident(value.label)}\n"
            f"FROM {table}"
        )
        if dataset.time_column is not None:
            time_column = _ident(dataset.time_column)
            sql += (
                f"\nWHERE {time_column} = (SELECT MAX({time_column}) FROM {table})"
                f"\nORDER BY {_ident(category.column)} ASC"
            )
        return CompiledQuery(sql, ())   

    if isinstance(metric, PeriodEndSnapshot):
        if (
            shape not in ("year_end_snapshot", "quarter_end_snapshot")
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or top_n is not None
        ):
            raise UnsupportedQuery("Expected snapshot series by year or quarter")
        grain = "year" if shape == "year_end_snapshot" else "quarter"
        return _period_end_snapshot(dataset, metric, period, grain, series_keys)

    if shape in ("year_end_snapshot", "quarter_end_snapshot"):
        raise UnsupportedQuery("This metric does not produce period-end snapshots")
    if period is None or period.as_of or period.start > period.end:
        raise UnsupportedQuery("Expected a calendar interval")

    if isinstance(metric, LatestSnapshotShares):
        if (
            not period.latest_loaded
            or shape != "value"
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or top_n is not None
            or series_keys
        ):
            raise UnsupportedQuery("Expected shares of the latest loaded snapshot")

        time_column = _ident(dataset.time_column)
        amounts = [f"{_ident(item.column)}::numeric" for item in metric.columns]
        total = " + ".join(amounts)
        fields = [
            f"ROUND(100 * {amount} / NULLIF(({total}), 0), 2) AS {_ident(item.label)}"
            for item, amount in zip(metric.columns, amounts)
        ]
        sql = (
            f"SELECT {', '.join(fields)}\n"
            f"FROM (SELECT * FROM {_table(dataset)}\n"
            f"      WHERE {time_column} IS NOT NULL\n"
            f"      ORDER BY {time_column} DESC LIMIT 1) AS snapshot"
        )
        return CompiledQuery(sql, ())

    if period.latest_loaded:
        raise UnsupportedQuery("This metric requires a calendar interval")    

    if isinstance(metric, LatestEntityDistribution):
        if (
            shape != "dynamics"
            or dimension_values
            or measure_key is not None
            or filter_value is not None
            or top_n is not None
            or series_keys
        ):
            raise UnsupportedQuery("Expected a distribution by report date and category")
        return _latest_entity_distribution(dataset, metric, period)

    if isinstance(metric, ReportSeries):
        if shape not in ("report_series", "latest_report"):
            raise UnsupportedQuery("Expected a report series shape")
        if top_n is not None or dimension_values or measure_key is not None:
            raise UnsupportedQuery("Unexpected arguments for a report series")
        if not series_keys or len(set(series_keys)) != len(series_keys):
            raise UnsupportedQuery("Expected distinct series keys")
        if any(key not in metric.series for key in series_keys):
            raise UnsupportedQuery("Unknown report series")

        time_column = _ident(dataset.time_column)
        fields = [f"{time_column}::date AS {_ident(metric.period_label)}"]
        params: list[date | str] = [period.start, period.end]
        where = _in_period(time_column)

        if metric.exact_filter is not None:
            if not isinstance(filter_value, str) or not filter_value.strip():
                raise UnsupportedQuery("Expected an exact report filter")
            params.append(filter_value)
            where += f" AND {_ident(metric.exact_filter.column)} = ${len(params)}::text"
        elif filter_value is not None:
            raise UnsupportedQuery("This report series has no exact filter")

        for key in series_keys:
            item = metric.series[key]
            aggregate = f"SUM({_ident(item.column)})"
            conditions = []
            for column, value in item.filters.items():
                params.append(value)
                conditions.append(f"{_ident(column)} = ${len(params)}::text")
            if conditions:
                aggregate += f" FILTER (WHERE {' AND '.join(conditions)})"
            fields.append(f"{aggregate} AS {_ident(item.label)}")

        order = "DESC LIMIT 1" if shape == "latest_report" else "ASC"
        sql = (
            f"SELECT {', '.join(fields)}\n"
            f"FROM {_table(dataset)}\n"
            f"WHERE {where}\n"
            f"GROUP BY 1\n"
            f"ORDER BY 1 {order}"
        )
        return CompiledQuery(sql, tuple(params))

    if series_keys or shape in ("report_series", "latest_report"):
        raise UnsupportedQuery("This metric does not produce report series")    
    if isinstance(metric, RankedSum):
        if shape != "ranking" or type(top_n) is not int or not 1 <= top_n <= MAX_ROWS:
            raise UnsupportedQuery("Expected a ranking with a valid row count")
        if dimension_values or measure_key is not None or filter_value is not None:
            raise UnsupportedQuery("This ranking does not accept additional filters")

        group = _ident(metric.group.column)
        measure = _ident(metric.measure.column)
        time_column = _ident(dataset.time_column)
        sql = (
            f"SELECT {group} AS {_ident(metric.group.label)}, "
            f"SUM({measure}) AS {_ident(metric.measure.label)}\n"
            f"FROM {_table(dataset)}\n"
            f"WHERE {_in_period(time_column)}\n"
            f"GROUP BY 1\n"
            f"ORDER BY 2 DESC NULLS LAST, 1 ASC NULLS LAST\n"
            f"LIMIT {top_n}"
        )
        return CompiledQuery(sql, (period.start, period.end))

    if top_n is not None or shape == "ranking":
        raise UnsupportedQuery("This metric does not produce a ranking")    
    if measure_key is not None and not isinstance(metric, SelectableAggregate):
        raise UnsupportedQuery("This metric does not accept a measure key")

    if isinstance(metric, ColumnDimensionAggregate):
        if shape not in ("value", "dynamics"):
            raise UnsupportedQuery("Expected a result shape")
        if not isinstance(filter_value, str) or not filter_value.strip():
            raise UnsupportedQuery("Expected an exact filter value")

        return _column_dimension_aggregate(
            dataset,
            metric,
            catalog.column_dimensions[metric.dimension],
            period,
            shape,
            dimension_values,
            filter_value,
        )

    if filter_value is not None:
        raise UnsupportedQuery("This metric does not accept an exact filter value")    

    if isinstance(metric, (NumericAggregate, SelectableAggregate)):
        if shape not in ("value", "dynamics", "daily_series"):
            raise UnsupportedQuery("Expected a result shape for a numeric aggregate")

        if isinstance(metric, SelectableAggregate):
            if measure_key is None or measure_key not in metric.measures:
                raise UnsupportedQuery(f"Unknown measure for {metric.id}: {measure_key!r}")
            measure = metric.measures[measure_key]
        else:
            measure = metric.measure

        return _numeric_aggregate(
            dataset,
            metric,
            measure,
            catalog.dimensions[metric.dimension],
            period,
            shape,
            dimension_values,
        )

    if dimension_values:
        raise UnsupportedQuery("This calculation does not support dimension values")
    if isinstance(metric, MonthlyCount):
        return _monthly_count(dataset, metric, period)
    if isinstance(metric, LatestSnapshot):
        return _latest_snapshot(dataset, metric, period)
    raise UnsupportedQuery(f"Unsupported calculation: {metric.calculation!r}")
